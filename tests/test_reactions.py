"""依頼の投稿に受け付けと完了のリアクションが付くことを確かめる。"""

import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest import mock

from slack_sdk.errors import SlackApiError
from support import AssistantTestCase, die

from research_agent.infrastructure.slack import conversation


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

    def test_reactions_move_from_eyes_to_green_check_on_the_request_message(self):
        self.mention()
        self.during_claude = lambda _: self.assertEqual(
            self._read("reactions.jsonl")[-1], ["add", {"channel": "C1", "timestamp": "200.1", "name": "eyes"}],
        )
        reply = {"channel": "C1", "ts": "200.1", "thread_ts": "100.1", "user": "U1", "text": "続きの依頼"}
        self.assistant.on_thread_message(reply, self.client, mock.Mock(bot_user_id="BOT"))
        self.assertEqual(self._read("reactions.jsonl"), [
            [action, {"channel": "C1", "timestamp": ts, "name": name}]
            for ts in ("100.1", "200.1")
            for action, name in (("add", "eyes"), ("remove", "eyes"), ("add", "white_check_mark"))
        ])

    def test_failed_request_clears_eyes_without_adding_a_check(self):
        def fail(on_event):
            raise subprocess.TimeoutExpired("claude", 1800)

        self.during_claude = fail
        self.mention()
        self.assertEqual([item[0] for item in self._read("reactions.jsonl")], ["add", "remove"])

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
        self.assertEqual([call.kwargs["status"] for call in calls], ["processing","active"])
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
        def crash(**kwargs):
            if kwargs["name"] == "eyes":
                die()

        with mock.patch.object(self.client, "reactions_add", side_effect=crash):
            self.killed_in(self.mention)
        self.assertEqual(self.runs(), [])
        self.start_assistant()
        self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.assertIn("元の依頼", self.runs()[0]["prompt"])

    def test_restart_finishes_reactions_on_the_original_message(self):
        self.during_claude = die
        self.killed_in(self.mention)
        self.during_claude = lambda _: None
        self.start_assistant()
        last = self._read("reactions.jsonl")[-2:]
        self.assertEqual(last, [
            ["remove", {"channel": "C1", "timestamp": "100.1", "name": "eyes"}],
            ["add", {"channel": "C1", "timestamp": "100.1", "name": "white_check_mark"}],
        ])

    def test_missing_reaction_scope_does_not_block_the_reply(self):
        self.client.reactions_add.side_effect = SlackApiError("scope missing", {"error": "missing_scope"})
        self.mention()
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.posts(), ["返答"])
