"""Claude Code と Codex の起動・再開・実行環境を外部接続なしで確認する。"""

import json
import os
import select
import subprocess
import sys
import tempfile
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import bot_case  # noqa: F401  本番設定を読み込む前に仮の設定を使う
from src import claude, cli, codex, memory_protection, profiles

SESSION = "0199a213-81c0-7800-8aa1-bbab2a035a53"


class StreamTest(unittest.TestCase):
    profile = profiles.Profile("default", "", "{}", Path("."))

    def test_cli_environment_cannot_override_the_gpu_mask_or_restore_bot_tokens(self):
        script = """import json, os
print(json.dumps({k: os.getenv(k) for k in
                  ("CUDA_VISIBLE_DEVICES", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "TMPDIR")}))
"""
        events = []
        extra = {"CUDA_VISIBLE_DEVICES": "2", "SLACK_BOT_TOKEN": "test", "GH_TOKEN": "test"}
        with patch.object(cli, "CLI_ENV", {"CUDA_VISIBLE_DEVICES": "1", "GITHUB_TOKEN": "test",
                                          "SLACK_APP_TOKEN": "test", "TMPDIR": "/tmp"}):
            cli.stream([sys.executable, "-I", "-c", script], "", self.profile, extra, events.append)
        self.assertEqual(events, [{"CUDA_VISIBLE_DEVICES": "", "SLACK_BOT_TOKEN": None, "SLACK_APP_TOKEN": None,
                                   "GH_TOKEN": None, "GITHUB_TOKEN": None, "TMPDIR": "/tmp"}])

    def test_timeout(self):
        with patch.object(cli, "TIMEOUT_SEC", 0.1), self.assertRaises(subprocess.TimeoutExpired):
            cli.stream([sys.executable, "-c", "import time; time.sleep(10)"], "", self.profile, {}, self.fail)

    def test_claude_result_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = Path(tmp, "claude")
            runner.write_text("""#!/usr/bin/env python3
import sys, json
assert sys.argv[sys.argv.index('--resume') + 1] == 's1'
request = sys.stdin.read()
assert request.splitlines()[0] == 'request'
assert request.count('outbox/reply-C1-102.2') == 1
print(json.dumps({'type':'system', 'session_id':'s1'}))
print(json.dumps({'type':'result', 'result':'ok'}))
""")
            runner.chmod(0o700)
            profile = profiles.Profile("default", "instructions", "{}", Path(tmp))
            profile = profiles.with_outbox(profile, Path(tmp, "outbox", "reply-C1-102.2"))
            events = []
            with patch.object(claude, "CLAUDE_BIN", str(runner)):
                reply = claude.run_claude("request", "s1", "haiku", profile, events.append)
            self.assertEqual(reply, ("ok", "s1", False))
            self.assertEqual([e["type"] for e in events], ["system", "result"])


class CodexTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.root / "work"
        self.work.mkdir()
        self.enterContext(patch.object(codex, "CODEX_BIN", "/bin/true"))
        self.profile = profiles.load("default", {"work_dir": str(self.work)})

    def test_resume_is_explicit_and_prompt_is_not_an_argument(self):
        events = []

        def stream(cmd, text, profile, env, receive):
            self.assertEqual(cmd[-3:], ["resume", SESSION, "-"])
            self.assertNotIn("--last", cmd)
            self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6.3-astra")
            self.assertIn('model_reasoning_effort="medium"', cmd)
            self.assertNotIn("非公開", str(cmd))
            self.assertIn("非公開", text)
            self.assertEqual(text.count("outbox/reply-C1-102.2"), 1)
            self.assertIn(self.profile.prompt, text)
            self.assertEqual(profile.work_dir, self.work)
            receive({"type": "thread.started", "thread_id": SESSION})
            receive({"type": "item.completed", "item": {"type": "agent_message", "text": "結果"}})
            receive({"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "経過"}})
            receive({"type": "turn.completed"})
            return 0

        self.profile = profiles.with_outbox(self.profile, self.work / "outbox" / "reply-C1-102.2")
        with patch.object(codex, "stream", stream):
            result = codex.run_codex("非公開", SESSION, "gpt-6.3-astra", self.profile, events.append)
        self.assertEqual(result, ("結果", SESSION, False))
        self.assertEqual(events[0]["session_id"], SESSION)

    def test_partial_turn_does_not_leak_an_error_or_claim_success(self):
        for kind, code in [("turn.failed", 0), ("turn.completed", 1), ("error", 0)]:
            def stream(cmd, text, profile, env, receive):
                self.assertNotIn("resume", cmd)
                receive({"type": "thread.started", "thread_id": SESSION})
                receive({"type": "item.completed", "item": {"type": "agent_message", "text": "途中"}})
                receive({"type": kind, "message": "非公開"})
                return code

            with self.subTest(kind=kind), patch.object(codex, "stream", stream):
                text, session, failed = codex.run_codex("依頼", None, "test", self.profile, lambda e: None)
                self.assertTrue(failed)
                self.assertEqual(session, SESSION)
                self.assertNotIn("非公開", text)
                self.assertNotIn("途中", text)

    def test_only_research_exposes_the_guarded_host_command(self):
        research = profiles.load("research", {"work_dir": str(self.work)})
        env = {"PATH": "/test/bin", "VIRTUAL_ENV": "/test/venv", "HTTPS_PROXY": "dummy-proxy",
               "GITHUB_TOKEN": "hidden", "SLACK_BOT_TOKEN": "hidden", "SERVICE_API_KEY": "hidden"}
        with patch.object(cli, "CLI_ENV", env):
            for profile in (self.profile, research, replace(research, name="custom"),
                            replace(self.profile, name="onboarding", transient=True),
                            replace(self.profile, name="experiment-report", transient=True),
                            replace(self.profile, name="research+feedback")):
                with self.subTest(profile=profile.name):
                    args = codex.command("test", profile, None)
                    options = tomllib.loads("\n".join(args[i+1] for i, arg in enumerate(args) if arg == "-c"))
                    self.assertFalse(options["permissions"]["slack"]["network"]["enabled"])
                    self.assertEqual(options["shell_environment_policy"]["set"]["CUDA_VISIBLE_DEVICES"], "")
                    self.assertEqual(args.count("--ephemeral"), int(profile.transient))
                    if profile.name == "onboarding":
                        self.assertEqual(options["web_search"], "disabled")
                        self.assertNotIn("mcp_servers", options)
                    if profile.guard or profile.name in ("experiment-report", "onboarding"):
                        for flag in ("shell_tool", "unified_exec", "hooks", "plugins"):
                            self.assertEqual(args[args.index(flag) - 1], "--disable")
                    server = options.get("mcp_servers", {}).get("research")
                    if profile is not research:
                        self.assertIsNone(server)
                        continue
                    self.assertEqual(options["approval_policy"], "never")
                    self.assertEqual(options["project_root_markers"], [])
                    self.assertTrue(server["required"])
                    self.assertEqual(server["tool_timeout_sec"], 150)
                    self.assertEqual(server["tools"]["run_command"]["approval_mode"], "approve")
                    self.assertEqual(server["args"], ["-I", "-m", "src.guarded_shell", str(self.work.resolve())])
                    self.assertEqual(set(server["env_vars"]), {"PATH", "VIRTUAL_ENV", "HTTPS_PROXY", "AGENT_THREAD",
                                                               "AGENT_SCOPE", "AGENT_OWNER", "CUDA_VISIBLE_DEVICES"})
                    self.assertNotIn("dummy-proxy", str(args))
                    self.assertNotIn("hidden", str(args))

    def test_isolated_tools_outlive_the_codex_worker_that_started_them(self):
        self.enterContext(patch.object(memory_protection, "_prefix", ()))
        self.enterContext(patch.object(memory_protection, "hidden", ()))
        try:
            memory_protection.protect(self.root / "memory", self.root / "keys", self.root / "dummy.env")
        except (FileNotFoundError, subprocess.CalledProcessError):
            self.skipTest("この環境では bubblewrap を起動できません")
        profile = replace(profiles.load("research", {"work_dir": str(self.work)}), request_dir=self.work)
        args = codex.command("test", profile, None)
        servers = tomllib.loads("\n".join(args[i+1] for i, arg in enumerate(args) if arg == "-c"))["mcp_servers"]
        self.assertEqual(set(servers), {"research", "requests"})
        env = {"PATH": os.defpath, "AGENT_THREAD": "C1:100.1", "AGENT_SCOPE": "test"}

        def ping(proc):
            print('{"jsonrpc":"2.0","id":1,"method":"ping"}', file=proc.stdin, flush=True)
            self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
            self.assertEqual(json.loads(proc.stdout.readline()), {"jsonrpc": "2.0", "id": 1, "result": {}})

        for name, server in servers.items():
            with self.subTest(server=name):
                cmd = [server["command"], *server["args"]]
                with ThreadPoolExecutor(max_workers=1) as worker:
                    future = worker.submit(subprocess.Popen, cmd, env=env, cwd=self.work,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                    proc = self.enterContext(future.result())
                    ping(proc)
                # Codex 本体は動いたまま、起動を担当したスレッドだけが終了した状態。
                ping(proc)
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=5), 0)

    def test_default_can_only_write_outbox_and_see_selected_inputs(self):
        files = self.root / "attachments"
        files.mkdir()
        attachment = files / "data.csv"
        attachment.touch()
        other = self.root / "outside"
        other.touch()
        link = files / "link"
        link.symlink_to(other)
        out = self.work / "outbox" / "100.1"
        profile = profiles.allow_edit(replace(self.profile, attachments=(attachment, other, link)), out)
        with patch.object(codex, "ATTACHMENTS_DIR", files):
            rules = tomllib.loads(codex._filesystem("/bin/true", profile))["permissions"]["slack"]["filesystem"]
        self.assertEqual(rules[":workspace_roots"]["."], "read")
        self.assertEqual(rules[str(out)], "write")
        self.assertEqual(rules[str(attachment)], "read")
        self.assertNotIn(str(other), rules)
        self.assertNotIn(str(link), rules)
