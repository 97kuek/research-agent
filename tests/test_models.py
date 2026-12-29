"""Slack の呼び分けから CLI の選択とセッション再開まで。外部 API は使わない。"""

import json
import os
import threading
import tomllib
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from test_turns import BotTestCase
from src import approvals, cli, codex, profiles, request_tools, sessions, threadstate


class ModelSelectionTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.context = SimpleNamespace(bot_user_id="B1")
        self.profile = profiles.load("default", {"work_dir": str(self.folder), "model": "Opus"})
        self.enterContext(mock.patch.object(self.bot, "ALLOWED_USER_IDS", {"U1"}))
        self.enterContext(mock.patch.object(self.bot, "seen_events", set()))
        self.enterContext(mock.patch.object(self.bot.feedback, "pending", return_value=None))
        self.enterContext(mock.patch.object(self.bot, "post_reply"))
        self.enterContext(mock.patch.object(sessions, "SESSIONS_FILE", self.folder / "sessions.json"))
        self.lookup = self.enterContext(mock.patch.object(profiles, "for_channel", return_value=self.profile))
        self.claude = self.enterContext(mock.patch.object(self.bot, "run_claude", return_value=("答え", "C", False)))
        self.codex = self.enterContext(mock.patch.object(self.bot, "run_codex", return_value=("答え", "X", False)))

    def mention(self, ts, text, thread="100.1", user="U1", **extra):
        event = {"channel": "C1", "ts": ts, "user": user, "thread_ts": thread, "text": "<@B1> " + text, **extra}
        self.bot.on_mention(event, self.client, self.context)

    def reply(self, ts, text, thread="100.1"):
        self.bot.on_thread_message(
            {"channel": "C1", "ts": ts, "user": "U1", "thread_ts": thread, "text": text}, self.client, self.context,
        )

    def watch_action(self, enabled, *, failed=False):
        def run(prompt, resume, model, profile, on_event, env):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            request_tools._call(directory, context, "set_thread_watch", {"enabled": enabled})
            return "返信の範囲", "session", failed
        return run

    def test_mentions_only_survives_provider_changes_until_explicit_resume(self):
        self.mention("100.1", "astra 質問", thread=None)
        self.codex.side_effect = self.watch_action(False)
        self.reply("100.2", "ここからは必要な時に呼ぶね")
        self.assertTrue(threadstate.get(self.KEY)["mentions_only"])
        self.assertEqual(sessions.get(self.KEY, "codex"), "session")
        self.client.reset_mock()
        self.bot.post_reply.reset_mock()
        with mock.patch.object(self.bot.attachments, "download") as download:
            self.reply("100.3", "続き")
            self.bot.on_thread_message({"channel": "C1", "ts": "100.4", "user": "U1", "thread_ts": "100.1",
                                        "subtype": "file_share", "files": [{"id": "F1"}]}, self.client, self.context)
            download.assert_not_called()
        self.client.assistant_threads_setStatus.assert_not_called()
        self.bot.post_reply.assert_not_called()
        self.assertEqual(self.codex.call_count, 2)
        with mock.patch.object(self.bot.attachments, "earlier") as earlier:
            self.mention("100.5", "opus これだけ教えて")
            earlier.assert_not_called()
        self.assertIn("メンション時のみ", self.claude.call_args.args[3].prompt)
        self.reply("100.6", "他の人への質問")
        self.claude.assert_called_once()
        sessions.register("C1:90.1")
        self.reply("100.7", "別のスレッド", thread="90.1")
        self.assertEqual(self.claude.call_count, 2)
        self.claude.side_effect = self.watch_action(True)
        self.mention("101.1", "また自動で返事して")
        self.assertFalse(threadstate.get(self.KEY)["mentions_only"])
        self.claude.side_effect = None
        self.reply("100.8", "遅れて届いた投稿")
        self.assertEqual(self.claude.call_count, 3)
        self.reply("101.2", "次の質問")
        self.assertEqual(self.claude.call_count, 4)

    def test_words_alone_or_a_failed_turn_cannot_mute_replies(self):
        self.mention("100.1", "astra Unwatched の意味を教えて", thread=None)
        self.assertFalse(threadstate.get(self.KEY).get("mentions_only"))
        self.codex.side_effect = self.watch_action(False, failed=True)
        self.reply("100.2", "もう見なくていい")
        self.assertFalse(threadstate.get(self.KEY).get("mentions_only"))

    def test_queued_automatic_reply_rechecks_after_the_thread_lock(self):
        sessions.register(self.KEY)
        queued = threading.Event()
        original = threadstate.turn

        def enqueue(*args, **kwargs):
            queued.set()
            return original(*args, **kwargs)

        with mock.patch.object(threadstate, "turn", enqueue):
            with self.bot.thread_locks[self.KEY]:
                worker = threading.Thread(target=self.reply, args=("101.1", "続き"))
                worker.start()
                self.assertTrue(queued.wait(3))
                threadstate.update(self.KEY, mentions_only=True)
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(threadstate.get(self.KEY)["turns"], {})
        self.claude.assert_not_called()
        self.bot.post_reply.assert_not_called()

    def test_restart_skips_muted_ordinary_replies_and_resumes_mentions(self):
        threadstate.update(self.KEY, mentions_only=True)
        turns = {"101.1": dict(user="U1", model="opus", prompt="通常", automatic=True)}
        self.bot.resume_thread(self.KEY, turns)
        self.bot.post_reply.assert_not_called()
        turns["102.1"] = dict(user="U1", model="opus", prompt="呼び出し", automatic=False)
        self.bot.resume_thread(self.KEY, turns)
        self.claude.assert_called_once()
        self.assertIn("呼び出し", self.claude.call_args.args[0])
        self.assertTrue(threadstate.get(self.KEY)["mentions_only"])

    def test_seven_models_and_effort(self):
        for index, (name, runner, model) in enumerate([
            ("Astra", self.codex, "gpt-6.3-astra"), ("SOL", self.codex, "gpt-6.2-sol"),
            ("Luna", self.codex, "gpt-6-luna"), ("Terra", self.codex, "gpt-6.1-terra"),
            ("Opus", self.claude, "opus"), ("Haiku", self.claude, "haiku"), ("Sonnet", self.claude, "sonnet"),
        ]):
            with self.subTest(name=name):
                self.mention(f"200.{index}", f"{name} --high\nOpus と Sol を比較して")
                prompt, _, actual, profile, _, _ = runner.call_args.args
                self.assertEqual((prompt.splitlines()[0], actual, profile.effort), ("Opus と Sol を比較して", model, "high"))
                self.assertNotIn("TaskCreate", profile.prompt)
                self.assertNotIn("CLAUDE_CODE_ENABLE_TODO_TOOLS", runner.call_args.args[5])

    def test_both_engines_show_only_the_temporary_working_status(self):
        def simulate(prompt, resume, model, profile, on_event, env):
            if model == "opus":
                task = {"type": "tool_use", "id": "t1", "name": "TaskCreate", "input": {"subject": "比較"}}
                on_event({"type": "assistant", "message": {"content": [task]}})
                on_event({"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "Task #1 created successfully: 比較"}
                ]}})
            else:
                task = {"type": "todo_list", "items": [{"text": "比較", "completed": False}]}
                on_event({"type": "item.started", "item": task})
                on_event({"type": "item.started", "item": {"type": "command_execution", "command": "ls"}})
            return "結果", "session", False

        for ts, name, runner in [("100.1", "opus", self.claude), ("200.1", "astra", self.codex)]:
            with self.subTest(name=name):
                self.client.reset_mock()
                self.bot.post_reply.reset_mock()
                runner.side_effect = simulate
                self.mention(ts, f"{name} high 比較して", thread=None)
                self.client.assistant_threads_setStatus.assert_called_once_with(
                    channel_id="C1", thread_ts=ts, status="作業中…",
                )
                self.client.chat_postMessage.assert_not_called()
                self.client.chat_update.assert_not_called()
                self.assertNotIn("plan", threadstate.get(f"C1:{ts}"))
                self.bot.post_reply.assert_called_once()
                self.assertEqual(self.bot.post_reply.call_args.args[3], "結果")
                self.assertIn("high", self.bot.post_reply.call_args.kwargs["footer"])

    def test_long_turn_refreshes_the_same_status_until_reply(self):
        refreshed = threading.Event()
        statuses = []

        def record(**kwargs):
            statuses.append(kwargs["status"])
            if len(statuses) >= 2:
                refreshed.set()

        self.client.assistant_threads_setStatus.side_effect = record
        self.codex.side_effect = lambda *args: ("結果", "X", not refreshed.wait(2))
        with mock.patch("src.status.STATUS_HEARTBEAT_SEC", 0.01):
            self.mention("100.1", "astra 調べて", thread=None)
        self.assertGreaterEqual(len(statuses), 2)
        self.assertEqual(set(statuses), {"作業中…"})
        self.bot.post_reply.assert_called_once()
        self.client.chat_postMessage.assert_not_called()

    def test_unavailable_status_does_not_block_the_reply(self):
        self.client.assistant_threads_setStatus.side_effect = RuntimeError("unsupported")
        self.mention("100.1", "opus 調べて", thread=None)
        self.client.assistant_threads_setStatus.assert_called_once()
        self.bot.post_reply.assert_called_once()
        self.client.chat_postMessage.assert_not_called()

    def test_clear_status_if_the_reply_cannot_be_delivered(self):
        self.bot.post_reply.side_effect = RuntimeError("failed")
        self.mention("100.1", "opus 調べて", thread=None)
        self.assertEqual([c.kwargs["status"] for c in self.client.assistant_threads_setStatus.call_args_list],
                         ["作業中…", ""])

    def test_only_bot_development_files_are_excluded(self):
        excluded = json.loads(self.profile.settings)["claudeMdExcludes"]
        for name in ("AGENTS.md", "CLAUDE.md", ".claude/CLAUDE.md"):
            self.assertIn(str(profiles.ROOT_DIR / name), excluded)
            self.assertNotIn(str(self.folder / name), excluded)

    def test_only_research_exposes_the_guarded_host_command(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        env = {"PATH": "/test/bin", "VIRTUAL_ENV": "/test/venv", "HTTPS_PROXY": "dummy-proxy",
               "GITHUB_TOKEN": "hidden", "SLACK_BOT_TOKEN": "hidden", "SERVICE_API_KEY": "hidden"}
        with mock.patch.object(codex, "CODEX_BIN", "/bin/true"), mock.patch.object(cli, "CLI_ENV", env):
            for profile in (self.profile, research, replace(research, name="custom"),
                            replace(self.profile, name="experiment-report"), replace(self.profile, name="research+feedback")):
                with self.subTest(profile=profile.name):
                    args = codex.command("test", profile, None)
                    options = tomllib.loads("\n".join(args[i+1] for i, arg in enumerate(args) if arg == "-c"))
                    self.assertFalse(options["permissions"]["slack"]["network"]["enabled"])
                    self.assertEqual(options["shell_environment_policy"]["set"]["CUDA_VISIBLE_DEVICES"], "")
                    server = options.get("mcp_servers", {}).get("research")
                    if profile is not research:
                        self.assertIsNone(server)
                        continue
                    self.assertEqual(server["args"], ["-I", "-m", "src.guarded_shell", str(self.folder.resolve())])
                    self.assertEqual(set(server["env_vars"]), {"PATH", "VIRTUAL_ENV", "HTTPS_PROXY", "AGENT_THREAD",
                                                               "AGENT_SCOPE", "AGENT_OWNER", "CUDA_VISIBLE_DEVICES"})
                    self.assertNotIn("dummy-proxy", str(args))
                    self.assertNotIn("hidden", str(args))

    def test_model_only_persists_for_this_thread_and_runs_no_model(self):
        self.mention("100.1", "astra", thread=None)
        self.claude.assert_not_called()
        self.codex.assert_not_called()
        self.assertIn("Astra", self.client.chat_postMessage.call_args.kwargs["text"])
        self.reply("100.2", "ひとつめ")
        self.assertEqual(self.codex.call_args.args[:3], ("ひとつめ", None, "gpt-6.3-astra"))
        self.mention("100.3", "続き")
        self.assertEqual(self.codex.call_args.args[1], "X")
        self.mention("200.1", "そのまま", thread=None)
        self.assertEqual(self.claude.call_args.args[:3], ("そのまま", None, "opus"))

    def test_switch_after_exit_before_poll_only_changes_the_conversation(self):
        run = dict(id="example", phase="running", model="opus", effort="high")
        threadstate.update(self.KEY, model="opus", effort="high", experiment=run)
        self.mention("100.2", "astra")
        self.mention("100.3", "--medium")
        self.assertNotIn("report_settings", threadstate.get(self.KEY)["experiment"])
        folder = self.folder / "experiments" / run["id"]
        folder.mkdir(parents=True)
        (folder / "returncode").write_text("0\n")
        self.mention("100.4", "sonnet high")
        self.mention("100.5", "haiku low")
        state = threadstate.get(self.KEY)
        self.assertEqual(state["experiment"]["report_settings"], {"model": "astra", "effort": "medium"})
        self.assertEqual((state["model"], state["effort"]), ("haiku", "low"))
        self.claude.assert_not_called()
        self.codex.assert_not_called()

    def test_switch_effort_alone_and_inherit_across_models(self):
        self.mention("100.1", "Opus HIGH", thread=None)
        self.assertIn("Opus (high)", self.client.chat_postMessage.call_args.kwargs["text"])
        self.reply("100.2", "テスト")
        self.assertEqual(self.claude.call_args.args[3].effort, "high")
        self.mention("100.3", "Astra 続き")
        self.assertEqual(self.codex.call_args.args[3].effort, "high")
        self.mention("100.4", "--low")
        self.reply("100.5", "次")
        self.assertEqual(self.codex.call_args.args[3].effort, "low")
        self.mention("200.1", "別の質問 --high の意味", thread=None)
        self.assertEqual(self.claude.call_args.args[0], "別の質問 --high の意味")
        self.assertEqual(self.claude.call_args.args[3].effort, "medium")

    def test_switch_back_and_forth_preserves_both_sessions(self):
        self.mention("100.2", "sonnet Claude の質問")
        self.mention("100.3", "astra $literature-review 調査")
        self.mention("100.4", "haiku /literature-review 追加")
        self.mention("100.5", "sol 続き")
        self.assertEqual([c.args[1] for c in self.claude.call_args_list], [None, "C"])
        self.assertEqual([c.args[1] for c in self.codex.call_args_list], [None, "X"])
        self.assertTrue(self.claude.call_args.args[0].startswith("/literature-review 追加"))
        self.assertTrue(self.codex.call_args_list[0].args[0].startswith("$literature-review 調査"))

    def test_only_intervening_questions_and_answers_cross_providers(self):
        self.claude.return_value = ("仮説は A", "C", False)
        self.mention("100.2", "opus 仮説を立てて")
        self.codex.return_value = ("棄却できない", "X", False)
        self.mention("100.3", "astra 検証")
        self.assertIn("仮説を立てて", self.codex.call_args.args[0])
        self.assertIn("仮説は A", self.codex.call_args.args[0])
        self.reply("100.4", "もう一度")
        self.assertEqual(self.codex.call_args.args[0], "もう一度")
        self.mention("100.5", "sonnet 次の実験は？")
        prompt, resume = self.claude.call_args.args[:2]
        self.assertEqual(resume, "C")
        self.assertIn("棄却できない", prompt)
        self.assertIn("もう一度", prompt)
        self.assertNotIn("仮説を立てて", prompt)

    def test_handoff_excludes_other_workspaces_and_revoked_users(self):
        threadstate.remember(self.KEY, ["ws"], "claude", "U1", "秘密", "結果", ["data"])
        for scope, allowed in [(["other"], {"U1"}), (["ws"], {"U2"})]:
            self.assertEqual(threadstate.handoff(self.KEY, scope, "codex", allowed), ("", []))

    def test_mentions_in_text_and_unregistered_models_are_not_options(self):
        self.mention("100.2", "solution Opus の評価")
        self.assertEqual(self.claude.call_args.args[0], "solution Opus の評価")
        self.reply("100.3", "Astra の説明")
        self.assertEqual(self.claude.call_args.args[0], "Astra の説明")
        self.mention("100.4", "<@U2> sol 質問")
        self.assertEqual(self.claude.call_args.args[0], "<@U2> sol 質問")
        self.codex.assert_not_called()

    def test_switch_is_blocked_while_approval_is_pending(self):
        with mock.patch.dict(os.environ, AGENT_OWNER="U1"):
            approvals.request(self.KEY, "git push", "承認")
        self.mention("100.3", "terra")
        self.assertNotIn("model", threadstate.get(self.KEY))
        self.assertEqual(len(approvals.pending(self.KEY)), 1)

    def test_both_engines_keep_questions_pending_and_replace_changed_pushes(self):
        self.client.chat_postMessage.side_effect = lambda **kw: {"ts": f"200.{self.client.chat_postMessage.call_count}"}
        for ts, name, runner in [("100.1", "opus", self.claude), ("100.2", "astra", self.codex)]:
            with self.subTest(name=name):
                self.client.reset_mock()
                key = f"C1:{ts}"
                self.mention(ts, f"{name} high topic を送って", thread=None)
                env = runner.call_args.args[-1]
                with mock.patch.dict(os.environ, env):
                    old = approvals.request(key, "git push origin topic", "push")
                self.bot.post_approval_requests(self.client, "C1", ts, key)

                self.mention(f"3{ts}", f"{name} high どのブランチ？", thread=ts)
                prompt = runner.call_args.args[0]
                self.assertIn("どのブランチ？", prompt)
                self.assertIn(old, prompt)
                self.assertIn("git push origin topic", prompt)
                self.assertIn("agent-approval --withdraw", prompt)
                self.client.chat_delete.assert_not_called()
                self.client.chat_postMessage.assert_called_once()
                self.assertEqual([item["id"] for item in approvals.pending(key)], [old])

                def change(*args):
                    with mock.patch.dict(os.environ, args[-1]):
                        approvals.withdraw(key, [old])
                        approvals.request(key, "git push origin review", "push")
                    return "変更", "session", False

                runner.side_effect = change
                self.reply(f"4{ts}", "review に変えて", thread=ts)
                runner.side_effect = None
                self.client.chat_delete.assert_called_once_with(channel="C1", ts="200.1")
                self.assertEqual(self.client.chat_postMessage.call_count, 2)
                new, = approvals.pending(key)
                self.assertNotEqual(new["id"], old)
                self.assertEqual(new["command"], "git push origin review")
                event = {"channel": "C1", "ts": "5000.1", "user": "U1", "thread_ts": ts}
                runner.reset_mock()
                self.bot.finish_approval(self.client, event, None, None, True, [old], "200.1")
                runner.assert_not_called()
                self.bot.finish_approval(self.client, event, None, None, True, [new["id"]], "200.2")
                runner.assert_called_once()
                self.assertIn("git push origin review", runner.call_args.args[0])
                self.assertNotIn("git push origin topic", runner.call_args.args[0])

    def test_adding_a_separate_operation_preserves_the_first_button(self):
        self.mention("100.1", "opus 送って", thread=None)
        with mock.patch.dict(os.environ, self.claude.call_args.args[-1]):
            approvals.request(self.KEY, "git push origin topic", "push")
        self.client.chat_postMessage.side_effect = [{"ts": "200.1"}, {"ts": "300.2"}]
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)

        def add(*args):
            with mock.patch.dict(os.environ, args[-1]):
                approvals.request(self.KEY, "git push origin review", "push")
            return "追加", "session", False

        self.claude.side_effect = add
        self.reply("300.1", "review も別に送って")
        self.client.chat_delete.assert_not_called()
        messages = threadstate.get(self.KEY)["approval_messages"]
        self.assertEqual([m["ts"] for m in messages], [["200.1"], ["300.2"]])
        self.assertEqual([m["ids"] for m in messages], [[p["id"]] for p in approvals.pending(self.KEY)])

    def test_changed_content_requires_a_new_button_even_for_the_same_command(self):
        self.mention("100.1", "opus topic を送って", thread=None)
        env = self.claude.call_args.args[-1]
        command = "git push origin topic"
        with mock.patch.dict(os.environ, env):
            old = approvals.request(self.KEY, command, "push")
        self.client.chat_postMessage.side_effect = [{"ts": "200.1"}, {"ts": "300.2"}]
        self.client.chat_delete.side_effect = RuntimeError("Slack")
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)

        def replace_content(*args):
            with mock.patch.dict(os.environ, args[-1]):
                approvals.withdraw(self.KEY, [old])
                approvals.request(self.KEY, command, "push")
            return "再承認", "session", False

        self.claude.side_effect = replace_content
        self.reply("300.1", "コミットを差し替えたので最新の内容を送って")
        new, = approvals.pending(self.KEY)
        self.assertNotEqual(old, new["id"])
        self.assertEqual(new["command"], command)
        self.assertEqual(threadstate.get(self.KEY)["approval_messages"], [{"ts": ["300.2"], "ids": [new["id"]], "owner": "U1"}])
        event = {"channel": "C1", "ts": "400.1", "user": "U1", "thread_ts": "100.1"}
        self.claude.reset_mock()
        self.bot.finish_approval(self.client, event, None, None, True, [old], "200.1")
        self.claude.assert_not_called()
        self.assertEqual(approvals.pending(self.KEY), [new])

    def test_pending_commands_are_not_shared_after_a_permission_change(self):
        self.mention("100.1", "opus 送って", thread=None)
        with mock.patch.dict(os.environ, self.claude.call_args.args[-1]):
            approvals.request(self.KEY, "git push origin topic", "push")
        self.bot.ALLOWED_USER_IDS.add("U2")
        self.mention("100.2", "今どうなってる？", user="U2")
        self.assertNotIn("git push origin topic", self.claude.call_args.args[0])
        self.assertFalse(approvals.pending(self.KEY))

    def test_both_engines_allow_peers_to_chat_without_handling_others_pending_operations(self):
        self.bot.ALLOWED_USER_IDS.add("U2")
        self.client.chat_postMessage.return_value = {"ts": "200.1"}
        for i, (name, runner) in enumerate([("opus", self.claude), ("astra", self.codex)], start=1):
            with self.subTest(name=name):
                ts = f"100.{i}"
                key = f"C1:{ts}"
                self.mention(ts, f"{name} 送って", thread=None)
                with mock.patch.dict(os.environ, runner.call_args.args[-1]):
                    rid = approvals.request(key, "git push origin topic", "push")
                self.bot.post_approval_requests(self.client, "C1", ts, key)
                self.mention(f"300.{i}", "作業について質問", thread=ts, user="U2")
                self.assertEqual(runner.call_args.args[0], "作業について質問")
                self.assertEqual(runner.call_args.args[-1]["AGENT_OWNER"], "U2")
                self.assertEqual([item["id"] for item in approvals.pending(key)], [rid])
                self.mention(f"400.{i}", "宛先は？", thread=ts)
                self.assertIn(rid, runner.call_args.args[0])
                self.assertIn("git push origin topic", runner.call_args.args[0])
                self.client.chat_delete.assert_not_called()

    def test_revocation_starts_new_sessions_and_does_not_grant_old_files(self):
        path = self.folder / "prior.txt"
        self.bot.ALLOWED_USER_IDS.add("U2")
        with mock.patch.object(self.bot.attachments, "earlier", return_value=[("旧投稿", [(path, "text/plain")])]):
            self.mention("100.2", "opus 調べて")
        self.assertIn(path, self.claude.call_args.args[3].attachments)
        self.bot.ALLOWED_USER_IDS.remove("U2")
        self.mention("100.3", "astra 続き")
        self.assertEqual(self.codex.call_args.args[0], "続き")
        self.assertEqual(self.codex.call_args.args[3].attachments, ())
        self.mention("100.4", "opus 結論は？")
        self.assertIsNone(self.claude.call_args.args[1])

    def test_an_unused_grant_cannot_move_between_engines(self):
        self.mention("100.2", "opus 質問")
        old = self.claude.call_args.args[-1]
        with mock.patch.dict(os.environ, old):
            approval = approvals.request(self.KEY, "git push", "承認")
        approvals.approve(self.KEY, [approval], owner="U1", button=True)
        self.mention("100.3", "astra 続き")
        with mock.patch.dict(os.environ, self.codex.call_args.args[-1]):
            self.assertFalse(approvals.consume(self.KEY, "git push"))
        with mock.patch.dict(os.environ, old):
            self.assertTrue(approvals.consume(self.KEY, "git push"))
            self.assertFalse(approvals.consume(self.KEY, "git push"))

    def test_missing_workspace_stops_commands_attachments_and_model_switches(self):
        self.lookup.return_value = None
        with mock.patch.object(self.bot.attachments, "prepare") as prepare:
            self.mention("100.1", "質問", files=[{"id": "F1"}])
            self.mention("100.2", "astra high")
            prepare.assert_not_called()
        self.claude.assert_not_called()
        self.codex.assert_not_called()
        self.assertNotIn("model", threadstate.get(self.KEY))
        self.assertIn("作業場", self.bot.post_reply.call_args.args[3])

    def test_changed_workspace_does_not_resume_or_retrieve_previous_attachments(self):
        self.mention("100.1", "opus 質問", thread=None)
        self.lookup.assert_called_once_with(self.client, "C1")
        self.lookup.return_value = replace(self.profile, work_dir=self.folder / "other")
        with mock.patch.object(self.bot.attachments, "earlier") as earlier:
            self.reply("100.2", "続き")
            earlier.assert_not_called()
        self.assertIsNone(self.claude.call_args.args[1])
        self.assertEqual(self.claude.call_args.args[3].work_dir, self.folder / "other")

    def test_workspace_change_during_attachment_download_stops_execution(self):
        self.lookup.side_effect = [self.profile, replace(self.profile, work_dir=self.folder / "other")]
        with mock.patch.object(self.bot.attachments, "download", return_value=[(self.folder / "x", "text/plain")]):
            self.mention("100.1", "調べて", files=[{"id": "F1"}])
        self.claude.assert_not_called()
        self.assertIn("待機中", self.bot.post_reply.call_args.args[3])

    def test_workspace_change_while_queued_stops_execution(self):
        self.lookup.side_effect = [self.profile, replace(self.profile, work_dir=self.folder / "other")]
        with threadstate.turn(self.KEY, "100.1", user="U1"):
            self.mention("100.2", "調べて")
        self.claude.assert_not_called()
        self.assertIn("待機中", self.bot.post_reply.call_args.args[3])

    def test_changed_workspace_cannot_receive_approved_operations(self):
        self.mention("100.1", "opus 送って", thread=None)
        env = self.claude.call_args.args[-1]
        with mock.patch.dict(os.environ, env):
            rid = approvals.request(self.KEY, "git push", "承認")
        self.client.chat_postMessage.return_value = {"ts": "100.2"}
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)
        self.lookup.return_value = replace(self.profile, work_dir=self.folder / "other")
        event = {"channel": "C1", "ts": "100.3", "user": "U1", "thread_ts": "100.1"}
        self.bot.finish_approval(self.client, event, None, None, True, [rid], "100.2")
        self.claude.assert_called_once()
        self.assertIn("再開しませんでした", self.bot.post_reply.call_args.args[3])
        with mock.patch.dict(os.environ, env):
            self.assertFalse(approvals.consume(self.KEY, "git push"))

    def test_changed_defaults_do_not_receive_an_approved_command(self):
        self.mention("100.2", "opus 質問")
        with mock.patch.dict(os.environ, self.claude.call_args.args[-1]):
            request_id = approvals.request(self.KEY, "git push", "承認")
        self.client.chat_postMessage.return_value = {"ts": "100.3"}
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)
        threadstate.update(self.KEY, model="sol")
        event = {"channel": "C1", "ts": "100.4", "user": "U1", "thread_ts": "100.1"}
        self.bot.finish_approval(self.client, event, None, None, True, [request_id], "100.3")
        self.codex.assert_not_called()
        self.assertIn("再開しませんでした", self.bot.post_reply.call_args.args[3])

    def test_unauthorized_event_cannot_change_model(self):
        self.mention("100.2", "Luna", user="U2")
        self.assertFalse(sessions.is_registered(self.KEY))
        self.assertNotIn("model", threadstate.get(self.KEY))

    def test_codex_receives_attachment_only_request(self):
        path = self.folder / "figure.png"
        with mock.patch.object(self.bot.attachments, "download", return_value=[(path, "image/png")]):
            self.mention("100.2", "Terra", files=[{"id": "F"}])
        self.assertEqual(self.codex.call_args.args[3].attachments, (path,))
        self.assertIn("figure.png", self.codex.call_args.args[0])

    def test_thread_title_is_reference_material_outside_system_instructions(self):
        profile = profiles.load("research", {"work_dir": str(self.folder)})
        self.client.conversations_replies.return_value = {"messages": [{"user": "U1", "text": "親投稿の依頼"}]}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.invalid"}
        with mock.patch.object(profiles, "for_channel", return_value=profile):
            self.mention("100.2", "sonnet 今回の質問")
        prompt, _, _, profile, *_ = self.claude.call_args.args
        self.assertIn("親投稿の依頼", prompt)
        self.assertNotIn("親投稿の依頼", profile.prompt)

    def test_both_providers_attach_usage_to_final_reply(self):
        def claude(prompt, resume, model, profile, on_event, env):
            on_event({"type": "result", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 5,
                      "cache_read_input_tokens": 40, "output_tokens": 2}})
            return "回答", "c1", False

        def codex(prompt, resume, model, profile, on_event, env):
            on_event({"type": "thread.started", "session_id": "T1"})
            on_event({"type": "turn.completed", "usage": {"input_tokens": 55, "cached_input_tokens": 40, "output_tokens": 2}})
            return "回答", "T1", False

        self.claude.side_effect = claude
        self.codex.side_effect = codex
        for ts, selection, name in [("100.1", "sonnet", "Sonnet"), ("100.2", "astra", "Astra 6.3")]:
            self.mention(ts, selection + " high 調査")
            footer = self.bot.post_reply.call_args.kwargs["footer"]
            self.assertTrue(footer.endswith(f" / {name} (high) / 57 tokens"))
        ids = [json.loads(line)["reply_id"] for line in (self.folder / "usage.jsonl").read_text().splitlines()]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(ids, [call.kwargs["reply_id"] for call in self.bot.post_reply.call_args_list])

    def test_only_last_chunk_contains_usage_in_context_and_accessible_text(self):
        self.bot.post_chunks(self.client, "C1", "100.1", "a" * 3600, footer="12s / usage")
        first, last = self.client.chat_postMessage.call_args_list
        self.assertNotIn("usage", str(first))
        self.assertTrue(last.kwargs["text"].endswith("12s / usage"))
        block = last.kwargs["blocks"][-1]
        self.assertEqual(block["type"], "context")
        self.assertEqual(block["elements"][0]["text"], "12s / usage")

    def test_codex_error_does_not_switch_providers_or_leak_details(self):
        self.codex.side_effect = OSError("PRIVATE")
        self.mention("100.2", "Luna 調査")
        self.claude.assert_not_called()
        post = self.bot.post_reply.call_args.args[3]
        self.assertIn("Luna", post)
        self.assertNotIn("PRIVATE", post)
