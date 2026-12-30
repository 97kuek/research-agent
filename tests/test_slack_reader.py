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

    def test_parent_receipt_matches_only_our_post_in_the_requested_channel(self):
        metadata = {"event_type": "research_agent_report", "event_payload": {"receipt": "weekly"}}
        post = message(PARENT, "報告", bot_id="BBOT", metadata=metadata)
        history = self.client.conversations_history
        history.side_effect = [
            {"messages": [post | overrides for overrides in (
                {"bot_id": "other"}, {"channel": "C2"}, {"hidden": True}, {"metadata": {}},
                {"thread_ts": "100.1"}, {"subtype": "thread_broadcast"})],
             "response_metadata": {"next_cursor": "next"}},
            {"messages": [post | {"thread_ts": PARENT}]},
            {"messages": [post]},
        ]
        for _ in range(2):
            found = slack_reader.report_message(self.client, "C1", None, metadata)
            self.assertEqual(found["ts"], PARENT)
        options = dict(channel="C1", limit=100, include_all_metadata=True)
        self.assertEqual(history.call_args_list, [mock.call(**options), mock.call(**options, cursor="next"),
                                                  mock.call(**options)])
        self.client.conversations_replies.assert_not_called()

    def test_nightly_conversations_limit_period_participants_and_private_text(self):
        self.client.conversations_info.return_value["channel"]["is_ext_shared"] = False
        replies = self.client.conversations_replies

        def reply(i, text, **fields):
            return message(f"170000000{i}.000001", text, thread_ts=PARENT, **fields)

        replies.side_effect = [
            SlackApiError("deleted", {"error": "thread_not_found"}),
            {"messages": [message(PARENT, "対象期間より前"), reply(1, "前回まで"),
                          reply(2, "非公開", user="U2"), reply(3, "他のアプリ", bot_id="B9"),
                          reply(4, "別の投稿") | {"thread_ts": "123.1"}, reply(5, "別の場所", channel="C2"),
                          reply(6, "未確定", edited={"ts": "1700000009.1"}),
                          reply(7, "比較 <@U9> https://example.test", files=[{"title": "添付"}]),
                          reply(8, "精度 API_KEY=hidden", user="UBOT", bot_id="BBOT"), reply(9, "翌日")]},
        ]
        result = slack_reader.nightly_conversations(
            self.client, "C1", self.allowed, [("1.2", "U9"), ("2.2", "U1"), (PARENT, "U1")],
            after=1700000001.000001, until=1700000008.000001)
        self.assertEqual(result, [{"会話": [{"発言者": "依頼者", "本文": "比較 ［省略］ ［省略］"},
                                        {"発言者": "Research Agent", "本文": "精度 ［省略］"}]}])
        self.assertEqual([call.kwargs["ts"] for call in replies.call_args_list], ["2.2", PARENT])
        self.client.conversations_history.assert_not_called()

    def test_nightly_conversations_only_read_bounded_samples_in_internal_channels(self):
        threads = [(f"{i}.1", "U1") for i in range(1, 9)]
        replies = self.client.conversations_replies

        def sample():
            return slack_reader.nightly_conversations(self.client, "C1", self.allowed, threads, after=0, until=99)

        info = self.client.conversations_info.return_value["channel"]
        for flag in (None, True):
            info["is_ext_shared"] = flag
            self.assertEqual(sample(), [])
        replies.assert_not_called()
        info["is_ext_shared"] = False
        replies.side_effect = lambda ts, **kw: {"messages": [
            message(f"10.{i}", str(i) * 900, thread_ts=ts) for i in range(1, 9)]}
        result = sample()
        self.assertEqual(len(result), 6)
        self.assertEqual(replies.call_count, 6)
        for thread in result:
            self.assertEqual([item["本文"] for item in thread["会話"]], [str(i) * 400 + "…" for i in range(3, 9)])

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

    def test_paper_history_returns_only_identifiers_from_our_visible_thread_posts(self):
        replies = self.client.conversations_replies
        ts = "1700000002.000001"
        text = ("非公開メモ <https://doi.org/10.1000/Test|原文> DOI:10.1000/test. "
                "https://doi.org/10.1000/one%2Fpart;10.1000/two https://doi.org/10.1000/skip%3Cx "
                "https://arxiv.org/pdf/2401.01234v2.pdf arXiv:hep-th/9901001 "
                "https://aclanthology.org/2025.emnlp-main.1017/ PMID:12345 "
                "<https://openreview.net/forum?id=AbCd_09&token=hidden|リンク> "
                "https://private.test/10.1000/secret https://doi.org/10.1000/xapp-test-token")
        replies.side_effect = [
            {"messages": [
                message(PARENT, "DOI:10.1000/user"),
                message("1700000001.000001", "DOI:10.1000/other", thread_ts=PARENT, bot_id="B9"),
                message(ts, "DOI:10.1000/foreign", thread_ts="123.1", bot_id="BBOT"),
                message(ts, text, thread_ts=PARENT, bot_id="BBOT"),
                message("1700000003.000001", "文" * 12001, thread_ts=PARENT, user="UBOT"),
            ]},
            {"messages": [message("1700000003.000001", "文" * 12001, thread_ts=PARENT, user="UBOT")]},
        ]
        first = json.loads(slack_reader.paper_history(self.client, "C1", PARENT))
        self.assertEqual(first, {"posts": [{"posted_at": "2023-11-14T22:13:22+00:00", "ids": [
            "doi:10.1000/test", "doi:10.1000/one/part", "doi:10.1000/two",
            "arXiv:2401.01234v2", "arXiv:hep-th/9901001", "ACL:2025.emnlp-main.1017",
            "PMID:12345", "OpenReview:AbCd_09"]}], "next_after": ts})
        second = json.loads(slack_reader.paper_history(self.client, "C1", PARENT, first["next_after"]))
        self.assertEqual(second, {"posts": [], "truncated": True})
        self.assertEqual(replies.call_args.kwargs["oldest"], ts)
        self.client.conversations_history.assert_not_called()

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
