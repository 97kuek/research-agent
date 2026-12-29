"""Slack の評価は最終回答に一つ。本文も操作の権限も引き継がない。"""

import json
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
        self.assertEqual(self.rows("SELECT channel,thread_ts,message_ts FROM replies"), [("C1", "100.1", ts)])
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

    def test_second_press_withdraws_just_my_vote_and_does_not_replay(self):
        ratings = self.bot.ratings
        ratings.register("C1", "100.1", "200.1")
        for i, value in enumerate(("up", "down"), start=1):
            user = f"U{i}"
            self.press(value, "300.1", user=user)
            self.press(value, "300.1", user=user)
            self.assertEqual([v.user_id for v in ratings.pending()], [user])
            self.press(value, "300.2", user=user, action=f"rate_reply_{value}")
            self.press(value, "300.2", user=user)
            self.press(value, "300.1", user=user)
            self.assertFalse(ratings.pending())
        self.press("up", "300.3")
        self.assertEqual(self.rows(), [("U1", "up"), ("U2", None)])
        self.assertEqual(ratings.pending(), [ratings.Rating("C1", "100.1", "200.1", "U1", "up", 300300000)])

    def test_review_never_consumes_a_later_vote_even_when_the_value_matches_again(self):
        ratings = self.bot.ratings
        ratings.register("C1", "100.1", "200.1")
        self.press("down", "300.2")
        self.press("up", "300.1", user="U2")
        votes = ratings.pending()
        self.assertEqual([v.user_id for v in votes], ["U2", "U1"])
        self.press("down", "300.3")
        self.press("down", "300.4")
        self.assertEqual(ratings.mark_reviewed(votes), 1)
        self.assertEqual(ratings.mark_reviewed(votes), 0)
        self.assertEqual(ratings.pending(), [ratings.Rating("C1", "100.1", "200.1", "U1", "down", 300400000)])
        self.assertEqual(ratings.mark_reviewed(ratings.pending()), 1)
        self.press("down", "300.4")
        self.assertFalse(ratings.pending())
        self.press("up", "300.5")
        self.assertEqual([v.value for v in ratings.pending()], ["up"])

    def test_only_allowed_people_can_rate_that_bot_reply_in_its_original_thread(self):
        self.bot.post_reply(self.client, "C1", "100.1", "回答", footer="1s")
        for override in ({"user": "U3"}, {"channel": "C2"}, {"thread": "100.2"}, {"ts": "200.2"},
                         {"bot": "another"}, {"bot": None}, {"action": "approval_approve"},
                         {"container": {"channel_id": "C1", "message_ts": "200.2"}}):
            self.press("up", "300.1", **override)
        self.press("approve", "300.2")
        self.press("down", "NaN")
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
        *sections, actions = last["blocks"]
        self.assertEqual("".join(s["text"]["text"] for s in sections), last["text"])
        self.assertTrue(all(s["text"]["type"] == "plain_text" and len(s["text"]["text"]) <= 3000 for s in sections))
        up, down = actions["elements"]
        self.assertNotEqual(up["action_id"], down["action_id"])
        self.press(down["value"], "300.1", action=up["action_id"])
        self.assertFalse(self.rows())
        self.press(up["value"], "300.2", action=up["action_id"])
        self.press(down["value"], "300.3", action=down["action_id"])
        record = json.loads((self.folder / "usage.jsonl").read_text())
        self.assertEqual(self.rows("SELECT reply_id,value FROM replies JOIN ratings USING(channel,message_ts)"),
                         [(record["reply_id"], "down")])
        self.assertNotIn("本文", str(record))
        self.assertNotIn("本文".encode(), self.db.read_bytes())

    def test_upgrade_preserves_previous_ratings_without_guessing_ids(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE replies (channel TEXT, thread_ts TEXT, message_ts TEXT, PRIMARY KEY (channel, message_ts));
                CREATE TABLE ratings (channel TEXT, message_ts TEXT, user_id TEXT, value TEXT, action_ts INTEGER,
                                      PRIMARY KEY (channel, message_ts, user_id));
                INSERT INTO replies VALUES ('C1','100.1','150.1');
                INSERT INTO ratings VALUES ('C1','150.1','U1','up',1);
            """)
        ratings = self.bot.ratings
        self.assertEqual(ratings.pending(), [ratings.Rating("C1", "100.1", "150.1", "U1", "up", 1)])
        self.assertEqual(ratings.mark_reviewed(ratings.pending()), 1)
        self.bot.post_reply(self.client, "C1", "100.1", "新規", footer="1s", reply_id="new")
        self.assertFalse(ratings.pending())
        self.assertEqual(self.rows("SELECT reply_id FROM replies ORDER BY message_ts"), [(None,), ("new",)])
        self.assertEqual(self.rows(), [("U1", "up")])

    def test_ambiguous_delivery_of_the_fallback_does_not_retry_or_register_a_reply(self):
        self.client.chat_postMessage.side_effect = [
            self.bot.SlackApiError("Slack", {"error": "invalid_blocks_format"}), TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.bot.post_reply(self.client, "C1", "100.1", "本文", footer="1s")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertFalse(self.db.exists())

    def test_experiment_receipt_survives_block_fallbacks_without_appearing_in_text(self):
        rejected = self.bot.SlackApiError("Slack", {"error": "invalid_blocks"})
        self.client.chat_postMessage.side_effect = [rejected, rejected, {"ts": "200.1"}]
        metadata = {"event_type": "research_agent_report", "event_payload": {"receipt": "marker"}}
        self.bot.post_reply(self.client, "C1", "100.1", "結果", footer="1s", metadata=metadata)
        for call in self.client.chat_postMessage.call_args_list:
            self.assertEqual(call.kwargs["metadata"], metadata)
            self.assertEqual(call.kwargs["text"], "結果\n\n1s")
            self.assertNotIn("marker", str(call.kwargs.get("blocks")))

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

    def test_delivery_log_distinguishes_plain_and_unconfirmed_without_recording_content(self):
        rejected = self.bot.SlackApiError("Slack", {"error": "invalid_blocks"})
        self.client.chat_postMessage.side_effect = [
            rejected, rejected, {"ts": "200.1"}, {"ts": "200.2", "channel": "C2"},
        ]
        with mock.patch.object(self.bot.log, "info") as info, mock.patch.object(self.bot.log, "warning") as warning:
            self.bot.post_reply(self.client, "C1", "100.1", "本文", footer="1s", reply_id="first")
            info.assert_called_once_with("reply sent reply_id=%s ratings=%s", "first", "no_buttons")
            with self.assertRaises(ValueError):
                self.bot.post_reply(self.client, "C1", "100.1", "本文", footer="1s", reply_id="second")
            warning.assert_called_once_with("reply unconfirmed reply_id=%s", "second")
        self.assertFalse(self.db.exists())

    def test_storage_failure_does_not_repeat_a_delivered_reply(self):
        self.db.mkdir()
        ts = self.bot.post_reply(self.client, "C1", "100.1", "結果", footer="1s")
        self.assertEqual(ts, "200.1")
        self.client.chat_postMessage.assert_called_once()
