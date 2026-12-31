"""招待、初期案内、返信を両 CLI までつないで確認する。"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import yaml
from bot_case import BotTestCase
from src import config, onboarding, profiles, sessions, threadstate


class InvitationTest(BotTestCase):
    def setUp(self):
        super().setUp()
        runtime = self.folder / "runtime"
        self.enterContext(patch.multiple(config, RUNTIME_DIR=runtime, RESEARCH_ROOT=self.folder / "research",
                                         DEFAULT_MODEL="sol", ADMIN_MODEL="astra",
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
        self.generation = self.enterContext(patch.object(self.bot, "run_codex", return_value=(self.opening, None, False)))
        self.claude = self.enterContext(patch.object(self.bot, "run_claude", return_value=(self.opening, None, False)))

    def test_bolt_passes_own_joins_but_filters_own_replies(self):
        manifest = yaml.safe_load((config.CONFIG_DIR / "slack-manifest.yaml").read_text())
        # README のリンクから作成したアプリでも、手動設定と同じイベントと権限を使う。
        readme = (config.ROOT_DIR / "README.md").read_text()
        link = readme.split("[slack-app]: ", 1)[1].splitlines()[0]
        params = parse_qs(urlsplit(link).query)
        self.assertEqual(params["new_app"], ["1"])
        self.assertEqual(json.loads(params["manifest_json"][0]), manifest)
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
        self.assertEqual(self.generation.call_args.args[2], config.MODELS["sol"]["id"])
        self.assertEqual(self.generation.call_args.args[3].effort, "medium")
        self.assertEqual(self.client.chat_postMessage.call_args_list[0].kwargs["text"], "▶︎オンボーディング")
        greeting = self.client.chat_postMessage.call_args.kwargs
        self.assertIn(self.opening, greeting["text"])
        self.assertEqual(greeting["thread_ts"], "100.1")
        self.assertEqual([b["type"] for b in greeting["blocks"]], ["section", "section", "context"])
        self.assertTrue(threadstate.get(self.KEY)["research_intro"])
        for suffix, engine, model in [(2, "run_claude", "sonnet"), (3, "run_codex", "astra")]:
            threadstate.update(self.KEY, model=model)
            with (patch.object(self.bot, engine, return_value=("比較する検索条件は？", None, False)) as run,
                  patch.object(self.bot, "post_reply", return_value=f"200.{suffix}")):
                text = "検索の精度を比べたい" if suffix == 2 else "上位5件と10件で比べたい"
                self.bot.on_thread_message({"channel": "C1", "thread_ts": "100.1", "ts": f"100.{suffix}",
                                            "user": "U1", "text": text}, self.client, self.context)
                prompt = run.call_args.args[0]
                if suffix == 2:
                    self.assertIn("初回案内", prompt)
                    self.assertIn(self.opening, prompt)
                else:
                    self.assertNotIn("初回案内", prompt)
                    self.assertNotIn(self.opening, prompt)
                    self.assertIn("比較する検索条件は？", prompt)
                self.assertEqual(run.call_args.args[3].work_dir, self.folder / "research" / "paper-review")

    def test_first_admin_invite_gets_a_tutorial_and_model_reply_without_mention(self):
        config.ADMIN_CHANNEL_ID = ""
        self.generation.return_value = ("管理チャンネルです。何を試しますか？", None, False)
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.assertEqual(json.loads(self.generation.call_args.args[0])["用途"], "管理")
        self.assertEqual(self.generation.call_args.args[2], config.MODELS["astra"]["id"])
        self.assertEqual(self.generation.call_args.args[3].effort, "medium")
        self.assertTrue(sessions.is_registered(self.KEY))
        with (patch.object(self.bot, "post_reply", return_value="200.3"),
              patch.object(self.bot, "run_codex", return_value=("まず", None, False)) as turn):
            self.bot.on_thread_message({"channel": "C1", "thread_ts": "100.1", "ts": "100.3",
                                        "user": "U1", "text": "何ができる？"}, self.client, self.context)
            self.assertIn("初回案内", turn.call_args.args[0])
            self.assertIn("何を試しますか？", turn.call_args.args[0])

    def test_research_opening_is_isolated_and_uses_the_selected_engine(self):
        info = self.client.conversations_info.return_value["channel"]
        info["purpose"] = {"creator": "U1", "value": "既存の比較を追試する"}
        # 親投稿にすぐ回答されても、挨拶用の一時セッションで会話の累積値を消さない。
        threadstate.update(self.KEY, codex_usage={"session": "conversation"})
        with patch.object(onboarding.model_updates, "defaults_for", return_value=("astra", "medium")):
            self.generation.return_value = ("どの比較を追試しますか？", None, False)
            self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.claude.assert_not_called()
        data, resume, _, profile, _, env = self.generation.call_args.args
        self.assertEqual(json.loads(data)["チャンネルの目的"], "既存の比較を追試する")
        self.assertIsNone(resume)
        self.assertIsNone(profile.request_dir)
        self.assertEqual(profile.name, "onboarding")
        self.assertFalse(profile.work_dir.exists())
        self.assertEqual(threadstate.get(self.KEY)["codex_usage"], {"session": "conversation"})
        self.assertTrue(json.loads((self.folder / "usage.jsonl").read_text())["onboarding"])
        self.assertEqual(set(env), {"AGENT_THREAD"})
        self.assertIn("どの比較を", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_failed_opening_explains_how_to_retry_without_publishing_cli_output(self):
        secret = "ntn_" + "x" * 32
        self.generation.side_effect = FileNotFoundError(secret)
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        greeting = self.client.chat_postMessage.call_args.kwargs
        for part in ("Slack に接続", "管理者にこの投稿を共有", "このスレッド"):
            self.assertIn(part, greeting["text"])
        self.assertNotIn("CLI", greeting["text"])
        help_text = onboarding._connection_help(True, "astra", "unavailable")
        self.assertIn("Codex CLI が見つかりません", help_text)
        self.assertIn("ログイン", help_text)
        self.assertNotIn(secret, str(greeting))
        self.assertNotIn(secret, threadstate.get(self.KEY)["opening"])
        self.assertFalse(json.loads((self.folder / "usage.jsonl").read_text())["success"])
        self.generation.side_effect = None
        with patch.object(self.bot, "post_reply", return_value="200.2"):
            self.bot.on_thread_message({"channel": "C1", "thread_ts": "100.1", "ts": "100.2",
                                        "user": "U1", "text": "次に何を試す？"}, self.client, self.context)
        self.assertEqual(self.generation.call_count, 2)
        self.assertIn("次に何を試す？", self.generation.call_args.args[0])

    def test_failed_turn_and_unpublishable_response_are_distinguished(self):
        info = self.client.conversations_info.return_value["channel"]
        secret = "ntn_" + "x" * 32
        with patch.object(onboarding.model_updates, "defaults_for", return_value=("opus", "medium")):
            for text, failed, expected in [(secret, True, "管理者にこの投稿を共有"),
                                           ("(返答なし)", False, "応答を確認できません"),
                                           (secret, False, "応答がありました"),
                                           ("長" * 241, False, "応答がありました")]:
                with self.subTest(failed=failed, expected=expected):
                    self.claude.return_value = (text, None, failed)
                    message, footer, reply_id = onboarding._opening(self.client, info, self.KEY, False, self.bot.run_turn)
                    self.assertIn(expected, message)
                    self.assertNotIn(text, message)
                    self.assertEqual((footer, reply_id), (None, None))

    def test_do_not_greet_if_channel_became_external_during_generation(self):
        def share(*args):
            self.client.conversations_info.return_value["channel"]["is_ext_shared"] = True
            return "案内", None, False
        self.generation.side_effect = share
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn("opening", threadstate.get(self.KEY))

    def test_invitation_keeps_a_private_purpose_out_of_the_prompt_and_links_usage(self):
        purpose = {"creator": "U1", "value": "ntn_" + "x" * 32}
        self.client.conversations_info.return_value["channel"]["purpose"] = purpose
        self.client.chat_postMessage.side_effect = [{"ts": "100.1"}, {"ts": "100.2"}]
        with patch.object(onboarding.ratings, "register") as register:
            self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        record = json.loads((self.folder / "usage.jsonl").read_text())
        register.assert_called_once_with("C1", "100.1", "100.2", record["reply_id"])
        self.assertNotIn("チャンネルの目的", self.generation.call_args.args[0])
        self.assertEqual(threadstate.get(self.KEY)["opening"], self.opening)
