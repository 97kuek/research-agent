"""Codex の引数・イベント・権限を外部 API なしで確認する。"""

import os
import tempfile
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from src import codex, profiles
from src.request_tools import NAMES, READER_KEY

SESSION = "0199a213-81c0-7800-8aa1-bbab2a035a53"


class CodexTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.root / "work"
        self.work.mkdir()
        self.enterContext(patch.object(codex, "CODEX_BIN", "/bin/true"))
        self.profile = profiles.load("default", {"work_dir": str(self.work)})

    def test_resume_is_explicit_and_prompt_is_not_an_argument(self):
        events = []

        def stream(cmd, text, cwd, env, receive):
            self.assertEqual(cmd[-3:], ["resume", SESSION, "-"])
            self.assertNotIn("--last", cmd)
            self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6.3-astra")
            self.assertIn('model_reasoning_effort="medium"', cmd)
            self.assertNotIn("非公開", str(cmd))
            self.assertIn("非公開", text)
            self.assertIn(self.profile.prompt, text)
            self.assertEqual(cwd, self.work)
            receive({"type": "thread.started", "thread_id": SESSION})
            receive({"type": "item.completed", "item": {"type": "agent_message", "text": "結果"}})
            receive({"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "経過"}})
            receive({"type": "turn.completed"})
            return 0

        with patch.object(codex, "stream", stream):
            result = codex.run_codex("非公開", SESSION, "gpt-6.3-astra", self.profile, events.append)
        self.assertEqual(result, ("結果", SESSION, False))
        self.assertEqual(events[0]["session_id"], SESSION)

    def test_partial_turn_does_not_leak_an_error_or_claim_success(self):
        for kind, code in [("turn.failed", 0), ("turn.completed", 1), ("error", 0)]:
            def stream(cmd, text, cwd, env, receive):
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

    def test_guard_has_no_direct_shell(self):
        profile = profiles.load("research", {"work_dir": str(self.work)})
        cmd = codex.command("test", profile, None)
        self.assertIn("approval_policy=\"never\"", cmd)
        for flag in ["shell_tool", "unified_exec", "hooks", "plugins"]:
            self.assertEqual(cmd[cmd.index(flag)-1], "--disable")
        settings = tomllib.loads("\n".join(cmd[i+1] for i, arg in enumerate(cmd) if arg == "-c"))
        server = settings["mcp_servers"]["research"]
        self.assertIn("src.guarded_shell", server["args"])
        self.assertTrue(server["required"])
        self.assertEqual(server["tool_timeout_sec"], 150)
        self.assertIn("AGENT_SCOPE", server["env_vars"])
        self.assertEqual(settings["project_root_markers"], [])
        self.assertEqual(server["tools"]["run_command"]["approval_mode"], "approve")
        self.assertFalse(settings["permissions"]["slack"]["network"]["enabled"])

    def test_request_server_only_inherits_the_reader_key_for_research_and_reports(self):
        folder = self.root / '実験 "比較" 🧪'
        for name, guard, readable in (("default", False, False), ("research", False, False),
                                      ("research", True, True), ("experiment-report", False, True)):
            with self.subTest(name=name, guard=guard):
                profile = replace(self.profile, name=name, guard=guard, request_dir=folder,
                                  settings='{"permissions":{"allow":["Bash"]}}')
                cmd = codex.command("test", profile, None)
                settings = tomllib.loads("\n".join(cmd[i+1] for i, arg in enumerate(cmd) if arg == "-c"))
                server = settings["mcp_servers"]["requests"]
                self.assertEqual(server["args"], ["-I", "-m", "src.request_tools", str(folder)])
                self.assertTrue(server["required"])
                self.assertEqual(server.get("env_vars"), [READER_KEY] if readable else None)
                self.assertEqual(server["tools"], {tool: {"approval_mode": "approve"} for tool in NAMES})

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

    def test_invalid_session_or_workspace_is_not_used(self):
        with self.assertRaises(ValueError):
            codex.command("test", self.profile, "--last")
        with self.assertRaises(ValueError):
            codex.command("test", replace(self.profile, work_dir=codex.ROOT_DIR), None)
