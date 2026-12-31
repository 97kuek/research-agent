"""架空の Slack 招待を使い、初回の管理先と研究ごとの作業場を確かめる。"""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from bot_case import config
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

    def guide(self, channel, owner):
        self.assertTrue(onboarding.help_menu(self.client, channel, owner))
        menu = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((menu["user"], menu["channel"]), (owner, channel))
        self.assertEqual(menu["text"].count("@Research Agent"), 1)
        buttons = {b["action_id"]: b for b in menu["blocks"][-1]["elements"]}
        self.assertNotIn("setup_guide", buttons)
        root = self.client.chat_postMessage.call_args_list[0].kwargs
        self.client.chat_postEphemeral.reset_mock()
        onboarding.respond(self.client, {"user": {"id": owner}, "channel": {"id": channel},
                                         "actions": root["blocks"][-1]["elements"],
                                         "message": {"text": root["text"], "ts": "100.1"}})
        self.client.chat_postEphemeral.assert_called_once_with(**menu)
        return menu["text"], buttons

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
        text, buttons = self.guide("C1", "U1")
        self.assertIn("改善案", text)
        self.assertEqual(set(buttons), {"setup_notion"})
        review, = controls.store().list("U1", "C1", jobs.REVIEW_JOB)
        self.assertEqual((review["active"], review["cron"]), (1, "0 0 * * *"))
        config.ADMIN_CHANNEL_ID = ""
        onboarding.restore()
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        config.ADMIN_CHANNEL_ID = "C2"
        onboarding.restore()
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C2")
        self.assertEqual(config.ADMIN_USER_IDS, {"U1"})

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

    def test_concurrent_invitation_events_share_one_welcome(self):
        config.ADMIN_CHANNEL_ID = "C1"
        with patch("shutil.which", return_value="/fake/claude"), ThreadPoolExecutor(max_workers=2) as workers:
            invites = [workers.submit(self.join, "C2", subtype=subtype) for subtype in (None, "channel_join")]
            for invite in invites:
                invite.result()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertTrue(sessions.is_registered(sessions.thread_key("C2", "100.1")))
        weekly, = controls.store().list("U1", "C2", "any")
        self.assertEqual((weekly["model"], weekly["effort"]), ("opus", "medium"))
        self.assertEqual((weekly["id"], weekly["cron"], weekly["timezone"]),
                         (jobs.weekly_id("C2"), "0 19 * * 5", "Asia/Tokyo"))

    def test_private_help_and_folder_details_verify_user_and_channel(self):
        config.ADMIN_CHANNEL_ID = "C1"
        self.join("C2")
        self.assertFalse(onboarding.help_menu(self.client, "C2", "U3"))
        self.client.chat_postEphemeral.assert_not_called()
        text, choices = self.guide("C2", "U2")
        self.assertIn("実験", text)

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
        self.assertIn(f"研究フォルダ\n{registry.lookup('C2')}", details["text"])
        self.assertIn("AGENTS.md", details["text"])
        self.assertNotIn("RESEARCH.md", details["text"])
        profiles.CHANNELS_FILE.with_suffix(".local.toml").write_text('C2 = { experiments = false }\n')
        with patch.dict(self.channels["C2"], name="renamed"):
            self.assertIn("論文", self.guide("C2", "U2")[0])
            click("setup_files")
            details = self.client.chat_postEphemeral.call_args.kwargs
            self.assertIn(str(registry.lookup("C2")), details["text"])
            self.assertNotIn("自動記録", details["text"])
        with patch.object(onboarding.notion, "menu") as menu:
            click("setup_notion", owner="U3")
            click("setup_notion", channel="G3")
            click("setup_notion")
            menu.assert_called_once_with(self.client, "U2", "C2")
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
