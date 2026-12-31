"""架空の Slack 招待を使い、初回の管理先と研究ごとの作業場を確かめる。"""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import yaml

from bot_case import BotTestCase, config
from src import controls, jobs, onboarding, profiles, registry, sessions, threadstate


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = self.root / "runtime"
        runtime.mkdir()
        self.research = self.root / "research"
        self.enterContext(patch.multiple(
            config, RUNTIME_DIR=runtime, RESEARCH_ROOT=self.research, WORK_DIR=runtime / "workspace",
            ENV_FILE=self.root / "unused", NOTION_TOKENS={},
            THREADS_FILE=runtime / "threads.sqlite3", SESSIONS_FILE=runtime / "sessions.json",
            CHANNELS_FILE=self.root / "channels.toml", ADMIN_CHANNEL_ID="",
            ADMIN_USER_IDS={"U1"}, ALLOWED_USER_IDS={"U1", "U2"},
        ))
        self.enterContext(patch.object(threadstate, "THREADS_FILE", config.THREADS_FILE))
        self.enterContext(patch.object(sessions, "SESSIONS_FILE", config.SESSIONS_FILE))
        self.enterContext(patch.multiple(profiles, CHANNELS_FILE=config.CHANNELS_FILE, WORK_DIR=config.WORK_DIR))
        self.channels = {
            "C1": self.info("C1", "lab-management"),
            "C2": self.info("C2", "paper-comparison"),
            "G3": self.info("G3", "private-study", private=True),
        }
        self.client = Mock(spec=["conversations_info", "chat_postMessage", "chat_postEphemeral"])
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.channels[channel].copy()}
        self.client.chat_postMessage.side_effect = lambda **kw: {
            "ok": True, "channel": kw["channel"], "ts": f"100.{self.client.chat_postMessage.call_count}",
        }

    @staticmethod
    def info(channel, name, private=False):
        return {"id": channel, "name": name, "is_member": True, "is_archived": False,
                "is_private": private, "is_ext_shared": False, "is_channel": True}

    def join(self, channel, *, inviter="U1", user="UBOT", subtype=None, ts="10.1"):
        event = {"type": "member_joined_channel", "channel": channel, "user": user, "event_ts": ts}
        if inviter is not None:
            event["inviter"] = inviter
        if subtype:
            event.update(type="message", subtype=subtype, ts=ts)
        onboarding.joined(self.client, event, "UBOT")

    def guide(self, channel, owner):
        self.assertTrue(onboarding.help_menu(self.client, channel, owner))
        menu = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((menu["user"], menu["channel"]), (owner, channel))
        self.assertEqual(menu["text"].count("@Research Agent"), 1)
        self.assertFalse(any(b.get("elements") for b in menu["blocks"]))
        root = self.client.chat_postMessage.call_args_list[0].kwargs
        self.client.chat_postEphemeral.reset_mock()
        onboarding.respond(self.client, {"user": {"id": owner}, "channel": {"id": channel},
                                         "actions": root["blocks"][-1]["elements"],
                                         "message": {"text": root["text"], "ts": "100.1"}})
        self.client.chat_postEphemeral.assert_called_once_with(**menu)
        return menu["text"]

    def test_first_admin_invite_survives_restart_but_explicit_setting_wins(self):
        self.join("C1", inviter="U2")
        self.assertEqual(config.ADMIN_CHANNEL_ID, "")
        self.join("C1")
        self.join("C1", subtype="channel_join")
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        self.assertIsNone(registry.lookup("C1"))
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        welcome = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(self.client.chat_postMessage.call_args_list[0].kwargs["text"], "▶︎オンボーディング")
        self.assertIn("管理チャンネル", welcome["text"])
        self.assertEqual(welcome["thread_ts"], "100.1")
        self.assertTrue(sessions.is_registered("C1:100.1"))
        self.assertTrue(threadstate.get("C1:100.1")["admin_intro"])
        root = self.client.chat_postMessage.call_args_list[0].kwargs
        self.assertEqual([b["action_id"] for b in root["blocks"][-1]["elements"]], ["setup_guide"])
        self.assertIn("毎晩0時", str(root["blocks"]))
        self.assertNotIn("週報", str(root["blocks"]))
        text = self.guide("C1", "U1")
        self.assertIn("改善案", text)
        review, = controls.store().list("U1", "C1", jobs.REVIEW_JOB)
        self.assertEqual((review["active"], review["cron"]), (1, "0 0 * * *"))
        config.ADMIN_CHANNEL_ID = ""
        onboarding.restore()
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        config.ADMIN_CHANNEL_ID = "C2"
        onboarding.restore()
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C2")
        self.assertEqual(config.ADMIN_USER_IDS, {"U1"})

    def test_researcher_invited_before_admin_gets_one_private_hint_and_can_resume(self):
        self.join("C2", inviter="U2")
        self.join("C2", inviter="U2", subtype="channel_join")
        hint = self.client.chat_postEphemeral
        hint.assert_called_once_with(user="U2", channel="C2", text=onboarding.WAIT_FOR_ADMIN)
        self.assertTrue(onboarding.help_menu(self.client, "C2", "U2"))
        self.assertEqual(hint.call_args.kwargs["text"], onboarding.WAIT_FOR_ADMIN)
        self.client.chat_postMessage.assert_not_called()
        self.assertIsNone(registry.lookup("C2"))
        self.join("C1")
        self.assertTrue(onboarding.help_menu(self.client, "C2", "U2"))
        button, = hint.call_args.kwargs["blocks"][-1]["elements"]
        onboarding.respond(self.client, {"user": {"id": "U2"}, "channel": {"id": "C2"}, "actions": [button]})
        self.assertEqual(registry.lookup("C2"), self.research / "paper-comparison")
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        self.assertEqual(len(controls.store().list("U2", "C2")), 1)

    def test_unverified_invites_cannot_select_an_admin_or_create_research(self):
        for admin in ("", "C1"):
            config.ADMIN_CHANNEL_ID = admin
            for change in ({"user": "U2"}, {"inviter": "U3"}, {"inviter": None}):
                with self.subTest(admin=admin, change=change):
                    self.join("C2", **change)
                    self.assertEqual(config.ADMIN_CHANNEL_ID, admin)
                    self.assertIsNone(registry.lookup("C2"))
            for change in ({"is_ext_shared": True}, {"is_ext_shared": None}, {"is_member": False},
                           {"is_archived": True}, {"id": "C1"}):
                with self.subTest(admin=admin, change=change), patch.dict(self.channels["C2"], change):
                    self.join("C2")
                    self.assertEqual(config.ADMIN_CHANNEL_ID, admin)
                    self.assertIsNone(registry.lookup("C2"))
        self.client.chat_postMessage.assert_not_called()
        self.client.chat_postEphemeral.assert_not_called()

    def test_concurrent_invitation_events_share_one_welcome(self):
        config.ADMIN_CHANNEL_ID = "C1"
        with patch.object(config, "SCHEDULE_TIMEZONE", "Europe/London"), ThreadPoolExecutor(max_workers=2) as workers:
            invites = [workers.submit(self.join, "C2", subtype=subtype) for subtype in (None, "channel_join")]
            for invite in invites:
                invite.result()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        root = self.client.chat_postMessage.call_args_list[0].kwargs
        for part in ("参加者に見えます", "Europe/London", "毎晩0時", "週報を止めて", "料金"):
            self.assertIn(part, str(root["blocks"]))
        self.assertTrue(sessions.is_registered(sessions.thread_key("C2", "100.1")))
        weekly, = controls.store().list("U1", "C2", "any")
        self.assertEqual((weekly["model"], weekly["effort"]), (None, None))
        self.assertEqual((weekly["id"], weekly["cron"], weekly["timezone"]),
                         (jobs.weekly_id("C2"), "0 19 * * 5", "Europe/London"))

    def test_private_help_and_folder_details_verify_user_and_channel(self):
        config.ADMIN_CHANNEL_ID = "C1"
        self.join("C2")
        self.assertFalse(onboarding.help_menu(self.client, "C2", "U3"))
        self.client.chat_postEphemeral.assert_not_called()
        with patch.dict(self.channels["C2"], is_ext_shared=True):
            self.assertFalse(onboarding.help_menu(self.client, "C2", "U2"))
        self.client.chat_postEphemeral.assert_not_called()
        text = self.guide("C2", "U2")
        self.assertIn(f"研究フォルダ\n{registry.lookup('C2')}", text)
        self.assertIn("AGENTS.md", text)
        self.assertIn("実験ノートに自動記録", text)
        profiles.CHANNELS_FILE.with_suffix(".local.toml").write_text('C2 = { experiments = false }\n')
        with patch.dict(self.channels["C2"], name="renamed"):
            text = self.guide("C2", "U2")
            self.assertIn("論文", text)
            self.assertIn(str(registry.lookup("C2")), text)
            self.assertNotIn("自動記録", text)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)

    def test_ambiguous_welcome_timeout_does_not_repost_or_register_a_guess(self):
        config.ADMIN_CHANNEL_ID = "C1"
        self.client.chat_postMessage.side_effect = TimeoutError()
        with self.assertLogs(onboarding.log, "WARNING"):
            self.join("C2")
        self.join("C2", inviter="U2", subtype="channel_join")
        self.client.chat_postMessage.assert_called_once()
        self.assertFalse(sessions.load())
        store = controls.store()
        weekly, = store.list("U1", "C2", "any")
        self.assertEqual(weekly["id"], jobs.weekly_id("C2"))
        self.assertTrue(onboarding.help_menu(self.client, "C2", "U1"))
        # Slack からの応答だけが欠けていた場合、実物のボタンを押せば会話を始められる。
        post = self.client.chat_postMessage.call_args.kwargs
        body = {"user": {"id": "U2"}, "channel": {"id": "C2"}, "actions": [post["blocks"][-1]["elements"][0]],
                "message": {"text": post["text"], "ts": "101.2"}}
        onboarding.respond(self.client, body)
        body["message"]["ts"] = "102.3"
        onboarding.respond(self.client, body)
        self.assertEqual(sessions.load(), {"C2:101.2": None})
        self.assertTrue(threadstate.get("C2:101.2")["research_intro"])
        self.assertEqual(threadstate.review_targets()["C2"]["owner"], "U1")
        onboarding.weekly_report.sync(self.client, store)
        self.assertEqual(store.list("U1", "C2", "any"), [weekly])
        self.assertFalse(store.list("U2", "C2", "any"))
        self.client.chat_postMessage.assert_called_once()

    def test_weekly_retry_retains_first_inviter_and_workspace_after_other_members_join_and_talk(self):
        config.ADMIN_CHANNEL_ID = "C1"
        with (patch.object(controls, "store", side_effect=OSError()),
              patch.object(self.client, "chat_postMessage", side_effect=ConnectionRefusedError()),
              self.assertLogs(onboarding.log, "WARNING")):
            self.join("C2", inviter="U1")
        self.join("C2", inviter="U2")
        store = controls.store()
        scope = controls.scope(profiles.current(self.client, "C2"))
        with patch.object(controls, "scope", return_value="other"):
            onboarding.research_review.track("C2", "U2", "other", "100.1")
            onboarding.weekly_report.sync(self.client, store)
        self.assertFalse(store.weekly_defaults())
        onboarding.research_review.track("C2", "U2", scope, "100.2")
        onboarding.weekly_report.sync(self.client, store)
        weekly, = store.list("U1", "C2", "any")
        self.assertEqual((weekly["id"], weekly["scope"]), (jobs.weekly_id("C2"), scope))
        self.assertFalse(store.list("U2", "C2", "any"))
        self.assertEqual(threadstate.review_targets()["C2"]["owner"], "U2")

    def test_unregistered_existing_folder_cannot_fall_back_to_shared_workspace(self):
        config.ADMIN_CHANNEL_ID = "C1"
        folder = self.research / "paper-comparison"
        folder.mkdir(parents=True)
        with self.assertLogs(onboarding.log, "WARNING"):
            self.join("C2", inviter="U2")
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(self.client.chat_postEphemeral.call_args.kwargs["user"], "U2")
        self.assertIsNone(profiles.from_info(self.channels["C2"]))
        self.assertFalse(list(folder.iterdir()))

    def test_explicit_channel_configuration_keeps_the_existing_research_folder(self):
        config.ADMIN_CHANNEL_ID = "C1"
        folder = self.root / "existing"
        folder.mkdir()
        notes = folder / "AGENTS.md"
        notes.write_text("既存の研究方針")
        profiles.CHANNELS_FILE.with_suffix(".local.toml").write_text(
            f'[paper-comparison]\nprofile = "research"\nwork_dir = "{folder}"\n'
        )
        self.join("C2")
        self.assertEqual(profiles.from_info(self.channels["C2"]).work_dir, folder)
        self.assertFalse((self.research / "paper-comparison").exists())
        self.assertEqual(notes.read_text(), "既存の研究方針")

    def test_missing_invite_event_can_be_recovered_without_applying_a_stale_role(self):
        def show(channel):
            self.assertTrue(onboarding.help_menu(self.client, channel, "U1"))
            button = self.client.chat_postEphemeral.call_args.kwargs["blocks"][-1]["elements"][0]
            return {"user": {"id": "U1"}, "channel": {"id": channel}, "actions": [button]}

        first, other = show("C1"), show("C2")
        self.assertEqual(first["actions"][0]["action_id"], "setup_admin")
        onboarding.respond(self.client, first)
        onboarding.respond(self.client, other)
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        self.assertIsNone(registry.lookup("C2"))
        new = show("C2")
        self.assertEqual(new["actions"][0]["action_id"], "setup_research")
        onboarding.respond(self.client, new)
        self.assertEqual(registry.lookup("C2"), self.research / "paper-comparison")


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

    def test_invitation_creates_one_isolated_research_opening(self):
        self.client.conversations_info.return_value["channel"]["purpose"] = {"creator": "U1", "value": "比較を追試"}
        threadstate.update(self.KEY, codex_usage={"session": "conversation"})
        info = {"channel": "C1", "user": "UBOT", "inviter": "U1"}
        self.bot.on_thread_message({**info, "subtype": "channel_join", "ts": "99.9"}, self.client, self.context)
        self.bot.on_join({**info, "type": "member_joined_channel"}, self.client, self.context)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.generation.assert_called_once()
        self.claude.assert_not_called()
        data, resume, model_id, profile, _, env = self.generation.call_args.args
        self.assertEqual((model_id, profile.effort), (config.MODELS["sol"]["id"], "medium"))
        self.assertEqual(json.loads(data)["チャンネルの目的"], "比較を追試")
        self.assertEqual((resume, profile.request_dir, profile.name), (None, None, "onboarding"))
        self.assertFalse(profile.work_dir.exists())
        self.assertEqual(set(env), {"AGENT_THREAD"})
        self.assertEqual(threadstate.get(self.KEY)["codex_usage"], {"session": "conversation"})
        self.assertEqual(self.client.chat_postMessage.call_args_list[0].kwargs["text"], "▶︎オンボーディング")
        greeting = self.client.chat_postMessage.call_args.kwargs
        self.assertIn(self.opening, greeting["text"])
        self.assertEqual(greeting["thread_ts"], "100.1")
        self.assertEqual([b["type"] for b in greeting["blocks"]], ["section", "section"])
        self.assertTrue(threadstate.get(self.KEY)["research_intro"])

    def test_research_reply_continues_across_models_without_mention(self):
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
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
                    message, reply_id = onboarding._opening(self.client, info, self.KEY, False, self.bot.run_turn)
                    self.assertIn(expected, message)
                    self.assertNotIn(text, message)
                    self.assertIsNone(reply_id)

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
        with patch.object(onboarding.reply_records, "register") as register:
            self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)
        record = json.loads((self.folder / "usage.jsonl").read_text())
        self.assertTrue(record["onboarding"])
        register.assert_called_once_with("C1", "100.1", "100.2", record["reply_id"])
        self.assertNotIn("チャンネルの目的", self.generation.call_args.args[0])
        self.assertEqual(threadstate.get(self.KEY)["opening"], self.opening)
