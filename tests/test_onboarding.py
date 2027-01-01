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
            THREADS_FILE=runtime / "threads.sqlite3",
            CHANNELS_FILE=self.root / "channels.toml", ADMIN_CHANNEL_ID="",
            ADMIN_USER_IDS={"U1"}, ALLOWED_USER_IDS={"U1", "U2"},
        ))
        self.enterContext(patch.object(threadstate, "THREADS_FILE", config.THREADS_FILE))
        self.enterContext(patch.multiple(profiles, CHANNELS_FILE=config.CHANNELS_FILE, WORK_DIR=config.WORK_DIR))
        self.enterContext(patch.object(onboarding.isolated, "run_once", side_effect=lambda prompt, *_:
                                     (f'ここが{json.loads(prompt)["用途"]}チャンネルです。', None, False)))
        self.channels = {
            "C1": self.info("C1", "lab-management"),
            "C2": self.info("C2", "paper-comparison"),
            "G3": self.info("G3", "private-study", private=True),
        }
        self.client = Mock(spec=["conversations_info", "chat_postMessage", "chat_postEphemeral", "chat_update"])
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.channels[channel].copy()}
        self.client.chat_postMessage.side_effect = lambda **kw: {
            "ok": True, "channel": kw["channel"], "ts": f"100.{self.client.chat_postMessage.call_count}",
        }
        self.client.chat_update.side_effect = lambda **kw: {"channel": kw["channel"], "ts": kw["ts"]}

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
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], onboarding.WAIT_FOR_ADMIN)
        self.client.chat_postMessage.reset_mock()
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
        self.assertNotIn("actions", [b["type"] for b in root["blocks"]])
        self.assertIn("毎晩0時", str(root["blocks"]))
        self.assertIn("全研究の合計", str(root["blocks"]))
        review, = (job for job in controls.store().list("U1", "C1", jobs.REVIEW_JOB) if job["id"] == jobs.REVIEW_JOB)
        self.assertEqual((review["active"], review["cron"]), (1, "0 0 * * *"))
        weekly, = controls.store().list("U1", "C1")
        self.assertEqual((weekly["model"], weekly["effort"]), (None, None))
        self.assertEqual((weekly["id"], weekly["cron"], weekly["timezone"]),
                         (jobs.weekly_id("C1"), "0 19 * * 5", config.SCHEDULE_TIMEZONE))
        config.ADMIN_CHANNEL_ID = ""
        onboarding.restore()
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        config.ADMIN_CHANNEL_ID = "C2"
        onboarding.restore()
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C2")
        self.assertEqual(config.ADMIN_USER_IDS, {"U1"})

    def setup_card(self, channel, owner="U1", thread="10.1"):
        onboarding.offer_setup(self.client, channel, owner, thread=thread)
        post = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((post["thread_ts"], post["channel"]), (thread, channel))
        button, = post["blocks"][-1]["elements"]
        return {"user": {"id": owner}, "channel": {"id": channel}, "actions": [button],
                "message": {"thread_ts": thread, "ts": f"100.{self.client.chat_postMessage.call_count}"}}

    def test_admin_welcome_survives_weekly_outage_until_scheduled_sync(self):
        with patch.object(onboarding.weekly_report, "register", side_effect=OSError()), self.assertLogs(onboarding.log):
            self.join("C1")
        self.assertTrue(sessions.is_registered("C1:100.1"))
        store = controls.store()
        self.assertFalse(store.list("U1", "C1"))
        onboarding.weekly_report.sync(self.client, store)
        weekly, = store.list("U1", "C1")
        self.assertTrue(jobs.is_weekly(weekly))

    def assert_research_inviter(self, inviter):
        store = controls.store()
        scope = controls.scope(profiles.current(self.client, "C2"))
        self.assertEqual(store.weekly_owner("C2", scope), inviter)
        for owner in ("U1", "U2"):
            self.assertFalse(store.list(owner, "C2"))

    def test_research_inviter_keeps_manual_report_when_a_peer_completes_setup(self):
        self.join("C2", inviter="U2")
        self.join("C2", inviter="U2", subtype="channel_join")
        hint = self.client.chat_postMessage
        hint.assert_called_once()
        self.assertEqual(hint.call_args.kwargs["text"], onboarding.WAIT_FOR_ADMIN)
        onboarding.offer_setup(self.client, "C2", "U2", thread="10.1")
        self.assertEqual(hint.call_args.kwargs["text"], onboarding.WAIT_FOR_ADMIN)
        self.assertEqual(hint.call_args.kwargs["thread_ts"], "10.1")
        self.client.chat_postEphemeral.assert_not_called()
        self.assertIsNone(registry.lookup("C2"))
        self.join("C1")
        card = self.setup_card("C2")
        other = self.setup_card("C2", thread="10.2")
        for change in (dict(user={"id": "U2"}), dict(message={"thread_ts": "10.1", "ts": "50.2"}),
                       dict(actions=[dict(card["actions"][0], value="C2")]), dict(channel={"id": "G3"})):
            onboarding.respond(self.client, card | change)
            self.assertIsNone(registry.lookup("C2"))
        onboarding.respond(self.client, card)
        onboarding.respond(self.client, card)
        updates = [call.kwargs for call in self.client.chat_update.call_args_list]
        self.assertCountEqual([post["ts"] for post in updates], [card["message"]["ts"], other["message"]["ts"]])
        for completed in updates:
            self.assertEqual(completed["channel"], "C2")
            self.assertIn("研究を始められます", completed["text"])
            self.assertNotIn("actions", [block["type"] for block in completed["blocks"]])
        self.assertEqual(registry.lookup("C2"), self.research / "paper-comparison")
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        posts = self.client.chat_postMessage.call_count
        onboarding.respond(self.client, other)
        self.assertEqual(self.client.chat_update.call_count, 2)
        self.assertEqual(self.client.chat_postMessage.call_count, posts)
        self.assert_research_inviter("U2")
        scope = controls.scope(profiles.current(self.client, "C2"))
        self.assertTrue(onboarding.weekly_report.on_demand(controls.store(), "U2", "C2", scope))
        with self.assertRaises(ValueError):
            onboarding.weekly_report.on_demand(controls.store(), "U1", "C2", scope)

    def test_setup_card_survives_channel_and_profile_outages_then_retries_only_the_display(self):
        card = self.setup_card("C1")
        with patch.object(self.client, "conversations_info", side_effect=TimeoutError()), self.assertLogs(onboarding.log):
            onboarding.respond(self.client, card)
        with patch.object(profiles, "from_info", side_effect=OSError()), self.assertLogs(onboarding.log):
            onboarding.respond(self.client, card)
        self.assertEqual(config.ADMIN_CHANNEL_ID, "")
        self.client.chat_update.assert_not_called()
        with patch.object(self.client, "chat_update", side_effect=TimeoutError()), self.assertLogs(controls.log):
            onboarding.respond(self.client, card)
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        count = self.client.chat_postMessage.call_count
        onboarding.respond(self.client, card)
        self.assertEqual(self.client.chat_postMessage.call_count, count)
        self.client.chat_update.assert_called_once()
        completed = self.client.chat_update.call_args.kwargs
        self.assertIn("管理チャンネルに設定しました", completed["text"])
        self.assertNotIn("actions", [b["type"] for b in completed["blocks"]])

    def test_old_inviter_record_is_respected_even_if_access_was_revoked(self):
        threadstate.update("C2:setup", notified="U2")
        self.join("C1")
        with patch.object(config, "ALLOWED_USER_IDS", {"U1"}):
            onboarding.respond(self.client, self.setup_card("C2"))
            store = controls.store()
            onboarding.weekly_report.sync(self.client, store)
            self.assertFalse(store.list("U2", "C2"))
            self.assertFalse(store.list("U1", "C2"))
        onboarding.weekly_report.sync(self.client, store)
        self.assert_research_inviter("U2")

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
        self.assertNotIn("actions", [b["type"] for b in root["blocks"]])
        for part in ("参加者に見えます", "Europe/London", "毎晩0時", "料金"):
            self.assertIn(part, str(root["blocks"]))
        self.assertNotIn("週報", str(root["blocks"]))
        self.assertTrue(sessions.is_registered(sessions.thread_key("C2", "100.1")))
        self.assert_research_inviter("U1")

    def test_setup_is_only_offered_to_an_allowed_member_in_an_unconfigured_internal_channel(self):
        config.ADMIN_CHANNEL_ID = "C1"
        onboarding.offer_setup(self.client, "C2", "U3", thread="10.1")
        with patch.dict(self.channels["C2"], is_ext_shared=True):
            onboarding.offer_setup(self.client, "C2", "U2", thread="10.1")
        self.client.chat_postMessage.assert_not_called()
        self.join("C2")
        with patch.dict(self.channels["C2"], name="renamed"):
            onboarding.offer_setup(self.client, "C2", "U2", thread="10.1")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.client.chat_postEphemeral.assert_not_called()

    def test_ambiguous_welcome_timeout_does_not_repost_or_register_a_guess(self):
        config.ADMIN_CHANNEL_ID = "C1"
        self.client.chat_postMessage.side_effect = TimeoutError()
        with self.assertLogs(onboarding.log, "WARNING"):
            self.join("C2")
        self.join("C2", inviter="U2", subtype="channel_join")
        self.client.chat_postMessage.assert_called_once()
        self.assertFalse(sessions.is_registered("C2:100.1"))
        store = controls.store()
        onboarding.offer_setup(self.client, "C2", "U2", thread="10.1")
        self.client.chat_postEphemeral.assert_not_called()
        self.assertFalse(sessions.is_registered("C2:100.1"))
        self.assertEqual(threadstate.review_targets()["C2"]["owner"], "U1")
        onboarding.weekly_report.sync(self.client, store)
        self.assert_research_inviter("U1")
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
        onboarding.research_review.track("C2", "U2", scope, "100.2")
        onboarding.weekly_report.sync(self.client, store)
        self.assert_research_inviter("U1")
        self.assertEqual(threadstate.review_targets()["C2"]["owner"], "U2")

    def test_unregistered_existing_folder_cannot_fall_back_to_shared_workspace(self):
        config.ADMIN_CHANNEL_ID = "C1"
        folder = self.research / "paper-comparison"
        folder.mkdir(parents=True)
        with self.assertLogs(onboarding.log, "WARNING"):
            self.join("C2", inviter="U2")
        self.client.chat_postMessage.assert_called_once()
        self.assertIn("研究フォルダを作成できません", self.client.chat_postMessage.call_args.kwargs["text"])
        self.assertNotIn(str(folder), str(self.client.chat_postMessage.call_args))
        self.assertIsNone(profiles.from_info(self.channels["C2"]))
        self.assertFalse(list(folder.iterdir()))
        profiles.CHANNELS_FILE.with_suffix(".local.toml").write_text(
            f'[paper-comparison]\nprofile = "research"\nwork_dir = "{folder}"\n'
        )
        onboarding.offer_setup(self.client, "C2", "U1", thread="10.2")
        self.join("C2", inviter="U1")
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        self.assertEqual(threadstate.review_targets()["C2"]["owner"], "U2")
        self.assert_research_inviter("U2")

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
        first, other = self.setup_card("C1"), self.setup_card("C2")
        self.assertEqual(first["actions"][0]["action_id"], "setup_admin")
        onboarding.respond(self.client, first)
        onboarding.respond(self.client, other)
        self.assertEqual(config.ADMIN_CHANNEL_ID, "C1")
        self.assertIsNone(registry.lookup("C2"))
        new_button, = self.client.chat_update.call_args.kwargs["blocks"][-1]["elements"]
        new = dict(other, actions=[new_button])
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
        self.enterContext(patch.multiple(self.bot, StatusReporter=MagicMock()))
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
        self.enterContext(patch.object(onboarding.isolated.codex, "run_codex", self.generation))
        self.enterContext(patch.object(onboarding.isolated.claude, "run_claude", self.claude))

    def invite(self):
        self.bot.on_join({"channel": "C1", "user": "UBOT", "inviter": "U1"}, self.client, self.context)

    def reply(self, suffix, text):
        event = {"channel": "C1", "thread_ts": "100.1", "ts": f"100.{suffix}", "user": "U1", "text": text}
        with patch.object(self.bot.slack_delivery, "post_reply", return_value=f"200.{suffix}"):
            self.bot.on_thread_message(event, self.client, self.context)

    def test_bolt_passes_own_joins_but_filters_own_replies(self):
        manifest = yaml.safe_load((config.CONFIG_DIR / "slack-manifest.yaml").read_text())
        # 導入ガイドから作成したアプリでも、手動設定と同じイベントと権限を使う。
        self.assertIn("](docs/setup.md)", (config.ROOT_DIR / "README.md").read_text())
        guide = (config.ROOT_DIR / "docs/setup.md").read_text()
        link = guide.split("[slack-app]: ", 1)[1].splitlines()[0]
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
        self.assertTrue(profile.transient)
        self.assertFalse(profile.work_dir.exists())
        self.assertEqual(set(env), {"AGENT_THREAD"})
        self.assertEqual(threadstate.get(self.KEY)["codex_usage"], {"session": "conversation"})
        self.assertEqual(self.client.chat_postMessage.call_args_list[0].kwargs["text"], "▶︎オンボーディング")
        greeting = self.client.chat_postMessage.call_args.kwargs
        self.assertIn(self.opening, greeting["text"])
        self.assertEqual(greeting["thread_ts"], "100.1")
        self.assertEqual([b["type"] for b in greeting["blocks"]], ["section", "section", "context"])
        self.assertIn("Sol 6.2 (medium) / トークン数未取得", greeting["blocks"][-1]["elements"][0]["text"])
        self.assertNotIn("tokens", greeting["text"])
        self.assertTrue(threadstate.get(self.KEY)["research_intro"])

    def test_delayed_invitation_runs_first_request_once_in_the_new_research_folder(self):
        event = {"channel": "C1", "user": "U1", "text": "<@UBOT> Opus high この研究で何を試せばいい？"}
        with patch.multiple(config, ADMIN_CHANNEL_ID="", ADMIN_USER_IDS={"U9"}):
            # 参加イベントを受け取れず、最初のメンションだけ届いた場合。
            self.bot.on_mention(dict(event, text="<@UBOT>", ts="110.0"), self.client, self.context)
            self.bot.on_mention(dict(event, ts="110.1"), self.client, self.context)
            self.assertIsNone(profiles.current(self.client, "C1"))
            self.assertIsNone(registry.lookup("C1"))
            self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], onboarding.WAIT_FOR_ADMIN)
            self.claude.assert_not_called()
        with patch.object(self.bot.slack_delivery, "post_reply", return_value="110.3") as reply:
            self.bot.on_mention(dict(event, ts="110.2"), self.client, self.context)
        self.assertEqual(reply.call_count, 2)
        self.assertTrue(all(call.args[1:3] == ("C1", "110.2") for call in reply.call_args_list))
        self.generation.assert_not_called()
        self.claude.assert_called_once()
        prompt, _, model_id, profile, *_ = self.claude.call_args.args
        self.assertIn("この研究で何を試せばいい？", prompt)
        self.assertEqual((model_id, profile.effort), (config.MODELS["opus"]["id"], "high"))
        self.assertEqual(profile.work_dir, self.folder / "research" / "paper-review")
        self.assertEqual(profile.work_dir, registry.lookup("C1"))
        with patch.object(onboarding, "_start", side_effect=AssertionError("already configured")):
            self.assertTrue(onboarding.ready_for_request(self.client, "C1", "U1", "110.2"))

    def test_configured_channels_skip_empty_mentions_and_reply_to_questions_normally(self):
        self.invite()
        self.client.reset_mock()
        self.generation.reset_mock()
        for channel in ("C1", "C9"):
            self.bot.on_mention({"channel": channel, "ts": "110.1", "user": "U1", "text": "<@UBOT>"},
                                self.client, self.context)
            self.assertFalse(sessions.is_registered(f"{channel}:110.1"))
        self.client.chat_postMessage.assert_not_called()
        self.client.chat_postEphemeral.assert_not_called()
        self.generation.assert_not_called()
        with patch.object(self.bot.slack_delivery, "post_reply", return_value="110.3") as reply:
            self.bot.on_mention({"channel": "C1", "ts": "110.2", "user": "U1", "text": "<@UBOT> 何ができる？"},
                                self.client, self.context)
        self.assertIn("何ができる？", self.generation.call_args.args[0])
        self.assertTrue(sessions.is_registered("C1:110.2"))
        reply.assert_called_once()
        self.client.chat_postEphemeral.assert_not_called()

    def test_research_reply_continues_across_models_without_mention(self):
        self.invite()
        self.claude.return_value = ("比較する検索条件は？", None, False)
        threadstate.update(self.KEY, model="sonnet")
        self.reply(2, "検索の精度を比べたい")
        self.assertIn("初回案内", self.claude.call_args.args[0])
        self.assertIn(self.opening, self.claude.call_args.args[0])

        threadstate.update(self.KEY, model="astra")
        self.reply(3, "上位5件と10件で比べたい")
        prompt = self.generation.call_args.args[0]
        self.assertNotIn("初回案内", prompt)
        self.assertNotIn(self.opening, prompt)
        self.assertIn("比較する検索条件は？", prompt)
        for run in (self.claude, self.generation):
            self.assertEqual(run.call_args.args[3].work_dir, self.folder / "research" / "paper-review")

    def test_first_admin_invite_gets_a_tutorial_and_model_reply_without_mention(self):
        config.ADMIN_CHANNEL_ID = ""
        self.generation.return_value = ("管理チャンネルです。何を試しますか？", None, False)
        self.invite()
        self.assertEqual(json.loads(self.generation.call_args.args[0])["用途"], "管理")
        self.assertEqual(self.generation.call_args.args[2], config.MODELS["astra"]["id"])
        self.assertEqual(self.generation.call_args.args[3].effort, "medium")
        self.assertTrue(sessions.is_registered(self.KEY))
        self.generation.return_value = ("まず", None, False)
        self.reply(3, "何ができる？")
        self.assertIn("初回案内", self.generation.call_args.args[0])
        self.assertIn("何を試しますか？", self.generation.call_args.args[0])

    def test_failed_opening_explains_how_to_retry_without_publishing_cli_output(self):
        secret = "ntn_" + "x" * 32
        self.generation.side_effect = FileNotFoundError(secret)
        self.invite()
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
        self.reply(2, "次に何を試す？")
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
                    message, usage = onboarding._opening(info, self.KEY, False, profiles.from_info(info), False)
                    self.assertIn(expected, message)
                    self.assertNotIn(text, message)
                    self.assertIsNone(usage)
        records = (self.folder / "usage.jsonl").read_text().splitlines()
        self.assertEqual(len(records), 4)
        self.assertTrue(all(not json.loads(record)["success"] for record in records))

    def test_do_not_greet_if_channel_became_external_during_generation(self):
        def share(*args):
            self.client.conversations_info.return_value["channel"]["is_ext_shared"] = True
            return "案内", None, False
        self.generation.side_effect = share
        self.invite()
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn("opening", threadstate.get(self.KEY))

    def test_welcome_keeps_the_workspace_selected_before_generation(self):
        def configure(folder):
            profiles.CHANNELS_FILE.write_text(
                f'[paper-review]\nprofile = "research"\nwork_dir = "{folder}"\n'
            )

        def move(*args):
            self.assertTrue(json.loads(args[0])["既存の研究フォルダを指定済み"])
            configure(self.folder / "other")
            return self.opening, None, False

        configure(self.folder)
        (self.folder / "other").mkdir()
        self.generation.side_effect = move
        self.invite()
        self.generation.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn("opening", threadstate.get(self.KEY))

    def test_invitation_keeps_a_private_purpose_out_of_the_prompt_and_links_usage(self):
        purpose = {"creator": "U1", "value": "ntn_" + "x" * 32}
        self.client.conversations_info.return_value["channel"]["purpose"] = purpose
        self.client.chat_postMessage.side_effect = [{"ts": "100.1"}, {"ts": "100.2"}]
        with patch.object(onboarding.reply_records, "register") as register:
            self.invite()
        record = json.loads((self.folder / "usage.jsonl").read_text())
        self.assertTrue(record["onboarding"])
        register.assert_called_once_with("C1", "100.1", "100.2", record["reply_id"])
        self.assertNotIn("チャンネルの目的", self.generation.call_args.args[0])
        self.assertEqual(threadstate.get(self.KEY)["opening"], self.opening)
