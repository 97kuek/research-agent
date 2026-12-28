"""Codex の MCP コマンド実行と Slack の承認。実際のコマンドは実行しない。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import approvals, guarded_shell

THREAD = "C1:100.1"
RULES = Path(__file__).resolve().parents[1] / ".agents/profiles/research/guard.toml"
PERMISSIONS = 'permissions.slack.filesystem={":workspace_roots"="write"}'


def call(args):
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run_command", "arguments": args}}


class GuardedShellTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.codex = self.root / "codex"
        self.codex.write_text(
            f"#!{sys.executable} -I\n"
            "import json, os, sys, time\n"
            "if sys.argv[-1] == 'wait': time.sleep(10)\n"
            "if sys.argv[-1] == 'long': print('x' * 1_000_000); sys.exit(0)\n"
            "print(json.dumps([sys.argv, os.getcwd(), sorted(os.environ)]))\n"
            "sys.exit(7 if sys.argv[-1] == 'fail' else 0)\n"
        )
        self.codex.chmod(0o700)
        self.enterContext(mock.patch.multiple(
            approvals, RUNTIME_DIR=self.root, STATE_FILE=self.root / "approvals.json",
            LOCK_FILE=self.root / "approvals.lock", LOG_FILE=self.root / "guard.log",
        ))

    def run_tool(self, command):
        return guarded_shell.run_command(command, RULES, str(self.codex), PERMISSIONS, THREAD)

    def test_denied_or_unapproved_commands_never_reach_the_sandbox(self):
        with mock.patch.object(guarded_shell, "_execute") as execute:
            self.assertTrue(self.run_tool("sudo true")["isError"])
            self.assertTrue(self.run_tool("git push")["isError"])
            execute.assert_not_called()
            request, = approvals.pending(THREAD)
            approvals.approve(THREAD, [request["id"]])
            self.assertTrue(self.run_tool("git push origin")["isError"])
            execute.assert_not_called()
            self.run_tool("git push")
            self.assertTrue(self.run_tool("git push")["isError"])
            execute.assert_called_once()
        log = [json.loads(line)["verdict"] for line in approvals.LOG_FILE.read_text().splitlines()]
        self.assertEqual(log, ["deny", "pending", "pending", "approved", "pending"])

    def test_withdraw_is_limited_to_this_thread_and_exact_syntax(self):
        own = approvals.request(THREAD, "git push", "push")
        other = approvals.request("C2:200", "git push", "push")
        command = f"agent-approval --withdraw {own} {other}"
        with mock.patch.object(guarded_shell, "_execute") as execute:
            self.run_tool(command + " && echo done")
            execute.assert_called_once()
            self.assertTrue(approvals.pending(THREAD))
            self.assertTrue(self.run_tool(command)["isError"])
            execute.assert_called_once()
        self.assertFalse(approvals.pending(THREAD))
        self.assertEqual(approvals.pending("C2:200")[0]["id"], other)

    def test_only_command_is_accepted_and_notifications_do_not_execute(self):
        run = mock.Mock()
        for args in ({}, {"command": 1}, {"command": " "}, {"command": "x", "cwd": "/"}, {"command": "x", "env": {}}):
            self.assertEqual(guarded_shell.handle(call(args), run)["error"]["code"], -32602)
        request = call({"command": "true"})
        del request["id"]
        self.assertIsNone(guarded_shell.handle(request, run))
        run.assert_not_called()

    def test_stdio_uses_the_fixed_sandbox_and_drops_environment_secrets(self):
        command = "echo 'a b'\necho done"
        requests = [
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            call({"command": command}),
        ]
        result = subprocess.run(
            [sys.executable, "-I", "-m", "src.guarded_shell", RULES, self.codex, PERMISSIONS],
            input="".join(json.dumps(req) + "\n" for req in requests), text=True, capture_output=True, check=True,
            cwd=self.root, env={"AGENT_THREAD": THREAD, "AGENT_RUNTIME": str(self.root), "LANG": "C.UTF-8", "PASSWORD": "dummy"},
            timeout=10,
        )
        init, listing, reply = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(listing["result"]["tools"], [guarded_shell.TOOL])
        self.assertFalse(reply["result"]["isError"])
        argv, cwd, env = json.loads(reply["result"]["content"][0]["text"].split("\n", 1)[1])
        self.assertEqual(argv, [str(self.codex), "sandbox", "-P", "slack", "-c", PERMISSIONS, "--", "/bin/bash", "-c", command])
        self.assertEqual(cwd, str(self.root))
        self.assertEqual(env, ["LANG"])

    def test_missing_sandbox_does_not_fall_back_to_a_shell(self):
        self.codex.unlink()
        marker = self.root / "must-not-exist"
        response = guarded_shell.handle(call({"command": f"touch {marker}"}), self.run_tool)
        self.assertTrue(response["result"]["isError"])
        self.assertFalse(marker.exists())

    def test_nonzero_exit_and_timeout(self):
        failure = self.run_tool("fail")
        self.assertTrue(failure["isError"])
        self.assertIn("終了コード 7", failure["content"][0]["text"])
        with mock.patch.object(guarded_shell, "TIMEOUT_SEC", 0.1):
            timeout = self.run_tool("wait")
        self.assertTrue(timeout["isError"])
        self.assertIn("中断", timeout["content"][0]["text"])

    def test_long_output_is_drained_and_truncated(self):
        result = self.run_tool("long")
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        self.assertEqual(text.count("x"), guarded_shell.OUTPUT_LIMIT)
        self.assertIn("省略", text)
