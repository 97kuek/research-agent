"""TOML の既定モデルと、既存の Slack スレッドの継続を確かめる。"""

from unittest import mock

from support import AssistantTestCase

from research_agent.application.ports import ModelResult, SessionNotFound
from research_agent.infrastructure.cli import runner as runner_module
from research_agent.infrastructure.slack import channels
from research_agent.infrastructure.storage import approvals, profiles, sessions, threadstate

FOR_CHANNEL = channels.for_channel


class ChannelTestCase(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.client.conversations_replies.return_value = {"messages": []}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.test/thread"}
        self.channel_file = self.folder / "channels.toml"
        self.channel_file.write_text('[research]\nprofile = "default"\nmodel = "sol"\neffort = "high"\n')
        self.client.conversations_info.side_effect = lambda channel: {"channel": {"is_member": True, "name": {"C1": "research", "C2": "other"}[channel]}}
        for obj, name, value in (
            (channels, "for_channel", FOR_CHANNEL),
            (profiles, "CHANNELS_FILE", self.channel_file),
            (profiles, "WORK_DIR", self.profile.work_dir),
            (channels, "_channel_names", {}),
            (runner_module, "run_codex", self.fake_codex),
            (self.assistant, "ALLOWED_USER_IDS", {"U1"}),
            (self.assistant, "seen_events", self.assistant.RecentEvents(ttl=86400)),
        ):
            patcher = mock.patch.object(obj, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_codex(self, prompt, session, model, profile, on_event, env=None):
        self._append("codex.jsonl", {"session": session, "model": model, "effort": profile.effort})
        return ModelResult("Codex の返答", "codex-session")

    def mention(self, text, ts="100.1", channel="C1"):
        event = {"channel": channel, "ts": ts, "user": "U1", "text": f"<@BOT> {text}"}
        self.assistant.on_mention(event, self.client)

    def follow_up(self, ts="101.1"):
        event = {"channel": "C1", "ts": ts, "user": "U1", "thread_ts": "100.1", "text": "続けて"}
        self.assistant.on_thread_message(event, self.client, mock.Mock(bot_user_id="BOT"))



class ChannelDefaultsTest(ChannelTestCase):
    def test_research_workspace_templates_at_startup_and_after_configuration_change(self):
        work = self.folder / "new-lab"
        self.channel_file.write_text(f'[research]\nprofile="default"\nwork_dir="{work}"\n')
        profiles.prepare_workspaces()
        self.assertFalse(work.exists())
        self.channel_file.write_text(f'[research]\nprofile="research"\nwork_dir="{work}"\n')
        profiles.find({"research"})
        self.assertEqual((work / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        for name in ("AGENTS.md", "EXPERIMENTS.md", "RESEARCH.md"):
            self.assertTrue((work / name).read_text().startswith("# "))
        (work / "AGENTS.md").write_text("既存の原則")
        (work / "CLAUDE.md").write_text("既存の指示")
        (work / "EXPERIMENTS.md").write_text("")
        (work / "RESEARCH.md").unlink()
        profiles.prepare_workspaces()
        self.assertEqual((work / "AGENTS.md").read_text(), "既存の原則")
        self.assertEqual((work / "CLAUDE.md").read_text(), "既存の指示")
        self.assertEqual((work / "EXPERIMENTS.md").read_text(), "")
        self.assertIn("今の問い", (work / "RESEARCH.md").read_text())

    def test_research_workspace_skips_links_and_repository(self):
        work = self.folder / "linked"
        work.mkdir()
        target = self.folder / "other"
        (work / "AGENTS.md").symlink_to(target)
        profiles.research.initialize(work)
        self.assertFalse(target.exists())
        self.assertTrue((work / "AGENTS.md").is_symlink())
        with self.assertRaises(ValueError):
            profiles.research.initialize(profiles.ROOT_DIR)

    def test_custom_executor_instructions_are_scoped_to_the_channel_profile(self):
        folder = self.folder / "custom"
        folder.mkdir()
        (folder / "instructions.md").write_text("専用の手順")
        (self.folder / "assistant.md").write_text("共通の指示")
        with mock.patch.object(profiles.prompts, "PROMPTS_DIR", self.folder):
            self.assertIn("専用の手順", profiles.load("custom").prompt)
            self.assertNotIn("専用の手順", profiles.load("research").prompt)

    def test_missing_research_permissions_or_research_guard_stops_dispatch(self):
        with mock.patch.object(profiles, "ACCESS_DIR", self.folder):
            with self.assertRaises(FileNotFoundError):
                profiles.load("research")
            (self.folder / "research.toml").write_text("")
            with self.assertRaises(FileNotFoundError):
                profiles.load("research")

    def test_channel_templates_load_with_either_provider(self):
        example = (profiles.ROOT_DIR / "config/channels.example.toml").read_text()
        tables = example[example.index('# ["example-lab"]'):]
        self.channel_file.write_text("\n".join(line.removeprefix("# ") for line in tables.splitlines()))
        self.assertEqual(set(dict(profiles.entries())), {"example-lab", "example-operations"})
        for model in ("opus", "sol"):
            for _, entry in profiles.entries():
                profile = profiles.load(entry["profile"], {**entry, "model": model})
                self.assertEqual(profile.model, model)
                self.assertTrue(profile.is_research)

    def test_reply_reuses_settings_and_turn_state_until_delivery(self):
        self.channel_file.write_text(f'[research]\nwork_dir="{self.folder / "lab"}"\nmodel="opus"\n')
        self.mention("最初の依頼")
        with (mock.patch.object(profiles, "_mapping", wraps=profiles._mapping) as config,
              mock.patch.object(sessions, "load", wraps=sessions.load) as session,
              mock.patch.object(threadstate, "_load", wraps=threadstate._load) as thread,
              mock.patch.object(approvals, "pending", wraps=approvals.pending) as pending):
            self.follow_up()
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(config.call_count, 1)
        self.assertLessEqual(session.call_count, 3)
        self.assertLessEqual(thread.call_count, 5)
        self.assertEqual(pending.call_count, 2)

    def test_global_defaults_and_one_turn_overrides(self):
        self.channel_file.write_text('[research]\nprofile = "default"\n')
        self.mention("最初の依頼")
        self.assertEqual((self.runs()[0]["model"], self.runs()[0]["effort"]), ("opus", "high"))
        self.mention("GPT 続けて", "102.1")
        self.mention("astra --low 比較して", "103.1")
        self.assistant.on_thread_message({"channel": "C1", "thread_ts": "103.1", "ts": "104.1", "user": "U1", "text": "続きを"},
                                   self.client, mock.Mock(bot_user_id="BOT"))
        self.assertEqual([(r["model"], r["effort"]) for r in self._read("codex.jsonl")],
                         [("sol", "high"), ("astra", "low"), ("sol", "high")])

    def test_new_threads_use_the_toml_default_unless_a_model_is_explicit(self):
        self.mention("依頼")
        self.mention("astra --low 別の依頼", "102.1")
        self.mention("sonnet もう一つの依頼", "103.1")
        self.assertEqual(self._read("codex.jsonl"), [
            {"session": None, "model": "sol", "effort": "high"},
            {"session": None, "model": "astra", "effort": "low"},
        ])
        self.assertEqual([(run["model"], run["prompt"]) for run in self.runs()], [("sonnet", "もう一つの依頼")])

    def test_leading_effort_keeps_the_explicit_model_and_cleans_the_prompt(self):
        self.mention("--high astra 元の依頼", channel="C2")
        self.mention("—low sonnet 別の依頼", ts="102.1")
        self.assertEqual(self._read("codex.jsonl"), [{"session": None, "model": "astra", "effort": "high"}])
        self.assertEqual([(run["model"], run["effort"], run["prompt"]) for run in self.runs()],
                         [("sonnet", "low", "別の依頼")])

    def test_effort_is_a_leading_option_only(self):
        for text, expected in (
            ("このコマンドの --high は何ですか？", (None, None, "このコマンドの --high は何ですか？")),
            ("gpt －－LOW 例を見せて\nrun --high", ("sol", "low", "例を見せて\nrun --high")),
            ("--max opus 比較  --medium と --high", ("opus", "max", "比較  --medium と --high")),
            ("opus --highとは？", ("opus", None, "--highとは？")),
            ("--high-speed を説明して", (None, None, "--high-speed を説明して")),
            ("--max --low は使える？", (None, "max", "--low は使える？")),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.assistant.parse_mention("<@BOT> " + text), expected)

    def test_toml_changes_apply_to_new_threads_and_keep_existing_codex_threads(self):
        self.mention("元の依頼")
        self.channel_file.write_text('[research]\nprofile = "default"\nmodel = "luna"\neffort = "low"\n')
        self.follow_up()
        self.mention("別の依頼", "102.1")
        self.mention("別チャンネル", "103.1", channel="C2")
        self.assertEqual(self._read("codex.jsonl")[1:], [
            {"session": "codex-session", "model": "luna", "effort": "low"},
            {"session": None, "model": "luna", "effort": "low"},
        ])
        self.assertEqual(self.runs()[0]["model"], "opus")

    def test_an_existing_claude_thread_keeps_its_session_under_a_codex_default(self):
        self.mention("sonnet 元の依頼")
        self.follow_up()
        self.assertEqual([(run["session"], run["model"]) for run in self.runs()], [(None, "sonnet"), ("session-1", "opus")])
        self.assertEqual(self._read("codex.jsonl"), [])

    def test_codex_replaces_a_missing_session_and_reuses_the_new_id(self):
        self.mention("元の依頼")
        with mock.patch.object(runner_module, "run_codex", side_effect=[
            SessionNotFound("codex-session"),
            ModelResult("返答", "new-session"),
            ModelResult("続き", "new-session"),
        ]) as runner:
            self.follow_up()
            self.follow_up(ts="102.1")
        self.assertEqual([call.args[1] for call in runner.call_args_list], ["codex-session", None, "new-session"])
        self.assertEqual(runner.call_args_list[0].args[0], runner.call_args_list[1].args[0])
        self.assertEqual(sessions.get("C1:100.1"), "new-session")


class ChannelRegistrationTest(ChannelTestCase):
    """招待されたチャンネルと、未登録のままメンションされたチャンネルを channels.toml に足す。"""

    def setUp(self):
        super().setUp()
        self.home = self.folder / "home"
        self.home.mkdir()
        for name, value in (("REGISTER_ROOT", self.home),):
            patcher = mock.patch.object(profiles, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.channel_file.write_text(
            '"research" = { profile = "default" }\n'
        )
        names = {"C1": "research", "C2": "new-study", "C4": "日本語"}
        self.client.conversations_info.side_effect = lambda channel: {"channel": {"is_member": True, "name": names[channel]}}

    def joined(self, channel, inviter="U1", user="BOT"):
        with mock.patch.object(self.assistant.threading, "Thread", side_effect=lambda target, args, **_: mock.Mock(start=lambda: target(*args))):
            self.assistant.on_member_joined({"channel": channel, "user": user, "inviter": inviter}, self.client, mock.Mock(bot_user_id="BOT"))

    def registered(self):
        import tomllib
        return {name: entry for name, entry in tomllib.loads(self.channel_file.read_text()).items()}

    def test_invite_registers_the_channel_with_a_workspace(self):
        self.joined("C2")
        entry = self.registered()["new-study"]
        self.assertEqual(entry, {"work_dir": str(self.home / "C2")})
        for name in ("AGENTS.md", "EXPERIMENTS.md", "RESEARCH.md"):
            self.assertTrue((self.home / "C2" / name).is_file())
        profile = profiles.find({"new-study"})
        self.assertTrue(self.assistant.dispatch.toolsets.runs_on_host(profile))
        self.assertTrue(profile.guard_file.is_file())
        # Claude も Codex と同じく AGENTS.md を読む
        self.assertEqual((self.home / "C2" / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        [text] = self.posts()
        self.assertIn(str(self.home / "C2"), text)
        self.assertIn("作成しました", text)
        self.assertIn("AGENTS.md", text)
        # 2 回目は何もしない
        self.joined("C2")
        self.assertEqual(len(self.posts()), 1)

    def test_unicode_channel_uses_its_id_for_the_workspace(self):
        self.joined("C4")
        self.assertEqual(self.registered()["日本語"]["work_dir"], str(self.home / "C4"))

    def test_ignored_invites_and_channels(self):
        self.joined("C2", inviter="U9")  # 許可していない人の招待
        self.joined("C2", user="U1")  # assistant 以外の参加
        self.joined("C1")  # 登録済み
        self.assertEqual(set(self.registered()), {"research"})
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(self.posts(), [])

    def test_first_mention_registers_an_unregistered_channel(self):
        with mock.patch.object(self.dispatch, "run_turn") as run:
            self.mention("こんにちは", channel="C2")
        self.assertTrue(self.dispatch.toolsets.runs_on_host(run.call_args.kwargs["profile"]))
        self.assertIn("new-study", self.registered())
        [text] = self.posts()
        self.assertIn("調査や実験を依頼できます", text)

    def test_no_execution_when_channel_or_workspace_cannot_be_confirmed(self):
        with mock.patch.object(self.dispatch, "run_turn") as run:
            self.client.conversations_info.side_effect = None
            self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": False}}
            self.mention("実験して", channel="C2")
            self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
            with mock.patch.object(profiles, "REGISTER_ROOT", profiles.ROOT_DIR):
                self.mention("実験して", channel="C2", ts="102.1")
            run.assert_not_called()
        self.assertEqual(set(self.registered()), {"research"})

    def test_legacy_reader_never_gains_execution_by_registration(self):
        work = self.home / "C2"
        self.channel_file.write_text(f'[new-study]\nprofile="reader"\nwork_dir="{work}"\n')
        self.joined("C2")
        with mock.patch.object(self.dispatch, "run_turn") as run:
            self.mention("実験して", channel="C2")
            run.assert_not_called()
        self.assertFalse(work.exists())
        self.assertEqual(self.registered()["new-study"]["profile"], "reader")
