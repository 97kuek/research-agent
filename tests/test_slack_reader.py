"""研究チャンネルの検索とスレッド取得を架空の Slack 応答で確かめる。"""

import json
import unittest
from unittest import mock

from slack_sdk.errors import SlackApiError

from src import slack_reader


PARENT = "1700000000.000001"


def message(ts, text, **fields):
    return {"ts": ts, "text": text, "user": "U1", **fields}


def content(result):
    """JSON のキーやエスケープ方法に依存せず、モデルに届く内容を調べる。"""
    return json.dumps(json.loads(result), ensure_ascii=False)


class SlackReaderTest(unittest.TestCase):
    def setUp(self):
        self.client = mock.MagicMock()
        self.client.auth_test.return_value = {"user_id": "UBOT", "bot_id": "BBOT"}
        self.client.conversations_info.return_value = {
            "channel": {"id": "C1", "is_member": True, "is_archived": False},
        }
        self.allowed = {"U1", "U2"}

    def context(self, ts="1700000005.000001", user="U1"):
        return slack_reader.rating_context(self.client, "C1", self.allowed, PARENT, ts, user)

    def test_rating_context_follows_pages_around_own_reply_and_hides_identifiers(self):
        def reply(i, text, **fields):
            return message(f"170000000{i}.000001", text, thread_ts=PARENT, **fields)

        parent = message(PARENT, "親投稿")
        replies = self.client.conversations_replies
        replies.side_effect = [
            {"messages": [parent, reply(1, "精度を比較 <@U99>"), reply(2, "別のアプリ", bot_id="B9"),
                          reply(3, "許可外", user="U9"), reply(4, "長さ", user="U2")],
             "response_metadata": {"next_cursor": "a"}},
            {"messages": [parent, reply(5, "精度\n<https://example.test|リンク> API_KEY=hidden", bot_id="BBOT"),
                          reply(6, "別チャンネル", channel="C2"), reply(7, "別スレッド") | {"thread_ts": "123.1"},
                          reply(8, "内容は良いが長すぎる xapp-test-token")],
             "response_metadata": {"next_cursor": "b"}},
            {"messages": [reply(9, "短くまとめます", user="UBOT")]},
        ]
        result = self.context()
        self.assertEqual([p["発言者"] for p in result["直前"]], ["評価者", "評価者", "他の参加者"])
        self.assertEqual([p["発言者"] for p in result["直後"]], ["評価者", "Research Agent"])
        self.assertIn("精度", result["評価対象"])
        self.assertIn("長すぎる", result["直後"][0]["本文"])
        for hidden in ("別のアプリ", "許可外", "別チャンネル", "別スレッド", "U99", "リンク", "hidden",
                       PARENT, "BBOT", "UBOT", "U1", "U2", "example.test", "xapp-test-token"):
            self.assertNotIn(hidden, str(result))
        self.assertEqual([call.kwargs.get("cursor") for call in replies.call_args_list], [None, "a", "b"])

    def test_rating_context_bounds_text_and_includes_only_nearest_posts(self):
        replies = self.client.conversations_replies
        posts = [message(f"170000000{i}.000001", str(i) + "あ" * 5000, thread_ts=PARENT,
                         user="UBOT" if i == 5 else "U1") for i in range(10)]
        replies.return_value = {"messages": posts, "response_metadata": {"next_cursor": "unused"}}
        result = self.context()
        self.assertEqual([p["本文"][0] for p in result["直前"]], ["2", "3", "4"])
        self.assertEqual([p["本文"][0] for p in result["直後"]], ["6", "7", "8"])
        self.assertLess(len(str(result)), 9500)
        replies.assert_called_once()

    def test_rating_context_skips_deleted_and_foreign_targets_but_propagates_transient_errors(self):
        replies = self.client.conversations_replies
        with self.assertRaises(ValueError):
            self.context(user="U9")
        replies.assert_not_called()
        replies.side_effect = [
            {"messages": []}, {"messages": [message(PARENT, "他の返信", bot_id="B9")]},
            SlackApiError("deleted", {"error": "thread_not_found"}),
            SlackApiError("later", {"error": "ratelimited"}),
            {"messages": [message(PARENT, "未完", user="UBOT")], "has_more": True},
        ]
        for _ in range(3):
            self.assertIsNone(self.context(PARENT))
        with self.assertRaises(SlackApiError):
            self.context(PARENT)
        with self.assertRaises(RuntimeError):
            self.context(PARENT)

    def test_search_finds_parent_on_later_page_in_the_same_channel(self):
        history = self.client.conversations_history
        history.side_effect = [
            {"messages": [message("1700000001.000001", "別の実験")], "response_metadata": {"next_cursor": "more"}},
            {"messages": [message(PARENT, "▶︎mAP@10 の比較", user="UBOT", bot_id="BBOT")]},
        ]
        result = content(slack_reader.search_slack(self.client, "C1", self.allowed, "MAP"))
        self.assertIn("mAP@10 の比較", result)
        self.assertIn(PARENT, result)
        self.assertIn("2023-11-14T22:13:20+00:00", result)
        self.assertIn("as_of", result)
        self.assertNotIn("別の実験", result)
        self.assertEqual([call.kwargs["channel"] for call in history.call_args_list], ["C1", "C1"])
        self.assertEqual(history.call_args.kwargs["cursor"], "more")
        self.client.conversations_replies.assert_not_called()

    def test_search_can_find_a_reply_and_identify_its_parent(self):
        parent = message(PARENT, "▶︎設定の比較", reply_count=2)
        self.client.conversations_history.return_value = {"messages": [parent]}
        replies = self.client.conversations_replies
        replies.return_value = {"messages": [
            parent,
            message("1700000001.000001", "正解率を優先する", thread_ts=PARENT, user="U9"),
            message("1700000002.000001", "正解率の下限は92%", thread_ts=PARENT, user="U2"),
        ]}
        result = content(slack_reader.search_slack(self.client, "C1", self.allowed, "正解率"))
        self.assertIn("正解率の下限は92%", result)
        self.assertIn(PARENT, result)
        self.assertNotIn("正解率を優先する", result)
        self.assertEqual(replies.call_args.kwargs["channel"], "C1")
        self.assertEqual(replies.call_args.kwargs["ts"], PARENT)

    def test_search_resumes_before_the_fifth_thread(self):
        posts = [message(f"170000000{i}.000001", f"実験{i}", reply_count=1) for i in range(6, 0, -1)]
        history = self.client.conversations_history
        history.side_effect = [{"messages": posts}, {"messages": posts[5:]}]
        replies = self.client.conversations_replies
        replies.return_value = {"messages": []}

        first = json.loads(slack_reader.search_slack(self.client, "C1", self.allowed, "実験"))
        self.assertEqual([c.kwargs["ts"] for c in replies.call_args_list], [p["ts"] for p in posts[:5]])
        self.assertEqual(first["next_before"], posts[4]["ts"])
        second = json.loads(slack_reader.search_slack(self.client, "C1", self.allowed, "実験", before=first["next_before"]))
        self.assertEqual(history.call_args.kwargs["latest"], posts[4]["ts"])
        self.assertEqual([m["text"] for m in first["matches"] + second["matches"]], [p["text"] for p in posts])
        self.assertNotIn("next_before", second)

    def test_reply_failure_keeps_parent_and_recorded_question_without_retrying(self):
        self.client.conversations_history.return_value = {"messages": [
            message(PARENT, "精度の比較", reply_count=1), message("1600000000.000001", "他の実験", reply_count=1),
        ]}
        self.client.conversations_replies.side_effect = RuntimeError("secret")
        result = json.loads(slack_reader.search_slack(self.client, "C1", self.allowed, "精度"))
        self.assertIn("精度の比較", str(result["matches"]))
        self.assertEqual(result["partial_threads"], ["C1:" + PARENT])
        self.client.conversations_replies.assert_called_once()
        result = json.loads(slack_reader.read_thread(
            self.client, "C1", self.allowed, PARENT, experiment=lambda key: {"question": "最速の条件"},
        ))
        self.assertEqual(result["experiment"]["question"], "最速の条件")
        self.assertIn("incomplete", result)
        self.assertNotIn("secret", str(result))

    def test_thread_accepts_parent_timestamp_notebook_key_and_slack_link(self):
        replies = self.client.conversations_replies
        replies.return_value = {"messages": [
            message(PARENT, "▶︎精度と速度の比較", user="UBOT", bot_id="BBOT"),
            message("1700000001.000001", "精度92%以上で最速の設定を選ぶ", user="U2", thread_ts=PARENT),
        ]}
        for thread in (PARENT, f"C1:{PARENT}", "https://workspace.slack.com/archives/C1/p1700000000000001",
                       f"https://workspace.slack.com/archives/C1/p1700000001000001?thread_ts={PARENT}&cid=C1"):
            with self.subTest(thread=thread):
                replies.reset_mock()
                result = content(slack_reader.read_thread(self.client, "C1", self.allowed, thread))
                self.assertIn("精度と速度の比較", result)
                self.assertIn("精度92%以上で最速の設定を選ぶ", result)
                self.assertEqual(replies.call_args.kwargs["channel"], "C1")
                self.assertEqual(replies.call_args.kwargs["ts"], PARENT)

    def test_report_distinguishes_speakers_and_excludes_other_conversations(self):
        def reply(i, text, **fields):
            return message(f"170000000{i}.000001", text, thread_ts=PARENT, **fields)

        self.client.conversations_replies.return_value = {"messages": [
            message(PARENT, "▶︎比較", user="UBOT", bot_id="BBOT"),
            reply(1, "仮に95%なら？", user="U2"), reply(2, "90%で決定 <@U1>"),
            reply(3, "別の人", user="U9"), reply(4, "別のチャンネル", channel="C2"),
            reply(5, "別アプリ", bot_id="B9"), message("1700000006.000001", "別の親投稿"),
        ]}
        result = json.loads(slack_reader.read_thread(self.client, "C1", self.allowed, PARENT, requester="U1"))
        self.assertEqual([p["user"] for p in result["messages"]], ["Research Agent", "他の参加者", "依頼者"])
        self.assertIn("90%で決定", result["messages"][-1]["text"])
        self.assertNotIn("U1", str(result))

    def test_thread_continues_after_the_last_message_within_each_limit(self):
        replies = self.client.conversations_replies
        for count, text in ((50, "測定"), (2, "あ" * 6000)):
            with self.subTest(count=count):
                posts = [message(f"1700000000.{i:06}", text, thread_ts=PARENT) for i in range(1, count + 1)]
                tail = message("1700000001.000001", "最後の返信", thread_ts=PARENT)
                replies.side_effect = [{"messages": [*posts, tail]}, {"messages": [posts[0], tail]}]
                first = json.loads(slack_reader.read_thread(self.client, "C1", self.allowed, PARENT))
                self.assertEqual(len(first["messages"]), count)
                self.assertEqual(first["next_after"], posts[-1]["ts"])
                second = json.loads(slack_reader.read_thread(self.client, "C1", self.allowed, PARENT,
                                                             after=first["next_after"]))
                self.assertEqual(replies.call_args.kwargs["oldest"], posts[-1]["ts"])
                self.assertEqual([m["text"] for m in second["messages"]], ["最後の返信"])
                self.assertNotIn("next_after", second)

    def test_oversize_single_message_is_marked_as_partial(self):
        self.client.conversations_replies.return_value = {"messages": [message(PARENT, "あ" * 12001)]}
        result = json.loads(slack_reader.read_thread(self.client, "C1", self.allowed, PARENT))
        post, = result["messages"]
        self.assertEqual(len(post["text"]), 12000)
        self.assertTrue(post["truncated"])

    def test_invalid_or_foreign_thread_never_reads_messages(self):
        for thread in (f"C2:{PARENT}", "C1:invalid", "", f"C1:{PARENT}:extra",
                       "https://workspace.slack.com/archives/C2/p1700000000000001"):
            with self.subTest(thread=thread), self.assertRaises(ValueError):
                slack_reader.read_thread(self.client, "C1", self.allowed, thread)
        self.client.conversations_replies.assert_not_called()
        self.client.conversations_history.assert_not_called()

    def test_inaccessible_or_mismatched_channel_stops_before_reading_messages(self):
        channel = self.client.conversations_info.return_value["channel"]
        for changes in ({"id": "C2"}, {"is_member": False}, {"is_archived": True}):
            self.client.conversations_info.return_value = {"channel": {**channel, **changes}}
            for tool, argument in ((slack_reader.search_slack, "比較"), (slack_reader.read_thread, PARENT)):
                with self.subTest(changes=changes, tool=tool.__name__), self.assertRaises(ValueError):
                    tool(self.client, "C1", self.allowed, argument)
        self.client.conversations_replies.assert_not_called()
        self.client.conversations_history.assert_not_called()

    def test_search_and_thread_exclude_unapproved_authors_and_private_fields(self):
        page = {"messages": [
            message(PARENT, "比較の条件", files=[{"url_private": "https://example.org/private-file"}],
                    metadata={"event_payload": {"note": "内部メモ"}}),
            message("1700000001.000001", "比較の依頼", user="U9"),
            message("1700000002.000001", "比較した別アプリ", bot_id="BOTHER"),
            message("1700000003.000001", "比較の結果", user="UBOT", bot_id="BBOT"),
        ]}
        self.client.conversations_history.return_value = page
        self.client.conversations_replies.return_value = {
            "messages": [{**post, "thread_ts": PARENT} for post in page["messages"]],
        }
        for tool, argument in ((slack_reader.search_slack, "比較"), (slack_reader.read_thread, PARENT)):
            with self.subTest(tool=tool.__name__):
                result = content(tool(self.client, "C1", self.allowed, argument))
                self.assertIn("比較の条件", result)
                self.assertIn("比較の結果", result)
                for hidden in ("比較の依頼", "比較した別アプリ", "private-file", "内部メモ"):
                    self.assertNotIn(hidden, result)
