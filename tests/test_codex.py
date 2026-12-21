"""Slack の入口から Codex のセッションが続くことと、CLI の入出力を確かめる。"""

import json
import logging
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from support import HINT_SUFFIX, KEY, AssistantTestCase, die

from research_agent.application.ports import ModelResult
from research_agent.application.usage import Tokens
from research_agent.infrastructure.cli import guard, runner as runner_module
from research_agent.infrastructure.slack import approval_messages, conversation, handoff
from research_agent.infrastructure.storage import approvals, profiles, sessions


class CodexTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.profile.work_dir.mkdir()
        self.during_codex = lambda on_event: None
        patches = ((runner_module, "run_codex", self.fake_codex), (self.assistant, "ALLOWED_USER_IDS", {"U1"}), (conversation, "ALLOWED_USER_IDS", {"U1"}),
                   (self.assistant, "seen_events", self.assistant.RecentEvents(ttl=86400)))
        for target, attr, value in patches:
            patch = mock.patch.object(target, attr, value)
            patch.start()
            self.addCleanup(patch.stop)

    def fake_codex(self, prompt, session, model, profile, on_event, env=None):
        self._append("codex.jsonl", {
            "prompt": prompt.removesuffix(HINT_SUFFIX), "session": session, "model": model, "effort": profile.effort,
            "attachment_access": [str(path) for path in getattr(profile, "attachment_access", ())],
        })
        on_event({"session_id": "codex-session"})
        self.during_codex(on_event)
        return ModelResult("Codexの返答", "codex-session")

    def mention(self, body, ts="100.1", **fields):
        self.assistant.on_mention({"channel": "C1", "ts": ts, "user": "U1", "text": f"<@BOT> {body}", **fields}, self.client)

    def test_codex_aliases_and_unmentioned_reply_use_the_same_session(self):
        self.mention("sol --high 論文の要約")
        self.mention("astra 手法も説明して", "101.1", thread_ts="100.1")
        self.mention("luna もっと短く", "102.1", thread_ts="100.1")
        event = {"channel": "C1", "ts": "103.1", "thread_ts": "100.1", "user": "U1", "text": "続けて"}
        self.assistant.on_thread_message(event, self.client, mock.Mock(bot_user_id="BOT"))
        runs = self._read("codex.jsonl")
        self.assertEqual([r["model"] for r in runs], ["sol", "astra", "luna", "sol"])
        self.assertEqual([r["session"] for r in runs], [None, "codex-session", "codex-session", "codex-session"])
        self.assertEqual((runs[0]["prompt"], runs[0]["effort"]), ("論文の要約", "high"))
        self.assertEqual(self.runs(), [])

    def test_astra_shows_status_before_preparing_attachments(self):
        statuses = []
        self.client.agents_sessions_setStatus.side_effect = lambda **kwargs: statuses.append(kwargs["status"])

        def download(_event):
            self.assertTrue(statuses, "添付の準備より前にステータスを出す")
            return []

        with mock.patch.object(conversation.attachments, "download", side_effect=download):
            self.mention("astra 実験条件を確認して")

    def test_switching_backends_in_a_thread_hands_over_what_the_other_has_not_seen(self):
        # Claude のスレッドに、Codex で入り、また Claude に戻る
        sessions.SESSIONS_FILE.write_text(json.dumps({KEY: {"backend": "claude", "claude": "old-claude", "seen": {}}}))
        thread = [
            {"ts": "100.1", "user": "U1", "text": "最初の依頼"},
            {"ts": "100.5", "bot_id": "B1", "text": "Claude の返答"},
            {"ts": "100.7", "user": "U2", "text": "許可していない人の投稿"},
        ]
        self.client.conversations_replies.side_effect = lambda **kwargs: [{"messages": list(thread)}]
        self.mention("sol 関連研究を集めて", "101.1", thread_ts="100.1")
        codex = self._read("codex.jsonl")[0]
        self.assertIsNone(codex["session"])
        self.assertIn(handoff.HEADING, codex["prompt"])
        self.assertIn("assistant: Claude の返答", codex["prompt"])
        self.assertNotIn("許可していない人", codex["prompt"])
        self.assertTrue(codex["prompt"].endswith("【今回の依頼】\n関連研究を集めて"))
        self.assertEqual(sessions.registered_backend(KEY), "codex")

        thread += [{"ts": "101.1", "user": "U1", "text": "sol 関連研究を集めて"},
                   {"ts": "101.5", "bot_id": "B1", "text": "論文を 5 本見つけました"}]
        event = {"channel": "C1", "ts": "102.1", "thread_ts": "100.1", "user": "U1", "text": "続けて"}
        self.assistant.on_thread_message(event, self.client, mock.Mock(bot_user_id="BOT"))
        self.assertNotIn(handoff.HEADING, self._read("codex.jsonl")[1]["prompt"])

        thread += [{"ts": "102.1", "user": "U1", "text": "続けて"}, {"ts": "102.5", "bot_id": "B1", "text": "整理しました"}]
        self.mention("opus でスライドにして", "103.1", thread_ts="100.1")
        claude = self.runs()[0]
        self.assertEqual((claude["model"], claude["session"]), ("opus", "old-claude"))
        self.assertIn("assistant: 論文を 5 本見つけました", claude["prompt"])
        self.assertIn("assistant: 整理しました", claude["prompt"])
        self.assertEqual(sessions.get(KEY, "sol"), "codex-session")
        self.assertEqual(sessions.registered_backend(KEY), "claude")

    def test_codex_execution_waits_for_slack_approval_and_reuses_its_session(self):
        rules = guard.load_rules(profiles.ACCESS_DIR / "research.guard.toml")
        command = "CUDA_VISIBLE_DEVICES=0 python train.py"
        decisions = []
        self.during_codex = lambda _: decisions.append(guard.decide(command, rules, KEY)[0])
        self.mention("astra 実験を回して")
        self.assertEqual(decisions, ["pending"])
        self.assistant.answer_approval(self.client, {"channel":"C1","thread_ts":"100.1","ts":"101.1","user":"U1"}, None, None, True, [approvals.pending(KEY)[0]["id"]])
        self.client.chat_update.assert_called_once_with(channel="C1", ts="300.1", text="承認を受け付けました。", blocks=[])
        self.client.chat_delete.assert_called_once_with(channel="C1", ts="300.1")
        self.assertEqual(decisions, ["pending", "approved"])
        self.assertEqual([(r["model"], r["session"]) for r in self._read("codex.jsonl")],
                         [("astra", None), ("astra", "codex-session")])
        self.assertFalse(approvals.consume(KEY, command))

    def test_approval_button_reuses_codex_session(self):
        self.mention("luna 実験を回して")
        request_id = approvals.request(KEY, "nohup python train.py", "バックグラウンド実行")
        approval_messages.post_new(self.client, "C1", "100.1", KEY)
        body = {"user": {"id": "U1"}, "channel": {"id": "C1"}, "message": {"thread_ts": "100.1", "ts": "300.1"},
                "actions": [{"action_ts": "101.1", "value": request_id}]}
        thread = self.assistant.threading.Thread
        with mock.patch.object(self.assistant.threading, "Thread",
                               side_effect=lambda target, args=(), **kw: mock.Mock(start=lambda: target(*args))
                               if target == self.assistant.answer_approval else thread(target=target, args=args, **kw)):
            self.assistant.on_approval_button(self.client, body, True)
        self.assertEqual(self.runs(), [])
        self.assertEqual(self._read("codex.jsonl")[-1]["session"], "codex-session")
        self.assertIn("【承認】", self._read("codex.jsonl")[-1]["prompt"])

    def test_restart_reuses_codex_session_model_and_effort(self):
        self.during_codex = die
        self.killed_in(lambda: self.mention("astra --high 元の依頼"))
        self.during_codex = lambda on_event: None
        self.start_assistant()
        first, second = self._read("codex.jsonl")
        self.assertIsNone(first["session"])
        self.assertEqual((second["session"], second["model"], second["effort"]), ("codex-session", "astra", "high"))

    def test_a_follow_up_can_reopen_the_first_turns_attachment(self):
        attachment = self.folder / "paper.pdf"
        attachment.touch()
        with mock.patch.object(conversation.attachments, "download", side_effect=[[(attachment, "application/pdf")], []]):
            self.mention("sol 論文を読んで")
            self.mention("続けて2ページ目を見て", "101.1", thread_ts="100.1")
        first, second = self._read("codex.jsonl")
        self.assertIn(str(attachment), first["prompt"])
        self.assertNotIn(str(attachment), second["prompt"])
        self.assertEqual(second["attachment_access"], [str(attachment)])

    def test_cli_streams_session_plan_and_final_reply(self):
        from research_agent.infrastructure.cli import codex

        executable = self.folder / "codex-fixture"
        executable.write_text(f"#!{sys.executable}\n" + """\
import json
import os
import sys
from pathlib import Path

assert 'SLACK_BOT_TOKEN' not in os.environ
assert 'GITHUB_TOKEN' not in os.environ
assert sys.argv[sys.argv.index('-m') + 1] == 'gpt-6.2-astra'
assert sys.argv[-3:] == ['resume', 'existing-session', '-']
assert any(arg.startswith('--image=') and Path(arg.removeprefix('--image=')).name == 'figure.png' for arg in sys.argv)
assert sys.stdin.read() == '-本文'
Path(sys.argv[sys.argv.index('-o') + 1]).write_text('最終回答')
print(json.dumps({'type': 'thread.started', 'thread_id': 'existing-session'}))
print(json.dumps({'type': 'turn.started'}))
print(json.dumps({'type': 'item.updated', 'item': {'type': 'todo_list', 'items': [{'text': '要約', 'completed': False}]}}))
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 100, 'cached_input_tokens': 40, 'output_tokens': 5}}))
""")
        executable.chmod(0o700)
        image = self.folder / "figure.png"
        image.touch()
        self.profile.attachments = ((image, "image/png"),)
        events = []
        sessions.save(KEY, "existing-session", "sol")
        sessions.exchange_codex_usage(KEY, "existing-session", [65, 25, 2])
        logging.disable(logging.NOTSET)  # 使用量のログを見る
        with (
            mock.patch.object(codex, "CODEX_BIN", str(executable)),
            mock.patch.object(codex, "CODEX_STATE_DIR", self.folder / "codex-state"),
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "test"}),
            self.assertLogs("research_agent.infrastructure.cli.codex", "INFO") as logs,
        ):
            result = codex.run_codex("-本文", "existing-session", "astra", self.profile, events.append, {"AGENT_THREAD": KEY})
        self.assertEqual(result, ModelResult("最終回答", "existing-session"))
        self.assertIn("turn usage model=astra input=35 cached=15 output=3", "\n".join(logs.output))
        self.assertEqual(events[-1], {"type": "usage", "tokens": Tokens(20, 3, 15)})
        self.assertEqual(events[0]["session_id"], "existing-session")
        self.assertNotIn("status", events[1])
        self.assertEqual(events[2]["tasks"]["1"]["subject"], "要約")

    def test_usage_follows_session_across_models_and_skips_unknown_deltas(self):
        from research_agent.infrastructure.cli import codex

        def run(resume, session, total=None, model="sol"):
            seen = []
            events = codex._Events(model, resume, seen.append, KEY)
            sessions.save(KEY, session, model)
            events.read({"type": "thread.started", "thread_id": session})
            if total:
                inputs, cache, output = total
                events.read({"type": "turn.completed", "usage": {
                    "input_tokens": inputs, "cached_input_tokens": cache, "output_tokens": output}})
            return [e["tokens"] for e in seen if e.get("type") == "usage"]

        self.assertEqual(run(None, "a", (100, 60, 5)), [Tokens(40, 5, 60)])
        self.assertEqual(run("a", "a", (150, 80, 8), "astra"), [Tokens(30, 3, 20)])
        self.assertEqual(run("a", "a"), [])
        self.assertEqual(run("a", "a", (200, 90, 9)), [])
        self.assertEqual(run("a", "a", (30, 20, 3)), [])
        self.assertEqual(run("a", "a", (50, 30, 4)), [Tokens(10, 1, 10)])
        self.assertEqual(run("a", "b", (12, 4, 2)), [Tokens(8, 2, 4)])
        self.assertEqual(run(None, "c", (10, 11, 1)), [])

    def test_hook_uses_the_shared_rules_and_exports_the_native_plan_status(self):
        from support import dispatch_hook

        rules = profiles.ACCESS_DIR / "research.guard.toml"
        journal = self.folder / "plan.jsonl"
        bash = {"tool_name": "Bash", "tool_input": {"command": "CUDA_VISIBLE_DEVICES=0 python train.py"}}
        denied = dispatch_hook(bash, KEY, rules, journal)
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("【承認が必要】", denied["hookSpecificOutput"]["permissionDecisionReason"])
        approvals.approve(KEY)
        self.assertIsNone(dispatch_hook(bash, KEY, rules, journal))
        denied = dispatch_hook(bash, KEY, rules, journal)
        request_id = approvals.pending(KEY)[0]["id"]
        withdraw = {"tool_name": "Bash", "tool_input": {"command": f"agent-approval --withdraw {request_id}"}}
        dispatch_hook(withdraw, KEY, rules, journal)
        self.assertEqual(approvals.pending(KEY), [])
        plan = {"tool_name": "update_plan", "tool_input": {"plan": [{"step": "実験", "status": "in_progress"}]}}
        dispatch_hook(plan, KEY, rules, journal)
        self.assertEqual(json.loads(journal.read_text())["tasks"]["1"], {"subject": "実験", "status": "in_progress"})

    def test_host_execution_uses_the_same_hook_and_environment_on_both_providers(self):
        import tomllib

        from research_agent.infrastructure.cli import claude, codex, toolsets
        from research_agent.infrastructure.settings import config

        profile = profiles.load("research", {"work_dir": str(self.profile.work_dir / "lab.v2")})
        settings = json.loads(claude.claude_settings(profile))
        self.assertFalse(settings["sandbox"]["enabled"])
        hook = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn(".agents/hooks/pre_tool_use.py", hook)
        env = {"AGENT_THREAD": KEY, "AGENT_EXPERIMENT_DIR": "/tmp/test-job"}
        for session in (None, "previous"):
            args = codex._command(profile, "sol", env, session, self.folder / "journal", self.folder / "reply")
            opts = tomllib.loads("\n".join(args[i+1] for i, arg in enumerate(args) if arg == "-c"))
            self.assertEqual(opts["sandbox_mode"], "danger-full-access")
            self.assertEqual(opts["approval_policy"], "never")
            self.assertEqual(opts["shell_environment_policy"], {"inherit": "all"})
            self.assertNotIn("default_permissions", opts)
            self.assertIn(str(profile.work_dir.resolve()), opts["projects"])
            self.assertIn(".agents/hooks/pre_tool_use.py", opts["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
        actual = codex.cli_environment(env, host=True)
        for k in ("HOME", "PATH", "TZ"):
            self.assertEqual(actual[k], config.CLAUDE_ENV[k])
        self.assertEqual(actual["AGENT_EXPERIMENT_DIR"], env["AGENT_EXPERIMENT_DIR"])
        self.assertNotIn("SLACK_BOT_TOKEN", actual)
        for restricted in (replace(profile, guard=False), replace(profile, guard_file=None), replace(profile, builtin_tools=()),
                           replace(profile, work_dir=profiles.ROOT_DIR), replace(profile, work_dir=profiles.ROOT_DIR.parent)):
            self.assertFalse(toolsets.runs_on_host(restricted))

    def test_hook_restricts_patch_paths_to_the_current_work(self):
        from support import dispatch_hook

        def patch(path):
            data = {"command": f"*** Begin Patch\n*** Update File: ok\n*** Move to: {path}\n*** End Patch"}
            return dispatch_hook({"tool_name": "apply_patch", "tool_input": data}, KEY, None, None, work=self.profile.work_dir)
        self.assertIsNone(patch("analysis.py"))
        (self.profile.work_dir / "link").symlink_to(self.folder)
        for path in ("../other", ".env", ".agents/test", "link/other"):
            self.assertEqual(patch(path)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_custom_guard_can_write_its_own_workspace_with_network_access(self):
        import tomllib

        from research_agent.infrastructure.cli import codex

        profile = replace(profiles.load("research", {"work_dir": str(self.profile.work_dir)}), name="custom")
        overrides = codex._config_overrides(profile)
        settings = tomllib.loads("\n".join(overrides))
        permissions = settings["permissions"]["slack"]
        self.assertEqual(permissions["filesystem"][str(self.profile.work_dir.resolve())], "write")
        self.assertTrue(permissions["network"]["enabled"])
        # assistant のリポジトリは :root の deny で隠れる（bwrap 向けに、重ねた deny は省く）
        self.assertEqual(permissions["filesystem"][":root"], "deny")
        self.assertEqual(permissions["filesystem"].get(str(profiles.ROOT_DIR.resolve()), "deny"), "deny")

    def test_guarded_ssh_uses_the_service_agent_without_reading_private_keys(self):
        import tomllib
        from pathlib import Path

        from research_agent.infrastructure.cli import codex

        ssh = self.folder / ".ssh"
        ssh.mkdir()
        for name in ("config", "known_hosts", "id_test"):
            (ssh / name).touch()
        profile = replace(profiles.load("research", {"work_dir": str(self.profile.work_dir)}), name="custom")
        sock = self.folder / "agent.sock"
        with mock.patch.object(Path, "home", return_value=self.folder), mock.patch.object(Path, "is_socket", lambda path: path == sock):
            config = tomllib.loads("\n".join(codex._config_overrides(profile, ssh_socket=str(sock))))
        files = config["permissions"]["slack"]["filesystem"]
        self.assertEqual(config["shell_environment_policy"]["set"]["SSH_AUTH_SOCK"], str(sock.resolve()))
        self.assertEqual(files[str((ssh / "known_hosts").resolve())], "read")
        self.assertNotIn(str((ssh / "id_test").resolve()), files)

    def test_help_uses_the_shared_hook_without_executing_an_action(self):
        from support import dispatch_hook

        from research_agent.infrastructure.settings import prompts

        for name in ("jobs", "feedback"):
            command = f"agent-help {name}"
            event = {"tool_name": "Bash", "tool_input": {"command": command}}
            result = dispatch_hook(event, KEY, self.folder / "guard.toml", None)
            reply = result["hookSpecificOutput"]["updatedInput"]["command"]
            self.assertIn(prompts.workflow[name].strip(), reply)
            self.assertIsNone(dispatch_hook(event, KEY, None, None))
        self.assertIn("毎朝、何時にまとめますか？", prompts.workflow["jobs"])


class BwrapRulesTest(unittest.TestCase):
    """Linux の bwrap が扱える形に、サンドボックスの規則を直すこと（codex._for_bwrap）を確かめる。"""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def make(self, *names):
        for name in names:
            path = self.root / name
            if name.endswith("/"):
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()

    def test_deny_inside_deny_is_dropped_and_reads_under_root_deny_stay(self):
        from research_agent.infrastructure.cli import codex

        self.make("assistant/config/.env", "ssh/known_hosts", "ssh/id_test")
        rules = codex._for_bwrap({
            ":root": "deny", ":minimal": "read",
            str(self.root / "assistant"): "deny", str(self.root / "assistant/config/.env"): "deny",
            str(self.root / "ssh"): "deny", str(self.root / "ssh/known_hosts"): "read",
        })
        self.assertEqual(rules, {":root": "deny", ":minimal": "read", str(self.root / "ssh/known_hosts"): "read"})

    def test_deny_with_allowed_descendants_lists_only_and_hides_the_rest(self):
        from research_agent.infrastructure.cli import codex

        self.make("work/notes.md", "work/outbox/other/secret.txt", "work/outbox/mine/", "work/outbox/deep/keep/", "work/outbox/deep/drop.txt")
        work, outbox = self.root / "work", self.root / "work/outbox"
        rules = codex._for_bwrap({
            ":root": "deny", str(work): "write", str(outbox): "deny",
            str(outbox / "mine"): "write", str(outbox / "deep/keep"): "write",
        })
        self.assertEqual(rules[str(outbox)], "read")
        self.assertEqual(rules[str(outbox / "other")], "deny")
        self.assertEqual(rules[str(outbox / "mine")], "write")
        self.assertEqual(rules[str(outbox / "deep")], "read")
        self.assertEqual(rules[str(outbox / "deep/drop.txt")], "deny")
        self.assertEqual(rules[str(outbox / "deep/keep")], "write")
        self.assertNotIn(str(work / "notes.md"), rules)

    def test_missing_denies_are_dropped_but_globs_stay(self):
        import tomllib

        from research_agent.infrastructure.cli import codex

        self.make("work/.agents/", "work/.env")
        work = self.root / "work"
        config = tomllib.loads("\n".join(codex._permissions(
            {":root": "deny", str(work): "write", str(work / "runtime"): "deny"},
            protected=(".agents", ".codex", "**/.git"), workspace=work,
        )))
        files = config["permissions"]["slack"]["filesystem"]
        self.assertNotIn(str(work / "runtime"), files)
        self.assertEqual(files[":workspace_roots"], {"**/.env": "deny", "**/.env.*": "deny", ".agents": "deny", "**/.git": "deny"})

