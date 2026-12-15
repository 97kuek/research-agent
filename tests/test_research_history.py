"""同じチャンネルの過去の投稿を Slack の検索で探し、リンク付きで依頼に添える。"""

import json
import unittest
from dataclasses import replace
from unittest import mock

from slack_sdk.errors import SlackApiError
from support import AssistantTestCase

from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.slack import research_history
from research_agent.infrastructure.storage import profiles

LINK = "https://test.slack.com/archives/C1/p"


def hit(ts, text, user="U1", channel="C1", **fields):
    return {"message_ts": ts, "content": text, "author_user_id": user, "channel_id": channel,
            "permalink": LINK + ts.replace(".", ""), "is_author_bot": False, **fields}


class RetrievalTest(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock()
        self.client.api_call.return_value = {"ok": True, "results": {"messages": [
            hit("280.1", "<@U1> 組成の偏りで検証スコアが悪化した"),
            hit("290.1", "別の人の記録", user="U2"),
            hit("291.1", "assistant の返信", is_author_bot=True),
            hit("292.1", "別チャンネル", channel="C2"),
            hit("300.1", "今のスレッドの親"),
            hit("301.1", "今のスレッドの返信", permalink=f"{LINK}3011?thread_ts=300.1"),
        ]}}

    def retrieve(self, query="検証スコアが悪化した理由", token="token"):
        return research_history.retrieve(self.client, "C1", "300.1", "305.1", query, {"U1"}, token)

    def test_searches_the_channel_and_keeps_only_allowed_posts_from_other_threads(self):
        result = self.retrieve("<@BOT> 検証スコアが悪化した理由")
        kwargs = self.client.api_call.call_args.kwargs
        self.assertEqual(self.client.api_call.call_args.args, ("assistant.search.context",))
        self.assertEqual(kwargs["json"]["query"], "検証スコアが悪化した理由")
        self.assertEqual((kwargs["json"]["action_token"], kwargs["json"]["context_channel_id"], kwargs["json"]["before"]),
                         ("token", "C1", 305))
        records = json.loads(result.removeprefix("【過去の Slack 投稿】\n"))
        self.assertEqual([(r["text"], r["source"]) for r in records], [("組成の偏りで検証スコアが悪化した", LINK + "2801")])

    def test_skips_without_an_action_token_or_a_query(self):
        self.assertEqual(self.retrieve(token=None), "")
        self.assertEqual(self.retrieve(query="<@BOT>"), "")
        self.client.api_call.assert_not_called()

    def test_search_errors_do_not_stop_the_request(self):
        self.client.api_call.side_effect = SlackApiError("missing_scope", {"ok": False, "error": "missing_scope"})
        with self.assertLogs("research_agent.infrastructure.slack.research_history", "WARNING"):
            self.assertEqual(self.retrieve(), "")


class SlackResearchHistoryTest(AssistantTestCase):
    def test_only_opted_in_channels_search_with_the_mentions_action_token(self):
        self.profile = replace(self.profile, research_history=True)
        event = {"channel": "C1", "ts": "300.1", "user": "U1", "text": "条件を探して", "action_token": "token"}
        with mock.patch.object(research_history, "retrieve", return_value="過去の実験メモ") as retrieve:
            self.assistant.route(self.client, event, event["text"], "sonnet")
            self.profile = replace(self.profile, research_history=False)
            self.assistant.route(self.client, {**event, "ts": "302.1"}, event["text"], "sonnet")
        self.assertEqual(retrieve.call_count, 1)
        self.assertEqual(retrieve.call_args.args[4:], ("条件を探して", self.assistant.ALLOWED_USER_IDS, "token"))
        self.assertIn("過去の実験メモ", self.runs()[0]["prompt"])
        self.assertNotIn("過去の実験メモ", self.runs()[1]["prompt"])

    def test_search_hits_change_only_the_message_and_thread_path_comes_last(self):
        self.profile = replace(self.profile, research_history=True)
        with mock.patch.object(research_history, "retrieve", side_effect=["検索結果", "", ""]):
            for ts, thread in (("100.2", "100.1"), ("100.3", "100.1"), ("200.2", "200.1")):
                event = {"channel": "C1", "ts": ts, "thread_ts": thread, "user": "U1", "action_token": "token"}
                self.assistant.route(self.client, event, "調べて", "opus")
        hit, miss, other = self.runs()
        self.assertEqual(hit["system"], miss["system"])
        self.assertEqual(miss["system"].replace("/100.1", "/200.1"), other["system"])
        self.assertIn(prompts.HISTORY_HINT, hit["system"])
        self.assertIn("検索結果", hit["prompt"])
        self.assertNotIn("検索結果", miss["prompt"])
        self.assertTrue(hit["system"].endswith(prompts.OUTBOX_HINT.format(dir=self.profile.work_dir.resolve() / "outbox/100.1")))
        self.assertIn("TaskCreate", hit["system"])
        self.assertNotIn("agent-plan", hit["system"])

    def test_channel_setting_is_explicit(self):
        self.assertFalse(profiles.load("default").research_history)
        self.assertTrue(profiles.load("research", {"research_history": True}).research_history)


if __name__ == "__main__":
    unittest.main()
