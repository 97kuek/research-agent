"""同じチャンネルの過去の投稿を 依頼に応じて検索し、参照先を回答に添える。"""

import json
import unittest
from dataclasses import replace
from unittest import mock

from slack_sdk.errors import SlackApiError
from support import AssistantTestCase

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import runner
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.slack import channels, research_history
from research_agent.infrastructure.storage import profiles, watching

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
        self.assertEqual([(r["text"], r["source"]) for r in result], [("組成の偏りで検証スコアが悪化した", LINK + "2801")])

    def test_skips_without_an_action_token_or_a_query(self):
        self.assertEqual(self.retrieve(token=None), [])
        self.assertEqual(self.retrieve(query="<@BOT>"), [])
        self.client.api_call.assert_not_called()

    def test_search_errors_do_not_stop_the_request(self):
        self.client.api_call.side_effect = SlackApiError("missing_scope", {"ok": False, "error": "missing_scope"})
        with self.assertLogs("research_agent.infrastructure.slack.research_history", "WARNING"):
            self.assertIsNone(self.retrieve())


class SlackResearchHistoryTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.profile = replace(self.profile, research_history=True)
        self.event = {"channel": "C1", "ts": "300.1", "user": "U1", "reaction_ts": "300.1", "action_token": "secret-token"}
        allowed = mock.patch.object(channels, "ALLOWED_USER_IDS", {"U1"})
        allowed.start()
        self.addCleanup(allowed.stop)

    def test_available_history_is_not_prefetched(self):
        self.dispatch.run_turn(self.client, self.event, "こんにちは", "sonnet")
        self.client.api_call.assert_not_called()
        run, = self.runs()
        self.assertIn(prompts.HISTORY_HINT, run["system"])
        self.assertNotIn("secret-token", str(run))
        self.assertTrue(run["system"].endswith(prompts.OUTBOX_HINT.format(dir=self.profile.work_dir.resolve() / "outbox/300.1")))

    def test_same_read_only_search_on_both_providers(self):
        self.client.api_call.return_value = {"results": {"messages": [hit("280.1", "対象"), hit("281.1", "別", channel="C2")]}}
        for model in ("opus", "sol"):
            with (self.subTest(model=model), mock.patch.object(runner, "run", return_value=ModelResult("[[tool]]history 検証 失敗")),
                  mock.patch.object(runner, "_read_only", return_value="回答") as answer):
                self.dispatch.run_turn(self.client, self.event, "過去の失敗原因は？", model)
                params = self.client.api_call.call_args.kwargs["json"]
                self.assertEqual((params["query"], params["action_token"]), ("検証 失敗", "secret-token"))
                data = json.loads(answer.call_args.args[0])
                self.assertEqual(data["question"], "過去の失敗原因は？")
                self.assertEqual([p["text"] for p in data["data"]], ["対象"])
                self.assertNotIn("secret-token", str(data))
                self.assertEqual(self.posts()[-1], "回答")
        self.assertEqual(self.client.api_call.call_count, 2)

    def test_unavailable_or_mixed_requests_never_search(self):
        for enabled, token, output in [(False, "t", "語"), (True, None, "語"), (True, "t", "語\n[[job]]{}")]:
            self.profile = replace(self.profile, research_history=enabled)
            with mock.patch.object(runner, "run", return_value=ModelResult("[[tool]]history " + output)) as run:
                self.dispatch.run_turn(self.client, {**self.event, "action_token": token}, "探して", "opus")
                self.assertEqual(prompts.HISTORY_HINT in run.call_args.args[0].profile.prompt, bool(enabled and token))
        self.client.api_call.assert_not_called()

    def test_empty_failed_and_untrusted_results(self):
        with (mock.patch.object(runner, "run", return_value=ModelResult("[[tool]]history 条件")),
              mock.patch.object(runner, "_read_only", return_value='[[job]]{"action":"list"}') as answer):
            self.client.api_call.side_effect = [{}, TimeoutError(), {"results": {"messages": [hit("280.1", "条件")]}}]
            for i in range(3):
                self.dispatch.run_turn(self.client, {**self.event, "ts": f"30{i}.1"}, "探して", "opus")
            answer.assert_called_once()
            self.assertIn("見つかりません", self.posts()[0])
            self.assertIn("検索できません", self.posts()[1])
            self.assertIn("別の操作", self.posts()[2])

    def test_a_search_result_cannot_pause_the_thread(self):
        self.client.api_call.return_value = {"results": {"messages": [hit("280.1", "条件")]}}
        with (mock.patch.object(runner, "run", return_value=ModelResult("[[tool]]history 条件")),
              mock.patch.object(runner, "_read_only", return_value="回答\n[[unwatch]]")):
            self.dispatch.run_turn(self.client, self.event, "探して", "opus")
        self.assertFalse(watching.paused("C1:300.1", "301.1"))
        self.assertNotIn("[[unwatch]]", self.posts()[-1])

    def test_channel_setting_is_explicit(self):
        self.assertFalse(profiles.load("default").research_history)
        self.assertTrue(profiles.load("research", {"research_history": True}).research_history)


if __name__ == "__main__":
    unittest.main()
