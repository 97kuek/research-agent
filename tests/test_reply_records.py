"""返信の記録と旧評価ボタンの受付終了を確かめる。"""

import json
import sqlite3
from contextlib import closing
from unittest import mock

from bot_case import BotTestCase
from src import slack_delivery


class ReplyRecordsTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.folder / "ratings.sqlite3"
        self.saved = []
        self.client = mock.Mock()
        self.client.chat_postMessage.side_effect = lambda **kw: {
            "ok": True, "channel": kw["channel"], "ts": f"200.{self.client.chat_postMessage.call_count}"}

    def rows(self, query):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(query).fetchall()

    def test_only_the_last_chunk_shows_usage_and_links_to_the_record(self):
        slack_delivery.post_reply(self.client, "C1", "100.1", "通知")
        self.assertFalse(self.db.exists())
        footer = "2m 21s / Sol 6.2 (medium) / 1.47M tokens"
        ts = slack_delivery.post_reply(self.client, "C1", "100.1", "x" * (self.bot.config.SLACK_CHUNK + 1),
                                       reply_id="example", footer=footer)
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        for call in self.client.chat_postMessage.call_args_list[:-1]:
            self.assertEqual([b["type"] for b in call.kwargs["blocks"]], ["markdown"])
        last = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual([b["type"] for b in last["blocks"]], ["markdown", "context"])
        self.assertEqual(last["blocks"][-1]["elements"][0]["text"], footer)
        self.assertNotIn(footer, last["text"])
        self.assertEqual(self.rows("SELECT channel,thread_ts,message_ts,reply_id FROM replies"),
                         [("C1", "100.1", ts, "example")])
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name='ratings'"), [])
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_legacy_rating_only_acknowledges_slack_without_opening_storage(self):
        ack = mock.Mock()
        with mock.patch.object(self.bot.reply_records, "_db") as database:
            self.bot.acknowledge_only(ack)
        ack.assert_called_once_with()
        database.assert_not_called()

    def test_only_rejected_blocks_are_resent_as_plain_text_and_linked_to_usage(self):
        for failure in (TimeoutError(), self.bot.SlackApiError("Slack", {"error": "ratelimited"})):
            with self.subTest(failure=type(failure).__name__):
                self.client.chat_postMessage.side_effect = failure
                with self.assertRaises(type(failure)):
                    slack_delivery.post_reply(self.client, "C1", "100.1", "本文")
                self.client.chat_postMessage.assert_called_once()
                self.client.reset_mock()
        self.assertFalse(self.db.exists())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE replies(channel,thread_ts,message_ts,PRIMARY KEY(channel,message_ts))")
            db.execute("INSERT INTO replies VALUES ('C1','100.1','100.2')")
        self.client.chat_postMessage.side_effect = [
            self.bot.SlackApiError("Slack", {"error": "invalid_blocks"}), {"ts": "200.1"}]
        usage = self.bot.Usage("C1:100.1", "opus", "high")
        text = "本文" * 1700
        usage.finish(False)
        slack_delivery.post_reply(self.client, "C1", "100.1", text, **usage.reply_fields())
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        last = self.client.chat_postMessage.call_args.kwargs
        self.assertNotIn(usage.reply_id, str(last))
        self.assertEqual(last, dict(channel="C1", thread_ts="100.1", text=f"{text}\n\n{usage.footer}"))
        record = json.loads((self.folder / "usage.jsonl").read_text())
        self.assertEqual(self.rows("SELECT reply_id FROM replies ORDER BY message_ts"), [(None,), (record["reply_id"],)])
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

        run = dict(channel="C1", phase="sending", report=dict(text="結果", reply_id="internal"))
        with mock.patch.object(WebClient, "api_call", api), mock.patch.object(experiments, "_profile"):
            experiments._deliver(client, self.KEY, run)
        self.assertEqual(len(messages), 1)
        self.assertNotIn("internal", str(messages))
        self.assertEqual(threadstate.get(self.KEY)["experiment"]["phase"], "sent")
        self.assertEqual(self.rows("SELECT message_ts,reply_id FROM replies"), [("200.1", "internal")])

    def test_sdk_never_reposts_a_card_or_answer_after_connection_reset(self):
        from slack_sdk import WebClient
        from src.slack_blocks import publish_card

        client = WebClient(token="test")
        handlers = client.retry_handlers.copy()
        with mock.patch.object(WebClient, "_perform_urllib_http_request_internal",
                               side_effect=ConnectionResetError) as http:
            with self.assertRaises(ConnectionResetError):
                slack_delivery.post_reply(client, "C1", "100.1", "本文")
            with self.assertRaises(ConnectionResetError):
                publish_card(client, "C1", "100.1", None, text="予定", blocks=[])
        self.assertEqual([json.loads(call.args[1].data)["text"] for call in http.call_args_list], ["本文", "予定"])
        self.assertEqual(client.retry_handlers, handlers)

    def send_chunk(self, report, thread=None):
        self.client.auth_test.return_value = {"bot_id": "B1"}
        return slack_delivery.send_chunk(self.client, "C1", thread, report,
                                         lambda: self.saved.append(json.dumps(report)))

    def test_split_channel_post_resumes_only_in_its_first_thread(self):
        self.client.chat_postMessage.side_effect = [{"ts": "200.1"}, TimeoutError()]
        self.client.conversations_replies.return_value = {"messages": []}
        report = dict(text="x" * self.bot.config.SLACK_CHUNK + "続き", reply_id="weekly")
        self.assertFalse(self.send_chunk(report))
        report = json.loads(self.saved[-1])
        with self.assertRaises(slack_delivery.ReceiptPending):
            self.send_chunk(report)
        first, last = self.client.chat_postMessage.call_args_list
        self.assertIsNone(first.kwargs["thread_ts"])
        self.assertEqual(last.kwargs["thread_ts"], "200.1")
        self.client.conversations_replies.return_value = {"messages": [
            {**last.kwargs, "bot_id": "B1", "ts": "201.1"}]}
        report = json.loads(self.saved[-1])
        self.assertTrue(self.send_chunk(report))
        self.assertEqual(report["first_ts"], "200.1")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.client.conversations_history.assert_not_called()
        self.assertEqual(self.rows("SELECT thread_ts,message_ts,reply_id FROM replies"), [("200.1", "201.1", "weekly")])

    def test_report_recovery_consumes_the_confirmed_length_across_splitter_changes(self):
        prefix = "文" * (self.bot.config.SLACK_CHUNK - len(" 10.1234/abc")) + " "
        text = prefix + "10.1234/abc.test-123"
        report = dict(text=text)
        self.client.chat_postMessage.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.send_chunk(report, "100.1")
        first = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(first["text"], prefix)
        for sent in (prefix, text[:self.bot.config.SLACK_CHUNK]):
            report = json.loads(self.saved[0])
            if sent != prefix:
                # 旧版は文献 ID の途中まで送信済み。保存済みの文字数を優先する。
                report["chunk_size"] = len(sent)
            self.client.conversations_replies.return_value = {"messages": [
                {**first, "text": sent, "bot_id": "B1", "ts": "200.1"}]}
            self.assertFalse(self.send_chunk(report, "100.1"))
            self.assertEqual(sent + report["text"], text)
        self.client.chat_postMessage.assert_called_once()

    def test_storage_failure_does_not_repeat_a_delivered_reply(self):
        self.db.mkdir()
        ts = slack_delivery.post_reply(self.client, "C1", "100.1", "結果", reply_id="example")
        self.assertEqual(ts, "200.1")
        self.client.chat_postMessage.assert_called_once()
