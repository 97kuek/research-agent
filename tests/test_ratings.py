"""Slack の評価は最終回答に一つ。本文も操作の権限も引き継がない。"""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest import mock

from bot_case import BotTestCase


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
        buttons, = last.kwargs["blocks"][-1]["elements"]
        self.assertEqual(buttons["positive_button"]["value"], "up")
        self.assertEqual(buttons["negative_button"]["value"], "down")
        self.assertEqual(self.rows("SELECT channel,thread_ts,message_ts FROM replies"), [("C1", "100.1", ts)])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_latest_choice_per_person_survives_retries_and_late_delivery(self):
        self.bot.post_reply(self.client, "C1", "100.1", "本文は保存しない", footer=None)
        with (mock.patch.object(self.bot, "run_turn") as run,
              mock.patch.object(self.bot, "finish_approval") as approve,
              mock.patch.object(self.bot.feedback, "start") as start):
            self.press("up", "300.1")
            self.press("down", "300.2")
            self.press("down", "300.2")
            self.press("up", "300.1")
            self.press("up", "300.3", user="U2")
            self.assertEqual(self.rows(), [("U1", "down"), ("U2", "up")])
            self.press("up", "300.4", user="U2")
            self.press("up", "300.3", user="U2")
            self.assertEqual(self.rows(), [("U1", "down"), ("U2", None)])
            run.assert_not_called()
            approve.assert_not_called()
            start.assert_not_called()
        self.assertNotIn("本文は保存しない".encode(), self.db.read_bytes())
        self.client.chat_postMessage.assert_called_once()

    def test_only_allowed_people_can_rate_that_bot_reply_in_its_original_thread(self):
        self.bot.post_reply(self.client, "C1", "100.1", "回答", footer="1s")
        for override in ({"user": "U3"}, {"channel": "C2"}, {"thread": "100.2"}, {"ts": "200.2"},
                         {"bot": "another"}, {"bot": None}, {"action": "approval_approve"},
                         {"container": {"channel_id": "C1", "message_ts": "200.2"}}):
            self.press("up", "300.1", **override)
        self.assertEqual(self.rows(), [])

    def test_rejected_markdown_keeps_rating_and_links_it_to_usage_without_text(self):
        self.client.chat_postMessage.side_effect = [
            self.bot.SlackApiError("Slack", {"error": "invalid_blocks"}), {"ts": "200.1"}]
        usage = self.bot.Usage("C1:100.1", "opus", "high", None, False)
        text = "本文" * 1700
        footer = usage.finish(False)
        self.bot.post_reply(self.client, "C1", "100.1", text, footer=footer, reply_id=usage.reply_id)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        last = self.client.chat_postMessage.call_args.kwargs
        self.assertNotIn(usage.reply_id, str(last))
        self.assertEqual(last["text"], text + "\n\n" + footer)
        up, down = last["blocks"][-1]["elements"]
        self.press(down["value"], "300.1", action=up["action_id"])
        self.assertFalse(self.rows())
        self.press(down["value"], "300.3", action=down["action_id"])
        record = json.loads((self.folder / "usage.jsonl").read_text())
        self.assertEqual(self.rows("SELECT reply_id,value FROM replies JOIN ratings USING(channel,message_ts)"),
                         [(record["reply_id"], "down")])
        self.assertNotIn("本文", str(record))
        self.assertNotIn("本文".encode(), self.db.read_bytes())

    def test_receipt_recovers_lost_slack_response_without_sdk_or_bot_reposting(self):
        from slack_sdk import WebClient
        from src import experiments, threadstate

        client = WebClient(token="test")
        messages = []

        def api(web, method, **options):
            self.assertIsNot(web, client)
            self.assertEqual(web.retry_handlers, [])
            if method == "chat.postMessage":
                messages.append({**options["json"], "bot_id": "B1", "ts": "200.1"})
                raise TimeoutError()
            if method == "auth.test":
                return {"bot_id": "B1"}
            self.assertEqual(method, "conversations.replies")
            self.assertTrue(options["params"]["include_all_metadata"])
            return {"messages": messages}

        run = dict(channel="C1", phase="sending", report=dict(text="結果", footer="1s", reply_id="internal"))
        with mock.patch.object(WebClient, "api_call", api), mock.patch.object(experiments, "_profile"):
            experiments._deliver(client, self.KEY, run, self.bot.post_reply)
        self.assertEqual(len(messages), 1)
        self.assertNotIn("internal", str(messages))
        self.assertEqual(threadstate.get(self.KEY)["experiment"]["phase"], "sent")
        self.assertEqual(self.rows("SELECT message_ts,reply_id FROM replies"), [("200.1", "internal")])

    def test_split_channel_post_resumes_only_in_its_first_thread(self):
        from src import slack_delivery

        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.chat_postMessage.side_effect = [{"ts": "200.1"}, TimeoutError()]
        self.client.conversations_replies.return_value = {"messages": []}
        report = dict(text="x" * self.bot.SLACK_CHUNK + "続き", footer="1s", reply_id="weekly")
        saved = []

        def send():
            return slack_delivery.send_chunk(self.client, "C1", None, report, self.bot.post_reply,
                                             lambda: saved.append(json.dumps(report)))

        self.assertFalse(send())
        report = json.loads(saved[-1])
        with self.assertRaises(slack_delivery.ReceiptPending):
            send()
        first, last = self.client.chat_postMessage.call_args_list
        self.assertIsNone(first.kwargs["thread_ts"])
        self.assertEqual(last.kwargs["thread_ts"], "200.1")
        self.client.conversations_replies.return_value = {"messages": [
            {**last.kwargs, "bot_id": "B1", "ts": "201.1"}]}
        report = json.loads(saved[-1])
        self.assertTrue(send())
        self.assertEqual(report["first_ts"], "200.1")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.client.conversations_history.assert_not_called()
        self.assertEqual(self.rows("SELECT thread_ts,message_ts,reply_id FROM replies"), [("200.1", "201.1", "weekly")])

    def test_storage_failure_does_not_repeat_a_delivered_reply(self):
        self.db.mkdir()
        ts = self.bot.post_reply(self.client, "C1", "100.1", "結果", footer="1s")
        self.assertEqual(ts, "200.1")
        self.client.chat_postMessage.assert_called_once()
