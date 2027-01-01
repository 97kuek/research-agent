"""研究チャンネルの検索とスレッド取得を架空の Slack 応答で確かめる。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from slack_sdk.errors import SlackApiError

from bot_case import config, threadstate
from src import slack_reader


PARENT = "1700000000.000001"


def message(ts, text, **fields):
    return {"ts": ts, "text": text, "user": "U1", **fields}


def content(result):
    """JSON のキーやエスケープ方法に依存せず、モデルに届く内容を調べる。"""
    return json.dumps(json.loads(result), ensure_ascii=False)


class SlackReaderTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(threadstate, "THREADS_FILE", root / "threads.sqlite3"))
        self.client = mock.MagicMock()
        self.client.auth_test.return_value = {"user_id": "UBOT", "bot_id": "BBOT"}
        self.client.conversations_info.return_value = {
            "channel": {"id": "C1", "is_member": True, "is_archived": False},
        }
        self.allowed = {"U1", "U2"}

    def test_permalink_checks_the_response_and_the_destination_before_display(self):
        url = "https://example.slack.com/archives/C1/p1700000000000001"
        for result in (dict(channel="C2", permalink=url), dict(ok=False, permalink=url),
                       dict(permalink=url.replace("C1", "C2")), dict(permalink=url.replace("https:", "http:")),
                       dict(permalink=url + "|別のリンク>"), dict(permalink="https:///"), {}):
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.client.chat_getPermalink.return_value = result
                slack_reader.permalink(self.client, "C1", PARENT)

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
                          reply(7, "Hit@1とRecall@5 <@U9> a@1.org https://example.test", files=[{"title": "添付"}]),
                          reply(8, "精度 API_KEY=hidden", user="UBOT", bot_id="BBOT"), reply(9, "翌日")]},
        ]
        result = slack_reader.nightly_conversations(
            self.client, "C1", self.allowed, [("1.2", "U9"), ("2.2", "U1"), (PARENT, "U1")],
            after=1700000001.000001, until=1700000008.000001)
        self.assertEqual(result, [{"会話": [{"発言者": "依頼者", "本文": "Hit@1とRecall@5 ［省略］ ［省略］ ［省略］"},
                                        {"発言者": "Research Agent", "本文": "精度 ［省略］"}]}])
        self.assertEqual([call.kwargs["ts"] for call in replies.call_args_list], ["2.2", PARENT])
        self.client.conversations_history.assert_not_called()
        for value in ("sk-example", "値はsk-example", "export API_KEY=example"):
            self.assertTrue(slack_reader.contains_credential(value))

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

        threads = threads[:1]
        page = {"messages": [message(f"{i}.1", str(i), thread_ts="1.1") for i in range(2, 10)],
                "response_metadata": {"next_cursor": "next"}}
        replies.side_effect = [page, {"messages": [message("10.1", "訂正", thread_ts="1.1")]}]
        self.assertEqual([row["本文"] for row in sample()[0]["会話"]], ["5", "6", "7", "8", "9", "訂正"])
        self.assertEqual(replies.call_args.kwargs["cursor"], "next")
        replies.side_effect = [page, page]
        with self.assertRaises(ValueError):
            sample()
        replies.side_effect = [page, SlackApiError("deleted", {"error": "thread_not_found"})]
        self.assertEqual(sample(), [])

    def test_night_skips_private_edits_and_earlier_requests_after_resuming(self):
        self.client.conversations_info.return_value["channel"]["is_ext_shared"] = False
        key = "C1:1.1"
        # 旧版で停止し、同じ指示をもう一度受けた後に再開した。
        threadstate.update(key, mentions_only=True, watch_since="2.1")
        threadstate.set_watch(key, "5.1", enabled=False)
        threadstate.set_watch(key, "7.1", enabled=True)
        self.client.conversations_replies.return_value = {"messages": [
            message("3.1", "前日に停止中だった相談", thread_ts="1.1"),
            message("4.1", "後から <@UBOT> を追加", thread_ts="1.1", edited={"ts": "8.2"}),
            message("5.2", "<@UBOT> 比較して", thread_ts="1.1"),
            message("6.1", "再開前の相談", thread_ts="1.1"),
            message("7.2", "再開後の相談", thread_ts="1.1"),
        ]}
        chats = slack_reader.nightly_conversations(
            self.client, "C1", self.allowed, [("1.1", "U1")], after=5, until=9,
            earlier={"1.1": ["3.1", "4.1"]})
        self.assertEqual([p["本文"] for p in chats[0]["会話"]], ["［省略］ 比較して", "再開後の相談"])

    def test_memory_operations_are_hidden_in_search_history_and_experiment_reports(self):
        parent = message(PARENT, "架空のメモ", reply_count=3)
        broadcast = message("1700000003.000001", "架空の条件", thread_ts=PARENT, subtype="thread_broadcast")
        self.client.conversations_history.return_value = {"messages": [broadcast, parent]}
        private = "1700000001.000001"
        self.client.conversations_replies.return_value = {"messages": [
            parent, message(private, "架空の設定", thread_ts=PARENT),
            message("1700000002.000001", "架空の本人画面", thread_ts=PARENT, is_ephemeral=True, bot_id="BBOT"),
            broadcast,
        ]}
        with mock.patch("src.memory.excluded", side_effect=lambda channel, ts: ts in (PARENT, private)):
            for raw in (slack_reader.search_slack(self.client, "C1", self.allowed, "架空"),
                        slack_reader.read_thread(self.client, "C1", self.allowed, PARENT),
                        slack_reader.read_thread(self.client, "C1", self.allowed, PARENT, requester="U1")):
                result = content(raw)
                self.assertEqual(result.count("架空の条件"), 1)
                self.assertNotIn("メモ", result)
                self.assertNotIn("設定", result)
                self.assertNotIn("本人画面", result)

    def test_thread_reads_only_local_timestamps_keys_and_slack_links(self):
        for thread in (f"C2:{PARENT}", "C1:invalid", "", f"C1:{PARENT}:extra",
                       "https://workspace.slack.com/archives/C2/p1700000000000001"):
            with self.subTest(thread=thread), self.assertRaises(ValueError):
                slack_reader.read_thread(self.client, "C1", self.allowed, thread)
        self.client.conversations_replies.assert_not_called()
        self.client.conversations_history.assert_not_called()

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

    def test_paper_history_keeps_identifiers_at_every_split_and_separates_other_replies(self):
        for ref, expected in (
            ("10.1234/abc.test-123", "doi:10.1234/abc.test-123"),
            ("<https://doi.org/10.1234%2Fab%2Fc|論文>", "doi:10.1234/ab/c"),
            ("https://arxiv.org/pdf/2401.01234v2.pdf", "arXiv:2401.01234v2"),
            ("PMID: 123456", "PMID:123456"),
            ("https://openreview.net/forum?id=AbCd_09", "OpenReview:AbCd_09"),
        ):
            for offset in range(1, len(ref)):
                prefix = "文" * (config.SLACK_CHUNK - offset - 1) + " "
                text = prefix + ref
                size = slack_reader.chunk_size(text, config.SLACK_CHUNK)
                self.client.conversations_replies.return_value = {"messages": [
                    message(f"170000000{i}.000001", chunk, thread_ts=PARENT, bot_id="BBOT")
                    for i, chunk in enumerate((text[:size], text[size:], "unrelated"), 1)
                ]}
                result = json.loads(slack_reader.paper_history(self.client, "C1", PARENT))
                self.assertEqual([post["ids"] for post in result["posts"]], [[expected]], (ref, offset))

    def channel_papers(self, after=None):
        return json.loads(slack_reader.paper_history(self.client, "C1", "90.1", after, scope="channel"))

    def test_channel_papers_include_bot_replies_under_other_people_without_exposing_text(self):
        self.client.conversations_info.return_value["channel"]["is_ext_shared"] = False
        reply = message("104.1", "内部メモ DOI:10.1234/abc", bot_id="BBOT", thread_ts="101.1")
        self.client.conversations_history.return_value = {"messages": [
            message("105.1", "PMID:123", user="UBOT"),
            {**reply, "subtype": "thread_broadcast"},
            message("103.1", "PMID:456", bot_id="BBOT", channel="C2", reply_count=1),
            message("102.1", "PMID:234", bot_id="BBOT", hidden=True),
            message("101.1", "PMID:789", reply_count=6),
        ]}
        excluded = [{**reply, "ts": f"101.{i}", **fields} for i, fields in enumerate((
            {}, {"bot_id": "B9"}, {"hidden": True}, {"channel": "C2"},
            {"thread_ts": "102.1"}, {"is_ephemeral": True}), 1)]
        self.client.conversations_replies.return_value = {"messages": [*excluded, reply]}
        self.assertEqual(self.channel_papers(), {"posts": [
            {"thread_key": "C1:105.1", "posted_at": "1970-01-01T00:01:45+00:00", "ids": ["PMID:123"]},
            {"thread_key": "C1:101.1", "posted_at": "1970-01-01T00:01:44+00:00", "ids": ["doi:10.1234/abc"]},
        ]})
        self.client.conversations_replies.assert_called_once_with(channel="C1", ts="101.1", limit=100)

    def test_channel_papers_resume_replies_then_older_parents_without_duplicates(self):
        self.client.conversations_info.return_value["channel"]["is_ext_shared"] = False
        parent = message("101.1", "PMID:1", bot_id="BBOT", reply_count=2)
        page = {"messages": [parent], "has_more": True}
        history = self.client.conversations_history
        history.side_effect = [page, page, {"messages": [message("90.1", "PMID:4", bot_id="BBOT")]}]
        replies = self.client.conversations_replies
        replies.side_effect = [
            {"messages": [parent, message("102.1", "PMID:2", thread_ts="101.1", bot_id="BBOT")],
             "response_metadata": {"next_cursor": "next"}},
            {"messages": [parent, message("103.1", "PMID:3", thread_ts="101.1", bot_id="BBOT")]},
        ]
        first = self.channel_papers()
        second = self.channel_papers(first["next_after"])
        third = self.channel_papers(second["next_after"])
        self.assertEqual(first["next_after"], "101.1:102.1")
        self.assertEqual(second["next_after"], "101.1")
        self.assertNotIn("next_after", third)
        self.assertEqual([post["ids"] for data in (first, second, third) for post in data["posts"]],
                         [["PMID:1"], ["PMID:2"], ["PMID:3"], ["PMID:4"]])
        self.assertTrue(history.call_args_list[1].kwargs["inclusive"])
        self.assertEqual(replies.call_args.kwargs["oldest"], "102.1")
        history.assert_called_with(channel="C1", latest="101.1", limit=100)

    def test_channel_papers_restrict_access_and_bound_reply_requests(self):
        info = self.client.conversations_info.return_value["channel"]
        for flag in (None, True):
            info["is_ext_shared"] = flag
            with self.assertRaises(ValueError):
                self.channel_papers()
        info["is_ext_shared"] = False
        for cursor in ("C2:101.1", "101.1:invalid", "101.1:100.1"):
            with self.assertRaises(ValueError):
                self.channel_papers(cursor)
        history = self.client.conversations_history
        history.assert_not_called()
        history.return_value = {"messages": [message(f"{i}.1", "依頼", reply_count=1) for i in range(6, 0, -1)]}
        replies = self.client.conversations_replies
        replies.side_effect = lambda ts, **kw: {"messages": [message("9.1", "返信", thread_ts=ts)]}
        self.assertEqual(self.channel_papers(), {"posts": [], "next_after": "2.1"})
        self.assertEqual(replies.call_count, 5)

    def test_channel_papers_can_stop_after_the_parent_before_the_first_reply(self):
        self.client.conversations_info.return_value["channel"]["is_ext_shared"] = False
        parents = [message(f"{i}.1", f"PMID:{i}", bot_id="BBOT") for i in range(50, 0, -1)]
        parents[-1]["reply_count"] = 1
        self.client.conversations_history.side_effect = [{"messages": parents}, {"messages": parents[-1:]}]
        self.client.conversations_replies.return_value = {
            "messages": [message("51.1", "PMID:51", thread_ts="1.1", bot_id="BBOT")]}
        first = self.channel_papers()
        self.assertEqual(len(first["posts"]), 50)
        self.assertEqual(first["next_after"], "1.1:1.1")
        second = self.channel_papers(first["next_after"])
        self.assertEqual([p["ids"] for p in second["posts"]], [["PMID:51"]])
        self.assertNotIn("next_after", second)

    def test_channel_papers_report_failures_and_do_not_repeat_stalled_cursors(self):
        self.client.conversations_info.return_value["channel"]["is_ext_shared"] = False
        parent = message("101.1", "PMID:1", bot_id="BBOT", reply_count=1)
        history = self.client.conversations_history
        history.side_effect = [{"messages": [parent]}] * 3 + [{"messages": [], "has_more": True},
                                                             ConnectionError("内部メモ")]
        self.client.conversations_replies.side_effect = [
            ConnectionError("内部メモ"), {"messages": []}, {"messages": [parent], "has_more": True},
        ]
        for cursor in (None, None, "101.1:103.1", "101.1", None):
            data = self.channel_papers(cursor)
            self.assertIn("incomplete", data)
            self.assertNotIn("next_after", data)
            self.assertNotIn("内部メモ", str(data))

    def test_inaccessible_or_mismatched_channel_stops_before_reading_messages(self):
        channel = self.client.conversations_info.return_value["channel"]
        for changes in ({"id": "C2"}, {"is_member": False}, {"is_archived": True}):
            self.client.conversations_info.return_value = {"channel": {**channel, **changes}}
            for tool, argument in ((slack_reader.search_slack, "比較"), (slack_reader.read_thread, PARENT)):
                with self.subTest(changes=changes, tool=tool.__name__), self.assertRaises(ValueError):
                    tool(self.client, "C1", self.allowed, argument)
        self.client.conversations_replies.assert_not_called()
        self.client.conversations_history.assert_not_called()

    def test_search_and_thread_keep_visible_replies_and_strip_private_fields(self):
        parent = message(PARENT, "比較の条件", reply_count=4, files=[{"url_private": "https://example.org/private-file"}],
                         metadata={"event_payload": {"note": "内部メモ"}})
        self.client.conversations_history.return_value = {"messages": [parent]}
        replies = self.client.conversations_replies
        replies.return_value = {"messages": [
            parent, message("1700000001.000001", "比較の依頼", user="U9", thread_ts=PARENT),
            message("1700000002.000001", "比較した別アプリ", bot_id="BOTHER", thread_ts=PARENT),
            message("1700000003.000001", "比較の結果", user="UBOT", bot_id="BBOT", thread_ts=PARENT),
            message("1700000004.000001", "比較した回答の精度は92%", user="U2", thread_ts=PARENT),
        ]}
        for tool, argument in ((slack_reader.search_slack, "比較"), (slack_reader.read_thread, PARENT)):
            with self.subTest(tool=tool.__name__):
                replies.reset_mock()
                result = content(tool(self.client, "C1", self.allowed, argument))
                self.assertEqual(replies.call_args.kwargs["channel"], "C1")
                self.assertEqual(replies.call_args.kwargs["ts"], PARENT)
                for visible in ("比較の条件", "比較の結果", "精度は92%", f"C1:{PARENT}"):
                    self.assertIn(visible, result)
                for hidden in ("比較の依頼", "比較した別アプリ", "private-file", "内部メモ"):
                    self.assertNotIn(hidden, result)
