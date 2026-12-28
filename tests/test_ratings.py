"""Slack の評価は最終回答に一つ。本文も操作の権限も引き継がない。"""

import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest import mock

with (mock.patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      mock.patch("dotenv.load_dotenv"), mock.patch("dotenv.dotenv_values", return_value={})):
    from test_turns import BotTestCase


class RatingsTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.folder / "ratings.sqlite3"
        self.client = mock.Mock()
        self.client.chat_postMessage.side_effect = lambda **kw: {
            "ok": True, "channel": kw["channel"], "ts": f"200.{self.client.chat_postMessage.call_count}"}
        self.enterContext(mock.patch.object(self.bot, "ALLOWED_USER_IDS", {"U1", "U2"}))

    def rows(self, query="SELECT user_id, value FROM ratings ORDER BY user_id"):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(query).fetchall()

    def press(self, value, at, *, user="U1", channel="C1", ts="200.1", thread="100.1", bot="B1", action=None,
              container=None):
        ack = mock.Mock()
        payload = {"type": "block_actions", "user": {"id": user}, "channel": {"id": channel},
                   "container": container or {"type": "message", "channel_id": channel, "message_ts": ts},
                   "message": {"ts": ts, "thread_ts": thread, "bot_id": bot},
                   "actions": [{"action_id": action or self.bot.ratings.ACTION, "action_ts": at, "value": value}]}
        self.bot.on_rating(ack, payload, SimpleNamespace(bot_id="B1"))
        ack.assert_called_once_with()

    def test_only_the_last_chunk_has_buttons_and_starts_unrated(self):
        self.bot.post_reply(self.client, "C1", "100.1", "通知")
        ts = self.bot.post_reply(self.client, "C1", "100.1", "x" * (self.bot.SLACK_CHUNK + 1), footer="1s")
        notice, first, last = self.client.chat_postMessage.call_args_list
        for call in (notice, first):
            self.assertEqual([b["type"] for b in call.kwargs["blocks"]], ["markdown"])
        self.assertEqual(last.kwargs["text"], "x\n\n1s")
        block = last.kwargs["blocks"][-1]
        self.assertEqual(block["type"], "context_actions")
        buttons, = block["elements"]
        self.assertEqual(buttons["type"], "feedback_buttons")
        self.assertEqual(buttons["positive_button"]["value"], "up")
        self.assertEqual(buttons["negative_button"]["value"], "down")
        self.assertEqual(self.rows("SELECT * FROM replies"), [("C1", "100.1", ts)])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_latest_choice_per_person_survives_retries_and_late_delivery(self):
        self.bot.post_reply(self.client, "C1", "100.1", "本文は保存しない", footer=None)
        with (mock.patch.object(self.bot, "run_turn") as run,
              mock.patch.object(self.bot, "finish_approval") as approve,
              mock.patch.object(self.bot.feedback, "start") as start):
            self.press("up", "1730000000.000001")
            self.press("up", "1730000000.000001")
            self.press("down", "1730000000.000002")
            self.press("up", "1730000000.000001")
            self.press("up", "1730000000.000003", user="U2")
            run.assert_not_called()
            approve.assert_not_called()
            start.assert_not_called()
        self.assertEqual(self.rows(), [("U1", "down"), ("U2", "up")])
        self.assertNotIn("本文は保存しない".encode(), self.db.read_bytes())
        self.client.chat_postMessage.assert_called_once()

    def test_only_allowed_people_can_rate_that_bot_reply_in_its_original_thread(self):
        self.bot.post_reply(self.client, "C1", "100.1", "回答", footer="1s")
        for override in ({"user": "U3"}, {"channel": "C2"}, {"thread": "100.2"}, {"ts": "200.2"},
                         {"bot": "another"}, {"bot": None}, {"action": "approval_approve"},
                         {"container": {"channel_id": "C1", "message_ts": "200.2"}}):
            self.press("up", "300.1", **override)
        self.press("approve", "300.2")
        self.press("down", "NaN")
        self.assertEqual(self.rows(), [])

    def test_rejected_blocks_fall_back_to_plain_text_without_a_separate_button_message(self):
        self.client.chat_postMessage.side_effect = [
            self.bot.SlackApiError("Slack", {"error": "invalid_blocks"}), {"ts": "200.1"}]
        self.bot.post_reply(self.client, "C1", "100.1", "本文", footer="1s")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.client.chat_postMessage.assert_called_with(channel="C1", thread_ts="100.1", text="本文\n\n1s")
        self.assertFalse(self.db.exists())

    def test_storage_failure_does_not_repeat_a_delivered_reply(self):
        self.db.mkdir()
        ts = self.bot.post_reply(self.client, "C1", "100.1", "結果", footer="1s")
        self.assertEqual(ts, "200.1")
        self.client.chat_postMessage.assert_called_once()
