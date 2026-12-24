"""途中報告の予約を、実験監視と同じ経路で確かめる。"""

import json
import threading
import time
from unittest import mock

from support import AssistantTestCase, ModelResult, channels, experiments, notifications, profiles, replies, runner_module

from research_agent.infrastructure.entrypoints import progress


class ProgressTest(AssistantTestCase):
    key = "C1:100.1:200.1"

    def setUp(self):
        super().setUp()
        self.profile = profiles.load("research", {"work_dir": str(self.folder / "work")})
        self.report_channel()
        self.job = self.profile.work_dir.resolve() / "outbox/100.1/.experiments/C1/200.1"
        self.job.mkdir(parents=True)
        (self.job / "started.json").write_text(json.dumps({"started": int(time.time()) - 600}))
        self.log = self.job / "run.log"
        self.log.write_text("irrelevant" + " " * 5000 + "30/100")
        self.interpret = self.enterContext(mock.patch.object(runner_module, "interpret", return_value="<@U1> <!here> 30%です。"))
        self.finish = mock.Mock()
        self.watch(self.job)

    def watch(self, folder, user="U1"):
        experiments.watch(channel="C1", thread_ts="100.1", ts=folder.name, user=user, folder=folder)

    def ask(self, action, ts="300.1", model="opus"):
        event = {"channel": "C1", "user": "U1", "ts": ts, "user_message": True, "thread_ts": "100.1"}
        with mock.patch.object(runner_module, "run", return_value=ModelResult("[[tool]]progress " + action)):
            self.dispatch.run_turn(self.client, event, "途中報告", model, profile=self.profile)
        return self.posts()[-1]

    @property
    def record(self):
        return experiments.pending()[self.key]

    def poll(self, at):
        with mock.patch.object(time, "time", return_value=at):
            notifications.notify_ready(self.client, self.finish)
            for worker in threading.enumerate():
                if worker.name == "experiment-progress":
                    worker.join(3)
                    self.assertFalse(worker.is_alive())

    def test_only_when_requested_and_once(self):
        self.poll(time.time())
        self.assertNotIn("progress_check", self.record)
        self.assertIn("一度だけ", self.ask("30"))
        at = self.record["progress_check"]["at"]
        self.assertIn("JST", self.ask("status"))
        self.poll(at - 1)
        self.interpret.assert_not_called()
        with mock.patch.object(replies, "reply", wraps=replies.reply) as send:
            self.poll(at)
            self.poll(at + 10)
            send.assert_called_once_with(self.client, "C1", "100.1", "30%です。")
        self.interpret.assert_called_once()
        self.assertEqual(self.interpret.call_args.args[2]["ログ末尾"], "30/100")
        self.assertNotIn("progress_check", self.record)
        self.finish.assert_not_called()

    def test_at_launch_and_replace_cancel(self):
        experiments.STATE_FILE.unlink()
        self.ask("1", ts="200.1", model="sol")
        first = self.record
        self.ask("60")
        with mock.patch.object(time, "time", return_value=first["progress_check"]["at"]):
            progress.due(self.client, self.key, first)
        self.assertGreater(self.record["progress_check"]["at"], first["progress_check"]["at"])
        other = self.job.with_name("201.1")
        other.mkdir()
        (other / "started.json").write_bytes((self.job / "started.json").read_bytes())
        self.watch(other)
        self.assertIn("取り消しました", self.ask("cancel"))
        self.poll(first["progress_check"]["at"])
        self.interpret.assert_not_called()
        self.assertNotIn("progress_check", self.record)
        self.assertEqual(self.record["status"], "running")

    def test_invalid_time_wrong_owner_or_ambiguous(self):
        self.ask("1441")
        self.assertNotIn("progress_check", self.record)
        other = self.job.with_name("201.1")
        other.mkdir()
        (other / "started.json").write_bytes((self.job / "started.json").read_bytes())
        self.watch(other)
        self.ask("10")
        self.assertNotIn("progress_check", self.record)
        experiments.STATE_FILE.unlink()
        self.watch(self.job, user="U2")
        self.ask("15")
        self.assertNotIn("progress_check", self.record)

    def test_competing_claim_and_expiration(self):
        self.ask("1")
        record = self.record
        at = record["progress_check"]["at"]
        with mock.patch.object(progress.threading, "Thread") as worker:
            self.poll(at)
            self.poll(at)
            worker.assert_called_once()
        self.poll(at + progress.GRACE)
        self.assertNotIn("progress_check", self.record)
        self.interpret.assert_not_called()

    def test_completion_first_reports_normally(self):
        self.ask("1")
        (self.job / "result.json").write_text('{"exit_code":0}')
        self.poll(self.record["progress_check"]["at"])
        self.finish.assert_called_once()
        self.interpret.assert_not_called()

    def test_revoked_access_does_not_hold_final(self):
        self.ask("1")
        at = self.record["progress_check"]["at"]
        with mock.patch.object(channels, "ALLOWED_USER_IDS", set()):
            self.poll(at)
        self.interpret.assert_not_called()
        self.assertNotIn("delivery", self.record)
        (self.job / "result.json").write_text('{"exit_code":0}')
        self.poll(at + 10)
        self.finish.assert_called_once()

    def test_completion_during_estimate(self):
        def complete(*args, **kwargs):
            (self.job / "result.json").write_text('{"exit_code":0}')
            return "進捗"

        self.ask("10")
        self.interpret.side_effect = complete
        at = self.record["progress_check"]["at"]
        self.poll(at)
        self.poll(at + 10)
        self.interpret.assert_called_once()
        self.finish.assert_called_once()
        self.assertEqual(len(self.posts()), 1)

    def test_cancel_during_estimate(self):
        def cancel(*args, **kwargs):
            experiments.change_progress_check(self.key, self.record, None)
            return "進捗"

        self.ask("10")
        self.interpret.side_effect = cancel
        self.poll(self.record["progress_check"]["at"])
        self.interpret.assert_called_once()
        self.assertEqual(len(self.posts()), 1)

    def test_no_log_or_model_failure(self):
        self.log.unlink()
        self.log.symlink_to(self.job / "started.json")
        self.ask("10")
        self.poll(self.record["progress_check"]["at"])
        self.interpret.assert_not_called()
        self.assertIn("確認できません", self.posts()[-1])
        self.log.unlink()
        self.log.write_text("starting")
        self.ask("10")
        self.interpret.side_effect = TimeoutError
        self.poll(self.record["progress_check"]["at"])
        self.interpret.assert_called_once()
        self.assertIn("確認できません", self.posts()[-1])

    def test_work_dir_changed_while_estimating(self):
        def move(*args, **kwargs):
            self.profile = profiles.load("research", {"work_dir": str(self.folder / "new")})
            return "進捗"

        self.ask("10")
        self.interpret.side_effect = move
        self.poll(self.record["progress_check"]["at"])
        self.interpret.assert_called_once()
        self.assertNotIn("delivery", self.record)
        self.assertEqual(len(self.posts()), 1)

    def test_send_timeout_never_retries(self):
        self.ask("10")
        at = self.record["progress_check"]["at"]
        with mock.patch.object(replies, "reply", side_effect=TimeoutError) as send:
            self.poll(at)
            self.poll(at + 10)
            send.assert_called_once()
        self.interpret.assert_called_once()
        self.assertNotIn("progress_check", self.record)

    def test_stopped_or_expired_does_not_call_model(self):
        self.ask("10")
        self.poll(self.record["progress_check"]["at"] + progress.GRACE)
        self.assertNotIn("progress_check", self.record)
        self.ask("10")
        (self.job / "stopped.json").write_text("{}")
        self.poll(self.record["progress_check"]["at"])
        self.interpret.assert_not_called()
        self.assertEqual(len(self.posts()), 2)
