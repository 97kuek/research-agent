"""実際の予定と利用量の記録を一時フォルダに置き、CLI と Slack だけを差し替える。"""

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest import mock

from slack_sdk.errors import SlackApiError

for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from src import config, controls, profiles, scheduler, sessions, threadstate, workspace
from src.usage import Usage


def report(on_event, session, incoming, cached, outgoing):
    on_event({"type": "thread.started", "session_id": session})
    on_event({"type": "turn.completed", "usage": {
        "input_tokens": incoming, "cached_input_tokens": cached, "output_tokens": outgoing,
    }})


def run_turn(client, channel, thread, prompt, resume, model, profile, usage, env, continues):
    usage.start_attempt()
    report(usage.on_event, "job-session", 200, 80, 30)
    return "集計結果", "job-session", False


class SchedulerCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(threadstate, "THREADS_FILE", self.root / "threads.json"))
        self.enterContext(mock.patch.object(sessions, "SESSIONS_FILE", self.root / "sessions.json"))
        self.enterContext(mock.patch.object(config, "ALLOWED_USER_IDS", {"U1"}))
        work = self.root / "work"
        work.mkdir()
        self.profile = profiles.load("research", dict(work_dir=str(work), model="opus", effort="low", git_sync=True))
        self.lookup = self.enterContext(mock.patch.object(profiles, "from_info", return_value=self.profile))
        self.client = mock.Mock(spec=["conversations_info", "auth_test", "conversations_replies"])
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.return_value = {"messages": []}
        self.info = {"id": "C1", "is_member": True, "is_archived": False}
        self.client.conversations_info.return_value = {"channel": self.info}
        self.turn = mock.Mock(side_effect=run_turn)
        self.post, self.upload = mock.Mock(return_value="200.1"), mock.Mock()
        self.store = controls.store()
        self.params = dict(
            owner="U1", channel="C1", thread="100.1", task="昨日の売上を商品別に集計して",
            cron="0 8 * * *", timezone="Asia/Tokyo", lead_minutes=15, model="sol", effort="high",
            scope=controls.scope(self.profile), now=datetime.fromisoformat("2026-02-10T06:00:00+09:00").timestamp(),
        )
        self.job = self.store.save(**self.params)
        self.due = self.job["next_at"]
        self.start = self.due - 15 * 60

    def prepare(self, offset=0):
        run = self.store.claim(self.start + offset)
        with mock.patch.object(scheduler, "time") as clock:
            clock.time.return_value = self.start + offset + 5
            scheduler.execute(self.client, self.store, run, self.turn)
        return run

    def deliver(self, ready):
        scheduler.deliver(self.client, self.store, ready, self.post, self.upload)

    def prepare_delivery(self):
        self.prepare()
        self.turn.assert_called_once()
        return self.store.take_ready(self.due)

    def assert_delivery_blocked(self, ready):
        self.deliver(ready)
        self.post.assert_not_called()
        self.upload.assert_not_called()


class SchedulerTest(SchedulerCase):
    def test_each_run_uses_a_fresh_session_and_outbox(self):
        key = sessions.thread_key("C1", "100.1")
        sessions.save(key, "manual-session", "codex")
        threadstate.update(key, model="astra", effort="medium", brief="対話の内容")
        run = self.prepare()
        self.turn.assert_called_once()
        _, channel, thread, prompt, resume, model, profile, _, env, continues = self.turn.call_args.args
        self.assertEqual((channel, thread, resume, model, profile.effort, continues),
                         ("C1", "100.1", None, "sol", "high", 0))
        self.assertIn("2026-02-10 08:00 Asia/Tokyo", prompt)
        self.assertIn(self.job["task"], prompt)
        self.assertNotIn("対話の内容", prompt + profile.prompt)
        self.assertFalse(profile.git_sync)
        self.assertFalse(json.loads(profile.settings)["autoMemoryEnabled"])
        self.assertIsNone(profile.request_dir)
        self.assertNotIn("schedule_task", profile.prompt)
        self.assertNotIn("propose_improvement", profile.prompt)
        self.assertEqual(env, {"AGENT_THREAD": f"scheduled:{run['run_id']}", "AGENT_SCOPE": self.job["scope"]})
        outbox = workspace.outbox_dir(self.profile.work_dir, f"job-{run['run_id']}")
        self.assertEqual(profile.edit_dir, outbox)
        self.assertIn(str(outbox), profile.prompt)
        self.deliver(self.store.take_ready(self.due))
        usage = json.loads((self.root / "usage.jsonl").read_text())
        self.post.assert_called_once_with(self.client, "C1", "100.1", "集計結果", metadata=mock.ANY,
                                          footer=mock.ANY, reply_id=usage["reply_id"])
        self.assertTrue(self.post.call_args.kwargs["footer"].endswith(" / Sol 6.2 (high) / 230 tokens"))
        self.upload.assert_called_once_with(self.client, "C1", "100.1", outbox, scheduled=True)
        self.assertEqual(sessions.get(key, "codex"), "manual-session")
        self.assertFalse(self.store.current(run["run_id"]))

        self.prepare(offset=24 * 60 * 60)
        self.assertEqual(self.turn.call_count, 2)
        _, _, _, prompt, resume, _, next_profile, _, next_env, _ = self.turn.call_args.args
        self.assertIsNone(resume)
        self.assertNotEqual(next_profile.edit_dir, outbox)
        self.assertNotEqual(next_env["AGENT_THREAD"], env["AGENT_THREAD"])
        self.assertNotIn(str(outbox), next_profile.prompt)
        self.assertIn("2026-02-11 08:00", prompt)

    def test_scheduled_usage_does_not_change_manual_token_baseline(self):
        key = sessions.thread_key("C1", "100.1")
        first = Usage(key, "sol", "medium", None, False)
        report(first.on_event, "manual", 1000, 800, 100)
        first.finish(False)
        self.prepare()
        self.assertEqual(list(json.loads(threadstate.THREADS_FILE.read_text())), [key])
        second = Usage(key, "sol", "medium", "manual", False)
        report(second.on_event, "manual", 1120, 900, 110)
        self.assertTrue(second.finish(False).endswith(" / 130 tokens"))
        records = [json.loads(line) for line in (self.root / "usage.jsonl").read_text().splitlines()]
        self.assertEqual((records[-1]["input_tokens"], records[-1]["output_tokens"], records[-1]["cache_tokens"]),
                         (20, 10, 100))
        self.assertEqual([(r["scheduled"], r["total_tokens"]) for r in records],
                         [(False, 1100), (True, 230), (False, 130)])

    def test_revoked_owner_cannot_start(self):
        config.ALLOWED_USER_IDS.clear()
        run = self.prepare()
        self.turn.assert_not_called()
        self.client.conversations_info.assert_not_called()
        self.assertFalse(self.store.current(run["run_id"]))
        self.assertIsNone(self.store.take_ready(self.due))

    def test_bot_removed_before_execution(self):
        self.info["is_member"] = False
        self.prepare()
        self.turn.assert_not_called()
        self.assertIsNone(self.store.take_ready(self.due))

    def test_workspace_changed_after_preparation(self):
        ready = self.prepare_delivery()
        self.lookup.return_value = replace(self.profile, work_dir=self.root / "other")
        self.assert_delivery_blocked(ready)

    def test_developer_document_exclusion_preserves_schedules_but_permission_changes_do_not(self):
        # 旧版の登録時に保存した値を再現する。
        settings = json.loads(self.profile.settings)
        settings["claudeMdExcludes"].remove(str(config.ROOT_DIR / "AGENTS.md"))
        fields = [str(self.profile.work_dir.resolve()), self.profile.name, json.dumps(settings, ensure_ascii=False),
                  (config.PROFILES_DIR / self.profile.name / "guard.toml").read_text()]
        previous = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
        self.assertEqual(self.job["scope"], previous)
        settings["permissions"]["allow"].remove("Bash")
        self.lookup.return_value = replace(self.profile, settings=json.dumps(settings, ensure_ascii=False))
        self.prepare()
        self.turn.assert_not_called()

    def test_revoked_owner_cannot_receive_prepared_result(self):
        ready = self.prepare_delivery()
        config.ALLOWED_USER_IDS.clear()
        self.assert_delivery_blocked(ready)

    def test_deleted_after_delivery_claim(self):
        ready = self.prepare_delivery()
        self.store.change(self.job["id"], self.job["revision"], "U1", "C1", "100.1", "delete", self.due)
        self.assert_delivery_blocked(ready)

    def defer_delivery(self, at):
        with mock.patch.object(scheduler.time, "time", return_value=at), self.assertLogs(scheduler.log, "WARNING"):
            self.deliver(self.store.take_ready(at))

    def saved(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute("SELECT status, result FROM runs WHERE job_id=?", (self.job["id"],)).fetchone()

    def test_preflight_outage_retries_only_delivery_across_restart(self):
        run = self.prepare()
        self.client.conversations_info.side_effect = TimeoutError()
        self.defer_delivery(self.due)
        self.assertIsNone(self.store.take_ready(self.due + 29))
        self.store = controls.store()
        self.store.recover()
        self.defer_delivery(self.due + 30)
        self.assertIsNone(self.store.take_ready(self.due + 149))
        self.assertEqual(json.loads(self.saved()[1])["text"], "集計結果")
        self.post.assert_not_called()
        self.upload.assert_not_called()
        self.client.conversations_info.side_effect = None
        self.deliver(self.store.take_ready(self.due + 150))
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:], ("C1", "100.1", "集計結果"))
        self.upload.assert_called_once()
        self.assertEqual(self.saved(), ("sent", None))
        self.assertFalse(self.store.current(run["run_id"]))

    def interrupt_delivery(self, operation):
        ready = self.prepare_delivery()
        operation.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.deliver(ready)
        self.store.recover()
        operation.side_effect = None

    def test_crash_before_post_then_revocation(self):
        self.interrupt_delivery(self.client.conversations_info)
        self.info["is_member"] = False
        self.assert_delivery_blocked(self.store.take_ready(self.due))
        self.assertEqual(self.saved(), ("access_changed", None))

    def test_rate_limit_only_retries_the_missing_part(self):
        head = "a" * config.SLACK_CHUNK
        self.turn.side_effect = None
        self.turn.return_value = (head + "続き", None, False)
        self.prepare()
        self.post.side_effect = ["200.1", SlackApiError("rate limit", {"error": "ratelimited"}), "200.2"]
        self.defer_delivery(self.due)
        self.assertEqual(json.loads(self.saved()[1])["text"], "続き")
        self.upload.assert_not_called()
        self.store.recover()
        self.deliver(self.store.take_ready(self.due + 30))
        self.assertEqual([c.args[3] for c in self.post.call_args_list], [head, "続き", "続き"])
        self.assertNotIn("footer", self.post.call_args_list[0].kwargs)
        self.client.conversations_replies.assert_not_called()
        self.upload.assert_called_once()
        self.turn.assert_called_once()

    def test_restart_after_post_only_confirms_own_receipt_then_uploads(self):
        self.interrupt_delivery(self.post)
        self.defer_delivery(self.due)
        message = {"metadata": self.post.call_args.kwargs["metadata"], "bot_id": "B1", "thread_ts": "100.1",
                   "ts": "201.1", "blocks": [{"type": "context_actions"}]}
        self.client.conversations_replies.return_value = {"messages": [message]}
        with mock.patch("src.ratings.register") as register:
            self.deliver(self.store.take_ready(self.due + 30))
        register.assert_called_once_with("C1", "100.1", "201.1", self.post.call_args.kwargs["reply_id"])
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.upload.assert_called_once()
        self.assertEqual(self.saved(), ("sent", None))

    def test_interrupted_attachment_never_replays_text_or_file(self):
        self.interrupt_delivery(self.upload)
        self.assertIsNone(self.store.take_ready(self.due + 900))
        self.assertEqual(self.saved(), ("interrupted", None))

    def delivery_loop(self, at):
        # 実際の配信ループを最初の待機まで同期的に動かす。
        with mock.patch.object(scheduler.threading, "Thread") as workers, mock.patch.object(scheduler, "time") as clock:
            clock.time.return_value = at
            clock.sleep.side_effect = StopIteration
            scheduler.start(self.client, self.turn, self.post, self.upload)
            delivery = next(c.kwargs for c in workers.call_args_list if c.kwargs["name"] == "schedule-delivery")
            with self.assertLogs(scheduler.log, level="ERROR"), self.assertRaises(StopIteration):
                delivery["target"](*delivery["args"])

    def test_experiment_poll_failure_does_not_block_scheduled_delivery(self):
        self.prepare()
        with mock.patch.object(scheduler.experiments, "poll", side_effect=OSError()):
            self.delivery_loop(self.due)
        self.post.assert_called_once()
        self.assertEqual(self.saved(), ("sent", None))

    def test_unconfirmed_delivery_checks_history_without_reposting(self):
        run = self.prepare()
        self.post.side_effect = TimeoutError("投稿の成否が不明")
        for offset in (0, 30, 150):
            self.defer_delivery(self.due + offset)
        self.assertEqual(self.client.conversations_replies.call_count, 3)
        self.delivery_loop(self.due + 630)
        self.post.assert_called_once()
        self.upload.assert_not_called()
        self.assertEqual(self.client.conversations_replies.call_count, 4)
        status, retained = self.saved()
        self.assertEqual(status, "unconfirmed")
        self.assertEqual(json.loads(retained)["text"], "集計結果")
        self.assertFalse(self.store.current(run["run_id"]))
        restarted = controls.store()
        restarted.recover()
        self.assertIsNone(restarted.take_ready(self.due + 3600))
        self.assertIsNone(restarted.claim(self.due))
