"""架空の Slack 招待を使い、初回の管理先と研究ごとの作業場を確かめる。"""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

with (patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="U1"),
      patch("dotenv.load_dotenv"), patch("dotenv.dotenv_values", return_value={})):
    from src import config, controls, jobs, onboarding, profiles, registry, sessions, threadstate


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = self.root / "runtime"
        runtime.mkdir()
        self.research = self.root / "research"
        self.enterContext(patch.multiple(
            config, RUNTIME_DIR=runtime, RESEARCH_ROOT=self.research, WORK_DIR=runtime / "workspace",
            ENV_FILE=self.root / "unused", NOTION_TOKENS={},
            THREADS_FILE=runtime / "threads.json", SESSIONS_FILE=runtime / "sessions.json",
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
        review, = controls.store().list("U1", "C1", jobs.REVIEW_JOB)
        self.assertEqual((review["active"], review["cron"]), (1, "0 0 * * *"))
        config.ADMIN_CHANNEL_ID = ""
        onboarding.restore()
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        config.ADMIN_CHANNEL_ID = "C2"
        onboarding.restore()
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C2")
        self.assertEqual(config.ADMIN_USER_IDS, {"U1"})

    def test_first_invitation_does_not_grant_admin_rights(self):
        config.ADMIN_USER_IDS.clear()
        self.join("C1", inviter="U2", subtype="channel_join")
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        self.assertEqual(config.ADMIN_USER_IDS, set())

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

    def test_research_welcome_registers_one_reply_thread_across_replays_and_rejoins(self):
        self.join("C1")
        self.client.chat_postMessage.reset_mock()
        self.join("C2", inviter="U2")
        folder = self.research / "paper-comparison"
        for name in ("AGENTS.md", "CLAUDE.md", "RESEARCH.md", "EXPERIMENTS.md"):
            self.assertTrue((folder / name).read_text().strip())
        self.assertEqual(registry.lookup("C2"), folder)
        self.assertTrue(sessions.is_registered(sessions.thread_key("C2", "100.1")))
        self.assertTrue(threadstate.get("C2:100.1")["research_intro"])
        (folder / "RESEARCH.md").write_text("次の比較条件")
        self.join("C2", inviter="U2", subtype="channel_join")
        config.ADMIN_CHANNEL_ID = ""
        onboarding.restore()
        self.channels["C2"]["name"] = "renamed-study"
        self.join("C2", ts="20.1")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        welcome = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(welcome["channel"], "C2")
        root = self.client.chat_postMessage.call_args_list[0].kwargs
        self.assertIsNone(root.get("thread_ts"))
        self.assertEqual(root["text"], "▶︎オンボーディング")
        self.assertEqual(welcome["thread_ts"], "100.1")
        self.assertIn("<@U2>", welcome["text"])
        self.assertNotIn(str(self.root), welcome["text"])
        self.assertEqual({b["action_id"] for b in root["blocks"][-1]["elements"]},
                         {"setup_guide"})
        profile = profiles.from_info(self.channels["C2"])
        self.assertEqual((profile.name, profile.guard, profile.work_dir), ("research", True, folder))
        self.assertEqual((folder / "RESEARCH.md").read_text(), "次の比較条件")
        self.assertFalse((self.research / "renamed-study").exists())
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")

    def test_private_group_join_with_admin_already_configured(self):
        config.ADMIN_CHANNEL_ID = "C1"
        self.join("G3", inviter="U2", subtype="group_join")
        self.join("G3", inviter="U2")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(registry.lookup("G3"), self.research / "private-study")
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")

    def test_concurrent_invitation_events_share_one_welcome(self):
        config.ADMIN_CHANNEL_ID = "C1"
        with ThreadPoolExecutor(max_workers=2) as workers:
            invites = [workers.submit(self.join, "C2", subtype=subtype) for subtype in (None, "channel_join")]
            for invite in invites:
                invite.result()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertTrue(sessions.is_registered(sessions.thread_key("C2", "100.1")))

    def test_registered_folder_is_withheld_if_channel_sharing_changes(self):
        config.ADMIN_CHANNEL_ID = "C1"
        self.join("C2")
        info = self.channels["C2"]
        self.assertEqual(profiles.from_info(info).work_dir, self.research / info["name"])
        for shared in (True, None):
            with self.subTest(shared=shared):
                self.assertIsNone(profiles.from_info({**info, "is_ext_shared": shared}))

    def test_private_help_and_folder_details_verify_user_and_channel(self):
        config.ADMIN_CHANNEL_ID = "C1"
        self.join("C2")
        self.assertFalse(onboarding.help_menu(self.client, "C2", "U3"))
        self.client.chat_postEphemeral.assert_not_called()
        self.assertTrue(onboarding.help_menu(self.client, "C2", "U2"))
        help_message = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((help_message["user"], help_message["channel"]), ("U2", "C2"))
        choices = {b["action_id"]: b for b in help_message["blocks"][-1]["elements"]}

        def click(action, owner="U2", channel="C2"):
            onboarding.respond(self.client, {"user": {"id": owner}, "channel": {"id": channel},
                                            "actions": [choices[action]]})

        self.client.chat_postEphemeral.reset_mock()
        click("setup_files", owner="U3")
        click("setup_files", channel="G3")
        with patch.dict(self.channels["C2"], is_ext_shared=True):
            click("setup_files")
        self.client.chat_postEphemeral.assert_not_called()
        click("setup_files")
        details = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((details["user"], details["channel"]), ("U2", "C2"))
        self.assertIn(str(registry.lookup("C2")), details["text"])
        with patch.object(onboarding.notion, "menu") as menu:
            click("setup_notion", owner="U3")
            click("setup_notion", channel="G3")
            click("setup_notion")
            menu.assert_called_once_with(self.client, "U2", "C2")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)

    def test_tutorial_is_private_and_available_for_both_roles(self):
        for channel in ("C1", "C2"):
            self.join(channel)
            welcome = self.client.chat_postMessage.call_args_list[-2].kwargs
            button = welcome["blocks"][-1]["elements"][0]
            self.assertEqual(button["text"]["text"], "使い方を見る")
            onboarding.respond(self.client, {"user": {"id": "U1"}, "channel": {"id": channel}, "actions": [button]})
            shown = self.client.chat_postEphemeral.call_args.kwargs
            self.assertEqual((shown["user"], shown["channel"]), ("U1", channel))
            for text in ("メンション不要", "これから", "続きから", "開始", "毎週"):
                self.assertIn(text, shown["text"])
        self.assertEqual(self.client.chat_postMessage.call_count, 4)

    def test_reply_timeout_leaves_tutorial_and_does_not_invent_a_delivered_question(self):
        self.client.chat_postMessage.side_effect = [{"ts": "123.1", "ok": True, "channel": "C1"}, TimeoutError()]
        with self.assertLogs(onboarding.log, "WARNING"):
            self.join("C1")
        self.join("C1")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertIn("setup_guide", str(self.client.chat_postMessage.call_args_list[0]))
        self.assertNotIn("opening", threadstate.get("C1:123.1"))
        self.assertTrue(sessions.is_registered("C1:123.1"))

    def test_ambiguous_welcome_timeout_does_not_repost_or_register_a_guess(self):
        config.ADMIN_CHANNEL_ID = "C1"
        self.client.chat_postMessage.side_effect = TimeoutError()
        with self.assertLogs(onboarding.log, "WARNING"):
            self.join("C2")
        self.join("C2", subtype="channel_join")
        self.client.chat_postMessage.assert_called_once()
        self.assertFalse(sessions.load())
        self.assertTrue(onboarding.help_menu(self.client, "C2", "U1"))
        # Slack からの応答だけが欠けていた場合、実物のボタンを押せば会話を始められる。
        post = self.client.chat_postMessage.call_args.kwargs
        body = {"user": {"id": "U1"}, "channel": {"id": "C2"}, "actions": [post["blocks"][-1]["elements"][0]],
                "message": {"text": post["text"], "ts": "101.2"}}
        onboarding.respond(self.client, body)
        body["message"]["ts"] = "102.3"
        onboarding.respond(self.client, body)
        self.assertEqual(sessions.load(), {"C2:101.2": None})
        self.assertTrue(threadstate.get("C2:101.2")["research_intro"])
        self.client.chat_postMessage.assert_called_once()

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
