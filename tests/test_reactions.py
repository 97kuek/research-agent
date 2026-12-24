"""状態を示すリアクションは実験スレッドの親だけに付ける。"""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest import mock

from slack_sdk.errors import SlackApiError
from support import AssistantTestCase, die

from research_agent.infrastructure.entrypoints import notifications
from research_agent.infrastructure.slack import conversation
from research_agent.infrastructure.storage import experiments


class RequestReactionTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        for attr, value in (("ALLOWED_USER_IDS", {"U1"}), ("seen_events", self.assistant.RecentEvents(ttl=86400))):
            patch = mock.patch.object(self.assistant, attr, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.client.reactions_add.side_effect = lambda **kwargs: self._append("reactions.jsonl", ["add", kwargs])
        self.client.reactions_remove.side_effect = lambda **kwargs: self._append("reactions.jsonl", ["remove", kwargs])

    def mention(self):
        self.assistant.on_mention({"channel": "C1", "ts": "100.1", "user": "U1", "text": "<@BOT> 元の依頼"}, self.client)

    def test_normal_conversation_uses_status_only(self):
        self.mention()
        reply = {"channel": "C1", "ts": "200.1", "thread_ts": "100.1", "user": "U1", "text": "続きの依頼"}
        self.assistant.on_thread_message(reply, self.client, mock.Mock(bot_user_id="BOT"))
        self.assertEqual(self._read("reactions.jsonl"), [])
        self.assertTrue(self.client.agents_sessions_setStatus.called)
        self.assertEqual([r["interaction"] for r in self._read("traces.jsonl")], ["initial", "followup"])

    def experiment(self):
        self.report_channel()
        folder = self.profile.work_dir / "outbox/100.1/.experiments/C1/200.1"
        folder.mkdir(parents=True)
        (folder / "started.json").write_text('{"started":1234}')
        experiments.watch(channel="C1", thread_ts="100.1", ts="200.1", user="U1", folder=folder)
        return folder

    def test_reactions_follow_only_experiment_transitions(self):
        folder = self.experiment()
        notifications.notify_ready(self.client, lambda *_: None)
        running = self._read("reactions.jsonl")
        self.assertEqual([r["name"] for action, r in running if action == "add"], ["eyes"])
        notifications.notify_ready(self.client, lambda *_: None)
        self.assertEqual(self._read("reactions.jsonl"), running)
        (folder / "result.json").write_text('{"exit_code":0}')
        notifications.notify_ready(self.client, lambda *_: None)
        changes = self._read("reactions.jsonl")[len(running):]
        self.assertIn(("remove", "eyes"), [(a, r["name"]) for a, r in changes])
        self.assertEqual([r["name"] for a, r in changes if a == "add"], ["white_check_mark"])
        self.assertTrue(all(r["timestamp"] == "100.1" for _, r in running + changes))

    def test_failure_warns_even_if_the_run_was_short(self):
        folder = self.experiment()
        (folder / "result.json").write_text('{"exit_code":1}')
        notifications.notify_ready(self.client, lambda *_: None)
        self.client.reactions_add.assert_called_once_with(channel="C1", timestamp="100.1", name="warning")

    def test_interruption_after_restart_warns_and_does_not_relaunch(self):
        folder = self.experiment()
        notifications.notify_ready(self.client, lambda *_: None)
        (folder / "started.json").write_text('{"started":1234,"locked":true}')
        report = mock.Mock(return_value=None)
        with mock.patch.object(notifications, "notifications", notifications.Notifications()):
            for _ in range(2):
                notifications.notify_ready(self.client, report)
        report.assert_called_once()
        self.assertIn("実験の中断", report.call_args.args[2])
        self.client.reactions_add.assert_called_with(channel="C1", timestamp="100.1", name="warning")
        self.assertFalse(self.runs())

    def test_manual_stop_only_removes_reactions(self):
        folder = self.experiment()
        (folder / "stopped.json").write_text('{"stopped":1}')
        (folder / "result.json").write_text('{"exit_code":143}')
        notifications.notify_ready(self.client, lambda *_: None)
        self.client.reactions_add.assert_not_called()
        self.client.reactions_remove.assert_any_call(channel="C1", timestamp="100.1", name="eyes")

    def test_queued_request_waits_to_show_status_but_is_recorded_for_restart(self):
        recorded = threading.Event()
        turn = self.assistant.threadstate.record_turn

        @contextmanager
        def record(*args, **kwargs):
            with turn(*args, **kwargs):
                recorded.set()
                yield

        with mock.patch.object(self.assistant.threadstate, "record_turn", record), ThreadPoolExecutor(max_workers=1) as pool:
            with self.dispatch.turn.thread_lock("C1:100.1"):
                request = pool.submit(self.mention)
                self.assertTrue(recorded.wait(3))
                self.client.agents_sessions_setStatus.assert_not_called()
                self.assertEqual(self.runs(), [])
            request.result(timeout=3)
        calls = self.client.agents_sessions_setStatus.call_args_list
        self.assertEqual([call.kwargs["status"] for call in calls], ["processing", "active"])
        self.assertEqual(self.posts(), ["返答"])

    def test_attachment_preparation_error_never_acknowledges_the_request(self):
        with (
            mock.patch.object(conversation, "StatusReporter") as status,
            mock.patch.object(conversation.attachments, "download", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.mention()
        status.return_value.stop.assert_called_once()
        self.assertFalse(self.dispatch.turn.thread_lock("C1:100.1").locked())
        self.assertNotIn("add", [item[0] for item in self._read("reactions.jsonl")])

    def test_crash_on_acknowledgement_recovers_the_request_once(self):
        with mock.patch.object(conversation.SlackConversation, "acknowledge", side_effect=die):
            self.killed_in(self.mention)
        self.assertEqual(self.runs(), [])
        self.start_assistant()
        self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.assertIn("元の依頼", self.runs()[0]["prompt"])

    def test_restart_resumes_the_recorded_request_without_a_reaction(self):
        self.during_claude = die
        self.killed_in(self.mention)
        self.during_claude = lambda _: None
        self.start_assistant()
        self.assertIn("元の依頼", self.runs()[-1]["prompt"])
        self.assertEqual(self._read("reactions.jsonl"), [])

    def test_missing_reaction_scope_does_not_block_the_report(self):
        folder = self.experiment()
        (folder / "result.json").write_text('{"exit_code":0}')
        self.client.reactions_add.side_effect = SlackApiError("scope missing", {"error": "missing_scope"})
        report = mock.Mock(return_value=None)
        notifications.notify_ready(self.client, report)
        report.assert_called_once()
