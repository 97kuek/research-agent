"""実際の認証情報、Slack、GPU、AIを使わずに運用機能を確かめる。"""

import json
import subprocess
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

from support import AssistantTestCase

from research_agent.application.dashboard import compare
from research_agent.application.health import assess
from research_agent.infrastructure.cli import health, runner
from research_agent.infrastructure.cli.process import failure_kind
from research_agent.infrastructure.entrypoints import monitor, operations
from research_agent.infrastructure.slack import dashboard
from research_agent.infrastructure.storage import experiments, profiles, traces
from research_agent.infrastructure.storage.jobs import Jobs


class HealthTest(unittest.TestCase):
    def test_probes_do_not_capture_account_details(self):
        with mock.patch.object(subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(health._login(["cli"], {}), "ログイン確認済み")
            self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
            run.side_effect = FileNotFoundError
            self.assertEqual(health._login(["cli"], {}), "未導入")
            run.side_effect = subprocess.TimeoutExpired("cli", 1)
            self.assertEqual(health._login(["cli"], {}), "確認不能")

    def test_gpu_and_disk_are_independent_of_login(self):
        health._logins.cache_clear()
        self.addCleanup(health._logins.cache_clear)
        with (mock.patch.object(health, "_login", side_effect=["未導入", "ログイン確認失敗"]) as login,
              mock.patch.object(health.time, "time", return_value=7200),
              mock.patch.object(health.shutil, "disk_usage", return_value=mock.Mock(free=1, total=100)),
              mock.patch.object(health.shutil, "which", return_value="/mock"),
              mock.patch.object(subprocess, "run", return_value=mock.Mock(stdout="devA, 0, A, 4, 12, 120\ndevB, 1, B, 75, 500, 1000\n"))):
            values, issues = health.sample()
            health.sample()
            self.assertEqual(login.call_count, 2)
        self.assertIn("75%・VRAM 500/1000", values["GPU"])
        self.assertIn("ディスク", issues)
        self.assertIn("Codex", issues)
        self.assertNotIn("Claude Code", issues)

    def test_gpu_owners_are_only_resolved_on_request_and_grouped_per_gpu(self):
        devices = ["devA, 0, A, 4, 12, 120", "devB, 1, B, 75, 500, 1000"]
        with (mock.patch.object(health.shutil, "which", return_value="/mock"),
              mock.patch.object(health, "_query", side_effect=[devices, devices, ["devB, 1, 123", "devB, 1, 125"]]),
              mock.patch.object(health.pwd, "getpwuid", return_value=mock.Mock(pw_name="tester")) as lookup):
            self.assertNotIn("tester", health.gpu())
            lookup.assert_not_called()
            result = health.gpu(owners=True)
        self.assertIn("検出なし", result)
        self.assertIn("`tester` 248 MiB", result)
        self.assertNotIn("devB", result)

    def test_latest_attempt_and_failure_category_only(self):
        now = datetime.now()
        row = {"finished_at": now.isoformat(), "failure_stage": "delivery", "outcome": "failed",
               "runs": [{"backend": "codex", "failed": True, "failure_kind": failure_kind("rate limit secret")}],
               "error": "secret"}
        previous = {**row, "finished_at": (now - timedelta(seconds=1)).isoformat(), "runs": [{"backend": "codex", "failed": False}]}
        values, issues = assess([row, previous], [], 0)
        self.assertIn("利用上限", str(values))
        self.assertIn("Slack返信", issues)
        self.assertNotIn("secret", str(issues))
        self.assertFalse(assess([row], [], now.timestamp() + 1)[1])
        success = {**previous, "finished_at": now.isoformat(), "failure_stage": None, "outcome": "success"}
        self.assertFalse(assess([row, success], [], 0)[1])

    def test_review_validation_is_not_a_provider_outage(self):
        row = {"finished_at": datetime.now().isoformat(), "outcome": "failed",
               "runs": [{"backend": "codex", "failed": True, "failure_kind": "review"}]}
        self.assertEqual(assess([row], [], 0), ({}, {}))

    def test_model_metrics_and_experiment_outcomes_are_independent(self):
        end = datetime(2026, 12, 21)
        stamp = end.timestamp() - 60
        records = [{"finished_at": datetime.fromtimestamp(stamp).isoformat(), "outcome": "success",
                    "runs": [{"model": "opus", "duration_ms": 1100, "failed": False, "tokens": {"input": 1, "output": 2, "cache": 3}},
                             {"model": "opus", "duration_ms": 100, "failed": True}]}]
        events = [{"status": "failed", "finished": stamp}, {"status": "failed", "finished": stamp + 1, "exit_code": 1},
                  {"status": "completed", "finished": end.timestamp()}, {"status": "completed"}, {"status": "stopped", "finished": stamp}]
        week, previous = compare(end.date(), records, events)
        self.assertEqual(week.experiments, {"中断": 1, "失敗": 1})
        self.assertEqual(week.outcomes, {"success": 1})
        self.assertEqual(week.performance["opus"].summary()["トークン"], 6)
        self.assertEqual(week.performance["opus"].summary()["中央値（秒）"], 1.1)
        text = dashboard.summary(week, previous, {})
        self.assertIn("中断 1 件", text)
        self.assertIn("50.0%", str(dashboard.view(week, previous, {})))
        self.assertIn("実験", assess([], events[:2], 0)[1])
        self.assertFalse(assess([], events, 0)[1])


class MonitorTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.store = Jobs(self.folder / "jobs.sqlite3")
        self.store.initialize()
        profiles.CHANNELS_FILE.write_text('[ops]\nprofile="research"\noperations=true\n')
        self.client.users_conversations.return_value = {"channels": [{"id": "C1", "name": "ops"}]}
        self.client.conversations_info.return_value = {"channel": {"is_member": True, "name": "ops"}}
        self.sample = self.enterContext(mock.patch.object(health, "sample", return_value=({"GPU": "50%"}, {})))
        self.writer = self.enterContext(mock.patch.object(runner, "write_without_tools", return_value="確認案"))
        self.enterContext(mock.patch.object(monitor, "RUNTIME_DIR", self.folder))

    def check(self):
        monitor.check(self.client, self.store, mock.Mock())

    def test_check_reuses_unchanged_records_but_samples_live_health(self):
        with mock.patch.object(traces, "records", wraps=traces.records) as records:
            self.check()
            self.check()
            self.assertEqual(records.call_count, 1)
            traces.append({"schema": 1})
            self.check()
            experiments.STATE_FILE.write_text("{}")
            self.check()
            self.assertEqual(records.call_count, 3)
            self.assertEqual(self.sample.call_count, 4)

    def test_existing_alert_migrates_to_sqlite_without_resending(self):
        old = self.folder / "operations.json"
        old.write_text(json.dumps({"since": 1, "threads": {"C1": {"GPU": "old.thread"}}}))
        self.sample.return_value = ({}, {"GPU": "測定不能"})
        self.check()
        self.client.chat_postMessage.assert_not_called()
        old.write_text("{}")
        self.store = Jobs(self.store.path)
        self.store.initialize()
        self.sample.return_value = ({}, {})
        self.check()
        self.check()
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["thread_ts"], "old.thread")
        self.assertEqual(self.store.monitor_state()["threads"], {})

    def test_persistent_alert_and_recovery_in_original_thread(self):
        self.check()
        self.client.users_conversations.assert_not_called()
        self.assertIn("50%", operations.summary(self.store))
        self.assertNotIn("50%", operations._health(self.store, time.time() + 901))
        self.store.claim("example", "2026-12-14T00:00")
        self.store.finish("example", "2026-12-14T00:00", "private")
        self.check()
        self.check()
        self.writer.assert_not_called()
        text = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertNotIn("private", text)
        self.assertIn("予定一覧", text)
        self.client.chat_postMessage.assert_called_once()
        self.store.claim("example", "2026-12-15T00:00")
        self.store.finish("example", "2026-12-15T00:00", None)
        self.check()
        self.check()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["thread_ts"], "300.1")

    def test_opt_out_and_rename(self):
        profiles.CHANNELS_FILE.write_text('[ops]\nprofile="research"\n')
        self.check()
        self.sample.assert_not_called()
        profiles.CHANNELS_FILE.write_text('[ops]\nprofile="research"\noperations=true\n')
        self.sample.return_value = ({}, {"Claude Code": "認証失敗"})
        self.client.conversations_info.return_value = {"channel": {"is_member": True, "name": "other"}}
        self.check()
        self.writer.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_simple_alert_needs_no_model_and_weekly_fallback_keeps_dashboard(self):
        self.writer.return_value = None
        self.sample.return_value = ({}, {"ディスク": "空きが不足"})
        self.check()
        self.writer.assert_not_called()
        self.assertIn("空きが不足", self.client.chat_postMessage.call_args.kwargs["text"])
        traces.append({"schema": 1, "finished_at": datetime.now().isoformat(), "outcome": "success", "private": "secret"})
        experiments.STATE_FILE.write_text(json.dumps({"secret": {"name": "secret", "status": "failed", "finished": time.time()}}))
        operations.publish(self.client, self.store, datetime.now() + timedelta(days=1))
        self.client.files_upload_v2.assert_not_called()
        self.assertIn("振り返りを生成できません", self.posts()[-1])
        self.assertIn("中断 1 件", self.client.chat_postMessage.call_args.kwargs["text"])
        self.assertNotIn("secret", self.writer.call_args.args[0])
        operations.report(self.store, datetime.now(), live=True)
        self.writer.assert_called_once()
