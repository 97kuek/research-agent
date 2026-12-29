"""招待、初期案内、返信を両 CLI までつないで確認する。"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml
from slack_sdk.errors import SlackApiError
from bot_case import BotTestCase
from src import config, onboarding, profiles, sessions, threadstate


class InvitationTest(BotTestCase):
    def setUp(self):
        super().setUp()
        runtime = self.folder / "runtime"
        self.enterContext(patch.multiple(config, RUNTIME_DIR=runtime, RESEARCH_ROOT=self.folder / "research",
                                         ADMIN_CHANNEL_ID="C9", ALLOWED_USER_IDS={"U1"}, ADMIN_USER_IDS={"U1"}))
        self.enterContext(patch.multiple(self.bot, ALLOWED_USER_IDS={"U1"}, StatusReporter=MagicMock()))
        self.enterContext(patch.object(profiles, "CHANNELS_FILE", self.folder / "channels.toml"))
        self.client = MagicMock()
        info = dict(id="C1", name="paper-review", is_member=True, is_ext_shared=False)
        self.client.conversations_info.return_value = {"channel": info}
        self.client.chat_postMessage.return_value = {"ok": True, "ts": "100.1", "channel": "C1"}
        self.client.conversations_replies.return_value = {"messages": []}
        self.context = SimpleNamespace(bot_user_id="UBOT")
        self.opening = "この研究はもう進めていますか？"
        self.generation = self.enterContext(patch.object(self.bot, "run_claude", return_value=(self.opening, None, False)))

    def test_bolt_passes_own_joins_but_filters_own_replies(self):
        manifest = yaml.safe_load((config.CONFIG_DIR / "slack-manifest.yaml").read_text())
        self.assertIn("member_joined_channel", manifest["settings"]["event_subscriptions"]["bot_events"])
        middleware = self.bot.IgnoreSelfExceptJoin()
        req = MagicMock()
        req.context.authorize_result.bot_user_id = req.context.user_id = "UBOT"
        req.context.ack.return_value = "ignored"
        for event, expected in [({"type": "message", "subtype": "channel_join"}, "accepted"),
                                ({"type": "message", "subtype": "group_join"}, "accepted"),
                                ({"type": "member_joined_channel"}, "accepted"),
                                ({"type": "message", "subtype": "bot_message"}, "ignored"),
                                ({"type": "message"}, "ignored")]:
            req.body = {"event": event}
            self.assertEqual(middleware.process(req=req, resp=None, next=lambda: "accepted"), expected)

    def test_invitation_creates_one_research_thread_and_accepts_unmentioned_reply(self):
        info = {"channel": "C1", "user": "UBOT", "inviter": "U1"}
        self.bot.on_thread_message({**info, "subtype": "channel_join", "ts": "99.9"}, self.client, self.context)
        self.bot.on_join({**info, "type": "member_joined_channel"}, self.client, self.context)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.generation.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_args_list[0].kwargs["text"], "▶︎オンボーディング")
        greeting = self.client.chat_postMessage.call_args.kwargs
        self.assertIn(self.opening, greeting["text"])
        self.assertEqual(greeting["thread_ts"], "100.1")
        self.assertEqual(greeting["blocks"][-1]["type"], "context_actions")
        self.assertTrue(threadstate.get(self.KEY)["research_intro"])
        for suffix, engine, model in [(2, "run_claude", "sonnet"), (3, "run_codex", "astra")]:
            threadstate.update(self.KEY, model=model)
            with (patch.object(self.bot, engine, return_value=("次の比較", None, False)) as run,
                  patch.object(self.bot, "post_reply")):
                self.bot.on_thread_message({"channel": "C1", "thread_ts": "100.1", "ts": f"100.{suffix}",
                                            "user": "U1", "text": "検索の精度を比べたい"}, self.client, self.context)
                self.assertIn("本人が決めた問い", run.call_args.args[0])
                if suffix == 2:
                    self.assertIn(self.opening, run.call_args.args[0])
                else:
                    self.assertNotIn(self.opening, run.call_args.args[0])
                self.assertEqual(run.call_args.args[3].work_dir, self.folder / "research" / "paper-review")

    def test_existing_channel_can_open_private_help_without_running_a_model(self):
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.client.reset_mock()
        with patch.object(self.bot, "route") as route:
            self.bot.on_mention({"channel": "C1", "ts": "110.1", "user": "U1", "text": "<@UBOT>"},
                                self.client, self.context)
        route.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        card = self.client.chat_postEphemeral.call_args.kwargs
        self.assertIn("Notion を接続", str(card["blocks"]))
        with patch.object(onboarding.notion, "menu") as menu:
            self.bot.on_setup(MagicMock(), {"user": {"id": "U1"}, "channel": {"id": "C1"},
                               "actions": [card["blocks"][-1]["elements"][-1]]}, self.client)
        menu.assert_called_once_with(self.client, "U1", "C1")

    def test_first_admin_invite_gets_a_tutorial_and_model_reply_without_mention(self):
        config.ADMIN_CHANNEL_ID = ""
        self.generation.return_value = ("管理チャンネルです。何を試しますか？", None, False)
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.assertEqual(json.loads(self.generation.call_args.args[0])["用途"], "管理")
        self.assertTrue(sessions.is_registered(self.KEY))
        with (patch.object(self.bot, "post_reply"), patch.object(self.bot, "run_claude",
                                                                return_value=("まず", None, False)) as turn):
            self.bot.on_thread_message({"channel": "C1", "thread_ts": "100.1", "ts": "100.3",
                                        "user": "U1", "text": "何ができる？"}, self.client, self.context)
            self.assertIn("初回案内", turn.call_args.args[0])
            self.assertIn("何を試しますか？", turn.call_args.args[0])

    def test_research_opening_is_isolated_and_uses_the_selected_engine(self):
        info = self.client.conversations_info.return_value["channel"]
        info["purpose"] = {"creator": "U1", "value": "既存の比較を追試する"}
        # 親投稿にすぐ回答されても、挨拶用の一時セッションで会話の累積値を消さない。
        threadstate.update(self.KEY, codex_usage={"session": "conversation"})
        with (patch.object(onboarding.model_updates, "defaults_for", return_value=("astra", "medium")),
              patch.object(self.bot, "run_codex", return_value=("どの比較を追試しますか？", None, False)) as run):
            self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.generation.assert_not_called()
        data, resume, _, profile, _, env = run.call_args.args
        self.assertEqual(json.loads(data)["チャンネルの目的"], "既存の比較を追試する")
        self.assertIsNone(resume)
        self.assertIsNone(profile.request_dir)
        self.assertEqual(profile.name, "onboarding")
        self.assertFalse(profile.work_dir.exists())
        self.assertEqual(threadstate.get(self.KEY)["codex_usage"], {"session": "conversation"})
        self.assertTrue(json.loads((self.folder / "usage.jsonl").read_text())["onboarding"])
        self.assertEqual(set(env), {"AGENT_THREAD"})
        self.assertIn("どの比較を", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_cli_failure_falls_back_once_and_preserves_thread(self):
        self.generation.side_effect = TimeoutError
        event = {"channel": "C1", "user": "UBOT", "inviter": "U1"}
        self.bot.on_join(event, self.client, self.context)
        self.bot.on_join(event, self.client, self.context)
        self.generation.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertIn("これから", self.client.chat_postMessage.call_args.kwargs["text"])
        self.assertTrue(sessions.is_registered(self.KEY))

    def test_do_not_greet_if_channel_became_external_during_generation(self):
        def share(*args):
            self.client.conversations_info.return_value["channel"]["is_ext_shared"] = True
            return "案内", None, False
        self.generation.side_effect = share
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn("opening", threadstate.get(self.KEY))

    def test_unsupported_feedback_block_falls_back_without_sending_a_private_purpose(self):
        purpose = {"creator": "U1", "value": "ntn_" + "x" * 32}
        self.client.conversations_info.return_value["channel"]["purpose"] = purpose
        self.client.chat_postMessage.side_effect = [
            {"ts": "100.1"}, SlackApiError("拒否", {"error": "invalid_blocks"}), {"ts": "100.2"}]
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.assertNotIn("チャンネルの目的", self.generation.call_args.args[0])
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["type"], "actions")
        self.assertEqual(threadstate.get(self.KEY)["opening"], self.opening)
