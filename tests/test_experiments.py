"""長い実験の観測を、プロバイダー共通のスレッド通知まで確かめる。"""

import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from support import AssistantTestCase, die
from test_plan import created, updated

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import experiment_commands, guard, runner as runner_module
from research_agent.infrastructure.cli.activity import ClaudeProgress
from research_agent.infrastructure.entrypoints import notifications
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.settings.contracts import EXPERIMENT_DIR_ENV, EXPERIMENT_WRAPPER, LEDGER_FILE
from research_agent.infrastructure.slack import replies
from research_agent.infrastructure.storage import approvals, experiments, profiles, sessions, threadstate, workspace


class ExperimentTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.report_channel()
        self.event = {"channel": "C1", "ts": "200.1", "thread_ts": "100.1", "user": "U1"}
        self.job_dir = self.profile.work_dir.resolve() / "outbox" / "100.1" / ".experiments" / "C1" / "200.1"
        self.reports = []
        self.report_error = None

    def notify(self):
        def on_finish(client, record, report):
            if self.report_error:
                raise self.report_error
            self.reports.append((record["channel"], record["thread_ts"], record["user"], report))
        notifications.notify_ready(self.client, on_finish)

    def ledger(self):
        return (self.profile.work_dir.resolve() / LEDGER_FILE).read_text()

    def reported(self):
        """実験の報告を頼んだ依頼の 1 行目（assistant は定型の通知を出さない）。"""
        return [report.splitlines()[0] for *_, report in self.reports]

    def test_refreshes_active_experiments_without_reloading_unchanged_history(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        experiments.watch(**self.event, folder=self.job_dir)
        with mock.patch.object(experiments, "load", wraps=experiments.load) as read:
            self.notify()
            self.notify()
            self.assertEqual(read.call_count, 1)
            self.assertFalse(self.reports)
            (self.job_dir / "result.json").write_text('{"exit_code":0}')
            self.notify()
            self.assertEqual(len(self.reports), 1)
            self.assertEqual(experiments.pending(), {})
            experiments.STATE_FILE.unlink()
            self.assertEqual(experiments.pending(), {})

    def test_both_clis_receive_the_same_instructions_and_notify_the_requester(self):
        self.profile = profiles.load("research", {"work_dir": str(self.profile.work_dir)})
        self.client.conversations_replies.return_value = {"messages": [{"ts": "100.1", "user": "U1", "text": "実験A"}]}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.slack.com/archives/C1/p1001"}
        observed = []

        def runner(prompt, session, model, profile, on_event, env=None):
            observed.append((prompt, profile.prompt))
            self.assertEqual(env[EXPERIMENT_DIR_ENV], str(self.job_dir))
            self.job_dir.mkdir(parents=True, exist_ok=True)
            (self.job_dir / "watch.json").write_text(json.dumps({"name": "実験 A"}))
            (self.job_dir / "run.log").touch()
            return ModelResult("実験を始めたよ", f"{model}-session")

        with (
            mock.patch.object(runner_module, "run_claude", runner),
            mock.patch.object(runner_module, "run_codex", runner),
        ):
            self.dispatch.run_turn(self.client, self.event, "実験Aを回して", "sonnet")
            sessions.SESSIONS_FILE.unlink()
            self.dispatch.run_turn(self.client, self.event, "実験Aを回して", "sol")
            self.assertEqual(observed[0][0], observed[1][0])
            self.assertNotIn(prompts.NEW_THREAD_HINT, observed[0][1])
            claude_plan, codex_plan = prompts.PLAN_TOOL["claude"], prompts.PLAN_TOOL["codex"]
            self.assertIn(codex_plan, observed[1][1])
            self.assertNotIn(claude_plan, observed[1][1])
            self.assertEqual(observed[0][1], observed[1][1].replace(codex_plan, claude_plan))
            for prompt, system in observed:
                self.assertNotIn("agent-help experiments", prompt)
                self.assertIn("agent-help experiments", system)
                self.assertNotIn("--compare", prompt)
                self.assertIn("開始・進捗", system)
                self.assertIn("詳しい結果は自動報告", system)
                self.assertIn("日本時間", system)
                self.assertIn("見積もれる", system)
            self.notify()
            self.assertEqual(self.reports, [])
            (self.job_dir / "result.json").write_text('{"exit_code": 0}')
            self.notify()
            self.notify()
        self.client.chat_postMessage.assert_not_called()
        [(channel, thread_ts, user, report)] = self.reports
        self.assertEqual((channel, thread_ts, user), ("C1", "100.1", "U1"))
        self.assertIn("実験「実験 A」", report)

    def test_poll_detects_early_result_without_racing_the_original_reply(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"A"}')
        with threadstate.record_turn("C1:100.1", "300.1", user="U1", job_dir=str(self.job_dir), experiment_ts="200.1"):
            self.notify()
            self.assertFalse(experiments.load())
            (self.job_dir / "started.json").write_text('{"started":1}')
            self.notify()
            key = "C1:100.1:200.1"
            self.assertEqual(experiments.load()[key]["status"], "running")
            (self.job_dir / "result.json").write_text('{"exit_code":0}')
            self.notify()
            ended = experiments.load()[key]["finished"]
            self.assertFalse(self.reports)
            self.assertFalse((self.profile.work_dir / LEDGER_FILE).exists())
        experiments.watch(**self.event, folder=self.job_dir)
        self.notify()
        self.notify()
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(experiments.load()[key]["finished"], ended)
        self.assertEqual(self.ledger().count(key + " -->"), 1)

    def test_accepted_correction_in_the_same_thread_precedes_automatic_report(self):
        self.watch_failed_experiment()
        with threadstate.record_turn("C1:100.1", "300.1", user="U1", job_dir=str(self.job_dir.parent / "300.1")):
            self.notify()
            self.assertFalse(self.reports)
        self.notify()
        self.assertEqual(len(self.reports), 1)

    def test_preparation_alone_does_not_reserve_thread(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"準備"}')
        self.request()
        self.assertFalse(experiments.load())
        later = self.job_dir.parent / "201.1"
        with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(later)}), \
                mock.patch.object(experiment_commands, "EXPERIMENTS_FILE", experiments.STATE_FILE):
            self.assertIsNone(experiment_commands.launch_conflict("C1:100.1", str(later / "result.json")))

    def test_budget_button_before_watch_restores_only_the_approved_launch(self):
        key = "C1:100.1"
        template = next(line.strip("`") for line in prompts.EXPERIMENT_INSTRUCTIONS.splitlines() if line.startswith("`nohup "))
        command = "AGENT_BUDGET_USD=2.50 " + template.replace("実験コマンド", "python train.py")
        self.enterContext(mock.patch.object(experiment_commands, "EXPERIMENTS_FILE", experiments.STATE_FILE))
        self.job_dir.mkdir(parents=True)

        def check(folder):
            with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(folder)}):
                event = {"tool_name": "Bash", "tool_input": {"command": command}}
                return guard.dispatch(event, key, prompts.AGENTS_DIR / "access/research.guard.toml", None)

        self.assertEqual(check(self.job_dir)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.request()
        item, = approvals.pending(key)
        shown, = threadstate.get(key)["approval_messages"]
        self.assertEqual(shown["ids"], [item["id"]])
        self.assertIn("2.50", item["command"])
        self.assertFalse(experiments.load())
        later = self.job_dir.parent / "201.1"
        later.mkdir()
        (later / "watch.json").write_text('{"name":"別の準備"}')
        self.request("承認する", ts="201.1")
        self.assertEqual(approvals.pending(key), [item])
        self.assertFalse(experiments.load())

        def launch(prompt, session, model, profile, on_event, env):
            folder = Path(env[EXPERIMENT_DIR_ENV])
            self.assertEqual(folder, self.job_dir)
            with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(folder.parent / "201.1")}):
                self.assertFalse(approvals.consume(key, command))
            (folder / "watch.json").write_text('{"name":"比較"}')
            self.assertIsNone(check(folder))
            (folder / "started.json").write_text('{"started":1234}')
            return ModelResult("開始")

        with mock.patch.object(runner_module, "run_claude", launch):
            self.assistant.answer_approval(self.client, {**self.event, "ts": "202.1"}, "opus", None, True, [item["id"]])
        self.assertEqual(experiments.load()[key + ":200.1"]["status"], "running")
        self.assertFalse(approvals.pending(key))
        self.assertIsNotNone(check(self.job_dir))

    def test_rejected_budget_change_never_reserves_an_experiment(self):
        key = "C1:100.1"
        command = "AGENT_BUDGET_USD=2.50 python update_limit.py --usd 2.50"
        rules = guard.load_rules(prompts.AGENTS_DIR / "access/research.guard.toml")
        self.assertEqual(guard.decide(command, rules, key)[0], "pending")
        item, = approvals.pending(key)
        self.request()
        self.assistant.answer_approval(self.client, {**self.event, "ts": "201.1"}, "opus", None, False, [item["id"]])
        self.assertFalse(approvals.consume(key, command))
        self.assertFalse(approvals.pending(key))
        self.assertFalse(experiments.load())

    def test_pending_without_a_linked_approval_is_distinct_and_still_monitored(self):
        from research_agent.infrastructure.entrypoints import operations

        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"A"}')
        (self.job_dir / "run.log").touch()
        experiments.watch(**self.event, folder=self.job_dir, approval_ids=())
        text = operations.summary(self.assistant.schedule.store)
        self.assertIn("開始待ち 0 件", text)
        self.assertIn("起動未確認 1 件", text)
        self.notify()
        self.assertFalse(self.reports)
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        self.notify()
        self.assertEqual(len(self.reports), 1)

    def test_partial_result_and_slack_failure_are_retried(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text(json.dumps({"name": "<@U2>"}))
        result = self.job_dir / "result.json"
        result.write_text('{"exit_code":')
        experiments.watch(**self.event, folder=self.job_dir)
        self.notify()
        self.assertEqual(self.reports, [])
        result.write_text('[' * 1100 + '0' + ']' * 1100)
        self.notify()
        self.assertEqual(self.reports, [])
        result.write_text('{"exit_code": 7}')
        self.report_error = RuntimeError("could not start")
        self.notify()
        self.report_error = None
        self.notify()
        self.notify()
        self.assertEqual(len(self.reports), 1)
        text = self.reports[0][3]
        self.assertNotIn("<@U2>", text)
        self.assertIn("終了コード 7", text)
        # 報告を頼み直しても、実験記録には 1 回だけ書く。リンクが取れなければ、そう書く
        ledger = self.ledger()
        self.assertEqual(ledger.count("\n## "), 1)
        self.assertIn("名前なし", ledger)
        self.assertIn("- スレッド：（リンクなし）", ledger)
        self.assertIn("終了コード 7\n- 結果：\n", ledger)
        marker = "<!-- research-agent:C1:100.1:200.1 -->"
        self.assertIn(marker, text)
        self.assertEqual(ledger.count(marker), 1)

    def test_assistant_restart_saves_an_experiment_before_clearing_the_interrupted_request(self):
        def start_experiment_and_crash(on_event):
            self.job_dir.mkdir(parents=True)
            (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
            die()

        self.during_claude = start_experiment_and_crash
        self.killed_in(self.request)
        self.during_claude = lambda on_event: None
        take = threadstate.take_unfinished_turns

        def take_and_crash(*args):
            take(*args)
            die()

        with mock.patch.object(threadstate, "take_unfinished_turns", take_and_crash):
            self.killed_in(self.start_assistant)
        self.start_assistant()
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        self.notify()
        self.assertEqual(self.reported(), ["【実験の終了】実験「実験 A」が終了コード 0 で終わった。確認した結果をこのスレッドに直接報告する。"])

    def watch_failed_experiment(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code":7}')
        experiments.watch(**self.event, folder=self.job_dir)

    def test_revoked_before_reporting_does_not_run_or_repeat(self):
        self.watch_failed_experiment()
        with mock.patch.object(replies.channels, "ALLOWED_USER_IDS", set()):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
        self.notify()
        self.assertEqual(experiments.load()["C1:100.1:200.1"]["delivery"], "held")
        self.assertFalse(self.runs() or self.posts() or self.reports)
        from research_agent.application.health import assess
        _, issues = assess([], experiments.load().values(), 0)
        self.assertIn("1件", issues["実験報告の保留"])

    def test_report_checks_the_workspace_again_after_inference(self):
        self.watch_failed_experiment()
        channel = {"profile": "default", "work_dir": str(self.profile.work_dir)}
        changed = {**channel, "work_dir": str(self.folder / "other")}
        with mock.patch.object(replies.channels, "current_entry", side_effect=[channel, channel, changed]):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running["C1:100.1:200.1"].join(5)
        self.notify()
        self.assertEqual(len(self.runs()), 1)
        self.assertFalse(self.posts())
        self.assertEqual(experiments.load()["C1:100.1:200.1"]["delivery"], "held")

    def test_mismatched_monitor_folder_is_held_before_inference(self):
        self.watch_failed_experiment()
        records = experiments.load()
        key = "C1:100.1:200.1"
        records[key]["folder"] = str(self.job_dir.parent / "201.1")
        experiments.STATE_FILE.write_text(json.dumps(records))
        with self.assertRaises(PermissionError):
            replies.report_profile(self.client, key, "C1", "100.1", "U1")
        self.assertEqual(experiments.load()[key]["delivery"], "held")

    def test_delivery_rechecks_before_upload_and_never_reposts(self):
        self.watch_failed_experiment()
        key = "C1:100.1:200.1"
        experiments.stage_report(key, "結果", "")
        files = workspace.report_dir(self.job_dir.parents[2], key)
        files.mkdir()
        (files / "plot.png").write_bytes(b"test")
        channel = {"profile": "default", "work_dir": str(self.profile.work_dir)}
        with mock.patch.object(replies.channels, "current_entry", side_effect=[channel, None]):
            self.notify()
        self.notify()
        self.assertEqual(self.posts(), ["結果"])
        self.assertEqual(experiments.load()[key]["delivery"], "held")
        self.request()
        self.client.files_upload_v2.assert_not_called()

    def test_saved_report_requires_the_original_workspace(self):
        self.watch_failed_experiment()
        key = "C1:100.1:200.1"
        experiments.stage_report(key, "結果", "")
        with mock.patch.object(replies.channels, "current_entry", return_value={
            "profile": "default", "work_dir": str(self.folder / "other"),
        }):
            self.notify()
        self.assertEqual(experiments.load()[key]["delivery"], "held")
        self.assertFalse(self.posts() or self.runs())

    def test_temporary_lookup_failure_retries_without_regenerating_the_report(self):
        self.watch_failed_experiment()
        experiments.stage_report("C1:100.1:200.1", "結果", "")
        with mock.patch.object(replies.channels, "current_entry", side_effect=TimeoutError):
            self.notify()
        self.assertFalse(self.posts())
        self.notify()
        self.notify()
        self.assertEqual(self.posts(), ["結果"])
        self.assertFalse(self.runs())

    def test_failed_report_still_delivers_the_exit_code_once(self):
        self.watch_failed_experiment()
        with mock.patch.object(runner_module, "run", return_value=ModelResult("モデルの実行失敗", failed=True)) as run:
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running["C1:100.1:200.1"].join(5)
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            run.assert_called_once()
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("終了コード 7", self.posts()[0])
        self.assertIn("モデルの実行失敗", self.posts()[0])

    def test_misplaced_report_does_not_publish_the_old_acknowledgement(self):
        self.watch_failed_experiment()
        (self.job_dir / "report.md").write_text("古い結果")

        def report(prompt, session, model, profile, on_event, env=None):
            self.assertNotIn("report.md", prompt)
            self.assertNotIn("材料を書いた", prompt)
            return ModelResult("材料を書いた\n")

        with mock.patch.object(runner_module, "run_claude", report), mock.patch.object(runner_module, "read_only") as rewrite:
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running["C1:100.1:200.1"].join(5)
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            rewrite.assert_not_called()
        [text] = self.posts()
        self.assertIn("終了コード 7", text)
        self.assertNotIn("古い結果", text)
        self.assertNotIn("材料を書いた", text)
        self.assertTrue(experiments.load()["C1:100.1:200.1"]["notified"])

    def test_unverified_report_keeps_the_exit_status_without_the_claim(self):
        self.watch_failed_experiment()
        outbox = self.job_dir.parents[2]
        (outbox / "incorrect.png").write_bytes(b"test")
        old = workspace.report_dir(outbox, "C1:100.1:200.1")
        old.mkdir()
        (old / "stale.png").write_bytes(b"test")
        with mock.patch.object(runner_module, "run", return_value=ModelResult("成功率90%")):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running["C1:100.1:200.1"].join(5)
        [text] = self.posts()
        self.assertIn("終了コード 7", text)
        self.assertIn("保留", text)
        self.assertNotIn("90%", text)
        self.assertIn("再実行せず", text)
        self.assertEqual(len(list((outbox / "unsent").rglob("incorrect.png"))), 1)
        self.assertEqual(len(list((old / "unsent").rglob("stale.png"))), 1)
        self.request()
        self.client.files_upload_v2.assert_not_called()

    def test_finished_experiment_is_reported_by_the_thread_model_once(self):
        # 会話の実行先とセッションは維持し、報告にだけ新しい文脈を使う。
        self.client.conversations_replies.return_value = [{"messages": [
            {"ts": "100.1", "user": "U1", "text": "精度を比較"},
            {"ts": "100.2", "user": "U2", "text": "対象外の発言"},
        ]}]
        def start(prompt, session, model, profile, on_event, env=None):
            self.job_dir.mkdir(parents=True, exist_ok=True)
            (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
            (self.job_dir / "run.log").touch()
            return ModelResult("実験を始めました", "codex-session")

        reports = []

        def report(prompt, session, model, profile, on_event, env=None):
            reports.append((prompt, session, model))
            on_event({"session_id": "temporary"})
            return ModelResult("結果・考察・次のアクション", "temporary")

        with mock.patch.object(runner_module, "run_codex", start):
            sessions.select_model("C1:100.1", "astra")
            self.dispatch.run_turn(self.client, self.event, "実験Aを回して", "astra")
        (self.job_dir / "result.json").write_text('{"exit_code": 143}')
        with (mock.patch.object(runner_module, "run_codex", report),
              mock.patch("research_agent.infrastructure.slack.handoff.ALLOWED_USER_IDS", {"U1"}),
              mock.patch("research_agent.infrastructure.slack.attachments.earlier_posts") as earlier):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            for thread in threading.enumerate():
                if thread.name.startswith("experiment-"):
                    thread.join(5)
        self.client.chat_postMessage.assert_not_called()
        [(prompt, session, model)] = reports
        self.assertEqual((session, model), (None, "sol"))
        self.assertEqual(sessions.get("C1:100.1", "sol"), "codex-session")
        self.assertEqual(prompt.count("精度を比較"), 1)
        self.assertNotIn("対象外の発言", prompt)
        earlier.assert_not_called()
        self.assertIn("【実験の終了】実験「実験 A」が終了コード 143", prompt)
        self.assertIn(prompts.experiments["report_format"], prompts.executor_instructions("research"))
        self.assertIn(prompts.experiments["report_format"], prompt)
        headings = ["**結論**", "**結果**", "**考察**", "**Next Action**"]
        self.assertEqual([line.split("　")[0] for line in prompt.splitlines() if line.startswith("**")], headings)
        self.assertIn("Markdown 表", prompt)
        self.assertIn("必ず1枚", prompt)
        self.assertIn("追加・訂正・未解決", prompt)
        self.assertEqual(self.posts()[-1], "結果・考察・次のアクション")

    def test_held_report_counts_as_failed_without_repeating_the_notice(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        experiments.watch(**self.event, folder=self.job_dir)
        key = "C1:100.1:200.1"
        with mock.patch("support.REPLY", "成功率99%"):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running[key].join(5)
        self.notify()
        [posted] = self.posts()
        self.assertIn("結論は保留", posted)
        self.assertNotIn("99%", posted)
        self.assertTrue(experiments.load()[key]["notified"])
        [trace] = self._read("traces.jsonl")
        self.assertEqual((trace["outcome"], trace["failure_stage"]), ("failed", "reporter"))
        self.assertFalse(trace["runs"][0]["failed"])

    def test_posted_report_is_not_repeated_if_saving_the_receipt_fails(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        experiments.watch(**self.event, folder=self.job_dir)
        key = "C1:100.1:200.1"
        with mock.patch.object(experiments, "mark_notified", return_value=False):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running[key].join(5)
        self.notify()
        self.assertEqual(self.posts(), ["返答"])
        self.assertTrue(experiments.load()[key]["notified"])

    def test_failed_attachment_does_not_repeat_report_or_claim_delivery(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.job_dir.parents[2] / name).write_text("test")
        experiments.watch(**self.event, folder=self.job_dir)
        self.client.files_upload_v2.side_effect = [None, TimeoutError(), None]
        key = "C1:100.1:200.1"
        notifications.notify_ready(self.client, self.dispatch.report_experiment)
        notifications.notifications._running[key].join(5)
        with mock.patch.object(notifications, "notifications", notifications.Notifications()):
            self.notify()
        self.assertEqual(self._read("traces.jsonl")[-1]["failure_stage"], "delivery")
        self.assertEqual(experiments.load()[key]["delivery"], "partial")
        self.assertFalse(experiments.load()[key].get("notified"))
        self.assertEqual(self.posts().count("返答"), 1)
        self.assertIn("確認できません", self.posts()[-1])
        self.assertEqual(self.client.files_upload_v2.call_count, 3)
        self.assertEqual(len(self.runs()), 1)
        files = workspace.report_dir(self.job_dir.parents[2], key)
        self.assertEqual(len(list((files / "sent").iterdir())), 2)
        self.assertEqual(len(list((files / "unknown").rglob("b.txt"))), 1)

    def test_write_failure_keeps_the_previous_state(self):
        from research_agent.infrastructure.storage import files

        path = threadstate.THREADS_FILE
        path.write_text('{"thread": {"turns": {}}}')
        original = path.read_bytes()
        for error in (PermissionError(), OSError(28, "full")):
            with mock.patch.object(files.Path, "replace", side_effect=error), self.assertRaises(OSError):
                threadstate.update("thread", turns={"new": {}})
            self.assertEqual(path.read_bytes(), original)

    def test_confirm_delivery_requires_a_stopped_service_and_unconfirmed_report(self):
        import fcntl

        from research_agent.infrastructure.entrypoints.cli import confirm_delivery
        from research_agent.infrastructure.settings import config

        key = "C1:100.1:200.1"
        self.enterContext(mock.patch.object(config, "RUNTIME_DIR", self.folder))
        experiments.STATE_FILE.write_text(json.dumps({key: {"delivery": "partial", "report": {"text": "結果"}}}))
        with (self.folder / "assistant.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                confirm_delivery(key)
        confirm_delivery(key)
        self.assertTrue(experiments.load()[key]["notified"])
        with self.assertRaises(ValueError):
            confirm_delivery(key)
        experiments.STATE_FILE.write_text(json.dumps({key: {"delivery": "held"}}))
        confirm_delivery(key)
        self.assertTrue(experiments.load()[key]["notified"])
        self.assertFalse(self.posts())

    def test_report_receipt_survives_retry_and_drops_private_fields(self):
        self.watch_failed_experiment()
        key = "C1:100.1:200.1"
        records = experiments.load()
        records[key].update(started=100, finished=900)
        experiments.STATE_FILE.write_text(json.dumps(records))
        experiments.stage_report(key, "private result", "private footer", verified=True)
        folder = workspace.report_dir(self.job_dir.parents[2], key)
        folder.mkdir()
        for name in ("a.png", "b.PNG", "notes.txt"):
            (folder / name).write_bytes(b"data")
        with mock.patch.object(replies.channels, "current_entry", side_effect=TimeoutError):
            self.notify()
        self.assertNotIn("receipt", experiments.load()[key])
        with mock.patch.object(replies, "reply", replies.post), mock.patch.object(replies, "SLACK_CHUNK", 8):
            self.notify()
            self.notify()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(self.client.files_upload_v2.call_count, 3)
        saved = experiments.load()[key]
        self.assertEqual(saved["receipt"], {"mentioned": True, "png": True, "verified": True})
        for value in ("private", "a.png", "U1", "folder", "thread_ts"):
            self.assertNotIn(value, str(saved))

    def test_failed_upload_and_manual_confirmation_do_not_claim_automatic_delivery(self):
        self.watch_failed_experiment()
        key = "C1:100.1:200.1"
        experiments.stage_report(key, "結果", "", verified=True)
        folder = workspace.report_dir(self.job_dir.parents[2], key)
        folder.mkdir()
        (folder / "plot.png").write_bytes(b"data")
        self.client.files_upload_v2.side_effect = TimeoutError()
        with mock.patch.object(replies, "reply", replies.post):
            self.notify()
            self.notify()
        self.assertEqual(experiments.load()[key]["delivery"], "partial")
        self.client.files_upload_v2.assert_called_once()
        experiments.mark_notified(key, manual=True)
        self.assertNotIn("receipt", experiments.load()[key])

    def test_unverified_text_without_artifacts_is_counted_once(self):
        self.watch_failed_experiment()
        key = "C1:100.1:200.1"
        with mock.patch.object(replies, "reply", replies.post), mock.patch.object(runner_module, "run", return_value=ModelResult("成功率90%")):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running[key].join(5)
        self.assertEqual(experiments.load()[key]["receipt"], {"mentioned": False, "png": False, "verified": False})

    def test_report_mentions_only_the_requester_once_after_ten_minutes(self):
        key = "C1:100.1:200.1"
        record = {**self.event, "status": "completed", "started": 100, "finished": 700}
        with mock.patch.object(replies.channels, "ALLOWED_USER_IDS", {"U1"}), mock.patch.object(replies, "SLACK_CHUNK", 3):
            for change, expected in (({}, True), ({"status": "failed"}, True), ({"finished": 699.9}, False),
                                     ({"started": None}, False), ({"user": "U2"}, False), ({"channel": "C2"}, False),
                                     ({"thread_ts": "other"}, False), ({"status": "stopped"}, False)):
                with self.subTest(change=change):
                    experiments.STATE_FILE.write_text(json.dumps({key: record | change}))
                    self.client.chat_postMessage.reset_mock()
                    replies.post(self.client, "C1", "100.1", "<@U2> <@U1> abcdef", footer="1m", report_key=key)
                    first, last = [call.kwargs for call in self.client.chat_postMessage.call_args_list]
                    self.assertEqual(first["text"], "<@U1>\nabc" if expected else "abc")
                    self.assertEqual(last["text"], "def\n\n1m")
                    self.assertEqual(first["blocks"][-1], {"type": "markdown", "text": "abc"})
                    if expected:
                        self.assertEqual(first["blocks"][0]["text"], {"type": "mrkdwn", "text": "<@U1>"})
                    self.assertNotIn("<@", str(last["blocks"]))
                    self.assertEqual(experiments.load()[key]["delivery"], "attachments")

    def test_split_report_does_not_resend_the_first_part_after_timeout(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        experiments.watch(**self.event, folder=self.job_dir)
        key = "C1:100.1:200.1"
        experiments.stage_report(key, "abcdef", "")
        self.client.chat_postMessage.side_effect = [{"ts": "1"}, TimeoutError()]
        with mock.patch.object(replies, "SLACK_CHUNK", 3), self.assertRaises(TimeoutError):
            replies.post(self.client, "C1", "100.1", "abcdef", report_key=key)
        self.notify()
        self.assertEqual(experiments.load()[key]["delivery"], "partial")
        self.assertFalse(self.posts())

    def test_size_limit_and_pending_files_are_not_reported_as_sent(self):
        outbox = self.folder / "files"
        outbox.mkdir()
        (outbox / "a.txt").write_text("123")
        (outbox / "b.txt").write_text("1")
        with mock.patch.object(replies, "MAX_ATTACHMENT_BYTES", 2), self.assertRaises(RuntimeError):
            replies.upload_outbox(self.client, "C1", "100.1", outbox)
        self.assertTrue((outbox / "sent/b.txt").exists())
        self.assertTrue(list((outbox / "unsent").rglob("a.txt")))
        replies.upload_outbox(self.client, "C1", "100.1", outbox)
        self.client.files_upload_v2.assert_called_once()

    def test_corrupt_thread_state_is_preserved(self):
        threadstate.THREADS_FILE.write_text('{"unreadable":')
        with self.assertRaises(ValueError):
            threadstate.update("C1:100.1", brief="new")
        self.assertEqual(threadstate.THREADS_FILE.read_text(), '{"unreadable":')

    def test_failed_delivery_reuses_the_saved_report_after_restart(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        experiments.watch(**self.event, folder=self.job_dir)
        key = "C1:100.1:200.1"
        outbox = self.job_dir.parents[2]
        (outbox / "plot.png").write_bytes(b"plot")
        with mock.patch("research_agent.infrastructure.slack.replies.reply", side_effect=RuntimeError("Slack")):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running[key].join(5)
        self.assertIn("report", experiments.load()[key])
        (outbox / "later.txt").write_text("later")
        self.assertEqual(len(self.runs()), 1)
        with mock.patch.object(notifications, "notifications", notifications.Notifications()):
            self.notify()
            self.notify()
        self.assertEqual(self.posts(), ["返答"])
        self.client.files_upload_v2.assert_called_once()
        self.assertEqual(self.client.files_upload_v2.call_args.kwargs["filename"], "plot.png")
        self.assertEqual(workspace.unsent(outbox), [outbox / "later.txt"])
        self.assertEqual(self.reports, [])
        self.assertTrue(experiments.load()[key]["notified"])
        self.assertNotIn("report", experiments.load()[key])

    def test_restart_during_report_keeps_one_ledger_entry_and_a_pending_notification(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        experiments.watch(**self.event, folder=self.job_dir)
        worker = mock.Mock()
        dispatch = mock.Mock(return_value=worker)
        with mock.patch.object(notifications, "notifications", notifications.Notifications()):
            notifications.notify_ready(self.client, dispatch)
            notifications.notify_ready(self.client, dispatch)
            dispatch.assert_called_once()
        with mock.patch.object(notifications, "notifications", notifications.Notifications()):
            self.notify()
            self.notify()
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(self.ledger().count("\n## "), 1)

    def test_stopped_experiment_is_not_reported(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        experiments.watch(**self.event, folder=self.job_dir)
        (self.job_dir / "stopped.json").write_text('{"stopped": 1}')
        (self.job_dir / "result.json").write_text('{"exit_code": 143}')
        self.notify()
        self.notify()
        self.assertEqual(self.reports, [])
        self.assertEqual(json.loads(experiments.STATE_FILE.read_text()), {"C1:100.1:200.1": {"notified": True, "name": "実験 A", "status": "stopped", "exit_code": 143}})
        self.assertIn("実験 A\n", self.ledger())
        self.assertIn("、止めた\n", self.ledger())

    def test_finished_experiment_is_added_to_the_workspace_ledger(self):
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.slack.com/archives/C1/p1001"}
        for ts, name in (("200.1", "実験 A"), ("201.1", "実験 B")):
            folder = self.job_dir.parent / ts
            folder.mkdir(parents=True)
            (folder / "watch.json").write_text(json.dumps({"name": name}))
            experiments.watch(**{**self.event, "ts": ts}, folder=folder)
            (folder / "result.json").write_text('{"exit_code": 0}')
            self.notify()
        ledger = self.ledger()
        self.assertTrue(ledger.startswith("# 実験記録\n"))
        self.assertEqual(ledger.count("\n## "), 2)
        self.assertLess(ledger.index("実験 A"), ledger.index("実験 B"))
        self.assertIn("- スレッド：https://example.slack.com/archives/C1/p1001\n", ledger)
        self.assertIn("終了コード 0", ledger)
        self.assertIn("EXPERIMENTS.md", self.reports[0][3])

    def test_concurrent_launches_and_retry_execute_only_once(self):
        self.job_dir.mkdir(parents=True)
        result = self.job_dir / "result.json"
        counter = self.folder / "counter"
        command = ["/bin/sh", EXPERIMENT_WRAPPER, result, "--", "/bin/sh", "-c", 'echo once >> "$1"; sleep 0.1; exit 7', "sh", counter]
        children = [subprocess.Popen(command, stderr=subprocess.DEVNULL) for _ in range(8)]
        self.assertEqual(sorted(p.wait(timeout=5) for p in children), [7] + [75] * 7)
        self.assertEqual(subprocess.run(command, stderr=subprocess.DEVNULL).returncode, 75)
        self.assertEqual(counter.read_text(), "once\n")
        self.assertEqual(json.loads(result.read_text()), {"exit_code": 7})

    def test_button_receipt_follows_recording_and_is_removed_after_reply(self):
        key = "C1:100.1"
        approval_id = approvals.request(key, "train", "実験")
        self.request()
        events = []

        def receipt(**kwargs):
            turn = threadstate.get(key)["turns"]["201.1"]
            events.append((turn["approval"], len(approvals.pending(key)), kwargs))

        self.client.chat_update.side_effect = receipt
        self.client.chat_delete.side_effect = lambda **kwargs: events.append(("deleted", kwargs["ts"]))
        self.during_claude = lambda _: events.append("model")
        with mock.patch.object(replies, "reply", side_effect=lambda *args, **kwargs: events.append("reply")):
            self.assistant.answer_approval(self.client, {**self.event, "ts": "201.1"}, "opus", None, False, [approval_id])
        self.assertEqual(events, [
            ("rejected", 0, {"channel": "C1", "ts": "300.1", "text": "却下を受け付けました。", "blocks": []}),
            "model", "reply", ("deleted", "300.1"),
        ])
        self.client.chat_postMessage.assert_called_once()
        self.assertFalse(approvals.consume(key, "train"))
        self.assertFalse(threadstate.get(key)["approval_messages"])

    def test_failed_receipt_removes_buttons_without_losing_the_decision(self):
        key = "C1:100.1"
        approval_id = approvals.request(key, "train", "実験")
        self.request()
        self.client.chat_update.side_effect = TimeoutError
        self.assistant.answer_approval(self.client, {**self.event, "ts": "201.1"}, "opus", None, True, [approval_id])
        self.client.chat_delete.assert_called_once_with(channel="C1", ts="300.1")
        self.assertEqual(len(self.runs()), 2)
        self.assertTrue(approvals.consume(key, "train"))
        self.assertFalse(approvals.consume(key, "train"))

    def test_approval_keeps_original_directory_and_one_record(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        approval_id = approvals.request("C1:100.1", "train", "実験")
        self.request()
        key = "C1:100.1:200.1"
        self.assertEqual(experiments.load()[key]["status"], "pending")

        def launch(prompt, session, model, profile, on_event, env):
            self.assertEqual(env[EXPERIMENT_DIR_ENV], str(self.job_dir))
            (self.job_dir / "started.json").write_text('{"started":1234}')
            return ModelResult("開始")

        with mock.patch.object(runner_module, "run_claude", launch):
            self.assistant.answer_approval(self.client, {**self.event, "ts": "201.1"}, "opus", None, True, [approval_id])
        self.assertEqual(list(experiments.load()), [key])
        self.assertEqual(experiments.load()[key]["status"], "running")
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        self.notify()
        self.assertEqual(experiments.load()[key]["status"], "completed")
        self.assertEqual(len(self.reports), 1)

    def test_withdrawing_the_documented_launch_does_not_leave_a_phantom_experiment(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        template = next(line.strip("`") for line in prompts.EXPERIMENT_INSTRUCTIONS.splitlines() if line.startswith("`nohup "))
        rules = prompts.AGENTS_DIR / "access/research.guard.toml"

        def call(command):
            return guard.dispatch({"tool_name": "Bash", "tool_input": {"command": command}}, "C1:100.1", rules, None)

        with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(self.job_dir)}):
            launch = template.replace("実験コマンド", "tmux new-session -d train")
            self.assertEqual(call(launch)["hookSpecificOutput"]["permissionDecision"], "deny")
            item, = approvals.pending("C1:100.1")
            self.assertEqual(item["command"], launch)
            call("agent-approval --withdraw " + item["id"])
            self.assertFalse((self.job_dir / "started.json").exists())
            self.request()
        self.notify()
        self.assertEqual(self.reports, [])
        self.assertEqual(experiments.load()["C1:100.1:200.1"]["status"], "stopped")

    def test_withdrawal_does_not_cancel_a_different_turn_in_the_same_thread(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        command = f'/bin/sh {EXPERIMENT_WRAPPER} "${EXPERIMENT_DIR_ENV}/result.json" -- tmux new-session -d train'
        with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(self.job_dir.parent / "199.1")}):
            old = approvals.request("C1:100.1", command, "実験")
        with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(self.job_dir)}):
            approvals.withdraw_requests("C1:100.1", [old])
            (self.job_dir / "run.log").touch()
            self.request()
        self.assertEqual(experiments.load()["C1:100.1:200.1"]["status"], "pending")
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        self.notify()
        self.assertEqual(len(self.reports), 1)

    def test_withdrawing_a_read_of_result_does_not_cancel_launch(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(self.job_dir)}):
            item = approvals.request("C1:100.1", f"cat {self.job_dir}/result.json", "確認")
            approvals.withdraw_requests("C1:100.1", [item])
            self.assertFalse((self.job_dir / "withdrawn.json").exists())

    def test_withdrawn_launch_is_closed_only_when_no_replacement_is_pending(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        key = "C1:100.1:200.1"
        command = f"/bin/sh {EXPERIMENT_WRAPPER} {self.job_dir}/result.json -- train"
        with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(self.job_dir)}):
            first = approvals.request("C1:100.1", command, "実験")
            approvals.withdraw_requests("C1:100.1", [first])
            self.assertFalse((self.job_dir / "started.json").exists())
            replacement = approvals.request("C1:100.1", command + " --new", "実験")
            self.request()
            self.assertEqual(experiments.load()[key]["approval_ids"], [replacement])
            approvals.withdraw_requests("C1:100.1", [replacement])
            self.request()
        self.assertEqual(experiments.load()[key]["status"], "stopped")
        self.notify()
        self.assertFalse(self.reports)

    def test_rejecting_the_last_approval_closes_only_unstarted_experiments(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        ids = [approvals.request("C1:100.1", command, "実験") for command in ("prepare", "train")]
        self.request()
        key = "C1:100.1:200.1"
        for i, approval_id in enumerate(ids):
            self.assistant.answer_approval(self.client, {**self.event, "ts": f"20{i + 1}.1"}, "opus", None, False, [approval_id])
            self.assertEqual(experiments.load()[key]["status"], "pending" if i == 0 else "stopped")
        self.notify()
        self.assertEqual(self.reports, [])
        result = subprocess.run(["/bin/sh", EXPERIMENT_WRAPPER, self.job_dir / "result.json", "--", "true"], stderr=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 75)
        self.assertEqual([r["approval"] for r in self._read("traces.jsonl")], [None, "rejected", "rejected"])

    def test_launch_uses_the_scope_confirmed_after_approval(self):
        self.job_dir.mkdir(parents=True)
        watch = self.job_dir / "watch.json"
        watch.write_text('{"name":"全体の比較"}')
        experiments.watch(**self.event, folder=self.job_dir)
        watch.write_text('{"name":"前半の照合"}')
        (self.job_dir / "started.json").write_text('{"started":1234}')
        self.notify()
        watch.write_text('{"name":"開始後の変更"}')
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        self.notify()
        self.assertIn("前半の照合", self.ledger())
        self.assertIn("前半の照合", self.reported()[0])

    def test_a_failed_registration_never_restarts_the_model(self):
        def launch(on_event):
            self.job_dir.mkdir(parents=True)
            (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
            (self.job_dir / "started.json").write_text('{"started":1234}')

        self.during_claude = launch
        with mock.patch.object(experiments, "_save", side_effect=OSError(28, "full")):
            with self.assertRaises(OSError):
                self.request()
            self.assertIn("200.1", threadstate.get("C1:100.1")["turns"])
            self.start_assistant()
            self.assertIn("200.1", threadstate.get("C1:100.1")["turns"])
            self.assertEqual(len(self.runs()), 1)
        self.start_assistant()
        self.assertFalse(threadstate.get("C1:100.1").get("turns"))
        self.assertEqual(experiments.load()["C1:100.1:200.1"]["status"], "running")
        self.assertEqual(len(self.runs()), 1)

    def test_a_broken_watch_does_not_hide_the_start_record(self):
        def launch(on_event):
            self.job_dir.mkdir(parents=True)
            (self.job_dir / "watch.json").write_text('{')
            (self.job_dir / "started.json").write_text('{"started":1234}')
            die()

        self.during_claude = launch
        self.killed_in(self.request)
        self.during_claude = lambda _: None
        self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(experiments.load()["C1:100.1:200.1"]["status"], "running")
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        self.notify()
        self.notify()
        self.assertEqual(len(self.reports), 1)

    def test_corrupt_start_is_held_until_repaired(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        (self.job_dir / "started.json").write_text('{')
        threadstate.update("C1:100.1", turns={"200.1": {
            "job_dir": str(self.job_dir), "user": "U1", "prompt": "再実行しない", "model": "opus",
            "profile": self.profile.name, "workspace": str(self.profile.work_dir.resolve())}})
        self.start_assistant()
        self.assertIn("200.1", threadstate.get("C1:100.1").get("turns", {}))
        self.assertEqual(self.runs(), [])
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        self.start_assistant()
        self.notify()
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(self.runs(), [])

    def test_restart_only_monitors_a_started_experiment(self):
        def launch(on_event):
            self.job_dir.mkdir(parents=True)
            (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
            (self.job_dir / "started.json").write_text('{"started":1234}')
            die()

        self.during_claude = launch
        self.killed_in(self.request)
        self.during_claude = lambda _: None
        self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.notify()
        self.assertEqual(self.reports, [])
        (self.job_dir / "result.json").write_text('{"exit_code":7}')
        self.notify()
        self.notify()
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(experiments.load()["C1:100.1:200.1"]["status"], "failed")

    @unittest.skipUnless(sys.platform == "linux", "Linux の flock が必要")
    def test_absent_result_is_a_failure_only_after_lock_release(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        with subprocess.Popen(["/bin/sh", EXPERIMENT_WRAPPER, self.job_dir / "result.json", "--", "/bin/sh", "-c", "echo ready; read line"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            self.assertEqual(child.stdout.readline(), b"ready\n")
            experiments.watch(**self.event, folder=self.job_dir)
            self.notify()
            self.assertEqual(self.reports, [])
            child.kill()
            child.communicate(timeout=5)
        self.notify()
        self.assertIn("実験の中断", self.reported()[0])
        self.assertIsNone(experiments.load()["C1:100.1:200.1"]["exit_code"])

    def test_wrapper_records_exit_code_from_a_real_command(self):
        wrapper = Path(__file__).resolve().parents[1] / "bin" / "agent-experiment"
        self.job_dir.mkdir(parents=True)
        result = subprocess.run(["/bin/sh", wrapper, self.job_dir / "result.json", "--", "/bin/sh", "-c", "exit 7"])
        self.assertEqual(result.returncode, 7)
        self.assertEqual(json.loads((self.job_dir / "result.json").read_text()), {"exit_code": 7})

    def run_plan(self, events, *, model="sonnet", ts="200.1", user="U1", is_error=False):
        def runner(prompt, session, model, profile, on_event, env=None):
            progress = ClaudeProgress()
            for event in events:
                on_event(progress.translate(event) if model == "sonnet" else event)
            return ModelResult("実験の進捗", "session-1", failed=is_error)

        with mock.patch.object(runner_module, "run_claude" if model == "sonnet" else "run_codex", runner):
            self.dispatch.run_turn(self.client, {**self.event, "ts": ts, "user": user}, "実験を進めて", model)
        self.notify()

    def notifications(self):
        return [call.kwargs["text"] for call in self.client.chat_postMessage.call_args_list if call.kwargs["text"].startswith("<@")]

    def test_failed_model_does_not_ask_for_a_reply(self):
        self.run_plan([*created("1", "集計"), *updated("1", "in_progress")], is_error=True)
        self.assertEqual(self.client.chat_update.call_args.kwargs["text"], "中断")
        self.assertEqual(threadstate.get("C1:100.1")["plan"]["title"], "中断")

    def test_claude_finishes_without_an_extra_mention(self):
        self.run_plan([*created("1", "準備"), *created("2", "実行"), *created("3", "結果確認"), *updated("1", "completed")])
        self.run_plan([*updated("2", "completed")], ts="201.1", user="U2")
        self.assertEqual(self.notifications(), [])
        self.run_plan([*updated("3", "completed")], ts="202.1", user="U2")
        self.assertEqual(self.notifications(), [])

    def test_codex_finishes_without_an_extra_mention(self):
        pending = {str(i): {"subject": str(i), "status": "pending"} for i in range(1, 5)}
        done = {key: {**item, "status": "completed"} for key, item in pending.items()}
        self.run_plan([{"type": "progress", "tasks": pending}, {"type": "progress", "tasks": done}, {"type": "progress", "tasks": done}], model="sol")
        self.notify()
        self.assertEqual(self.notifications(), [])

        self.assertFalse(experiments.load())
        self.client.chat_delete.assert_called_once()

    def test_old_plan_completion_is_retired_without_posting(self):
        key = "plan:C1:100.1:200.1"
        with mock.patch.object(experiments, "load", return_value={key: {"user": "U1"}}), \
                mock.patch.object(experiments, "mark_notified", return_value=True) as mark:
            self.notify()
        mark.assert_called_once_with(key)
        self.client.chat_postMessage.assert_not_called()

    def test_background_experiment_waits_for_exit_and_sends_only_one_notice(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        (self.job_dir / "run.log").touch()
        self.run_plan([*created("1", "準備"), *created("2", "実行"), *created("3", "記録"), *updated("1", "completed")])
        self.run_plan([*updated("2", "completed"), *updated("3", "completed")], ts="201.1")
        self.assertEqual(self.notifications(), [])
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        self.notify()
        self.notify()
        self.assertEqual(self.notifications(), [])
        self.assertEqual(len(self.reports), 1)
