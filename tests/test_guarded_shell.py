"""Codex の MCP コマンド実行と Slack の承認。一時作業場の模擬コマンドだけを使う。"""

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


def call(args):
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run_command", "arguments": args}}


class GuardedShellTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.work = self.root / "work"
        self.work.mkdir()
        # PATH はこのフォルダだけに限定し、実機や外部サービスは使わない。
        self.env = {"LANG": "C.UTF-8", "PATH": str(self.root), "CUDA_VISIBLE_DEVICES": "1",
                    "AGENT_THREAD": THREAD, "AGENT_SCOPE": "scope", "AGENT_OWNER": "U1", "AGENT_RUNTIME": str(self.root),
                    "VIRTUAL_ENV": str(self.work / ".venv"), "HTTPS_PROXY": "dummy",
                    "PASSWORD": "dummy", "SLACK_BOT_TOKEN": "dummy", "SLACK_APP_TOKEN": "dummy",
                    "GITHUB_TOKEN": "dummy", "GH_TOKEN": "dummy", "SERVICE_API_KEY": "dummy"}
        self.enterContext(mock.patch.dict(os.environ, self.env, clear=True))
        executable = self.root / "nvidia-smi"
        executable.write_text(
            f"#!{sys.executable} -I\n"
            "import json, os, sys, time\n"
            "if sys.argv[-1] == 'wait': time.sleep(10)\n"
            "if sys.argv[-1] == 'long': print('x' * 1_000_000); sys.exit(0)\n"
            "print(json.dumps([sys.argv, os.getcwd(), os.getuid(), dict(os.environ)]))\n"
            "sys.exit(7 if sys.argv[-1] == 'fail' else 0)\n"
        )
        executable.chmod(0o700)
        self.enterContext(mock.patch.multiple(
            approvals, RUNTIME_DIR=self.root, STATE_FILE=self.root / "approvals.json",
            LOCK_FILE=self.root / "approvals.lock", LOG_FILE=self.root / "guard.log",
        ))

    def run_tool(self, command):
        return guarded_shell.run_command(command, self.work, THREAD)

    def test_denied_or_unapproved_commands_never_reach_bash(self):
        with mock.patch.object(guarded_shell, "_execute") as execute:
            self.assertTrue(self.run_tool("sudo true")["isError"])
            self.assertTrue(self.run_tool("git push")["isError"])
            execute.assert_not_called()
            request, = approvals.pending(THREAD)
            self.assertEqual(approvals.approve(THREAD, [request["id"]], owner="U1"), [])
            self.assertFalse(approvals.consume(THREAD, "git push"))
            approvals.approve(THREAD, [request["id"]], owner="U1", button=True)
            self.assertTrue(self.run_tool("git push origin")["isError"])
            execute.assert_not_called()
            self.run_tool("git push")
            self.assertTrue(self.run_tool("git push")["isError"])
            execute.assert_called_once_with("git push", self.work)
        log = [json.loads(line)["verdict"] for line in approvals.LOG_FILE.read_text().splitlines()]
        self.assertEqual(log, ["deny", "pending", "pending", "approved", "pending"])

    def test_old_grants_without_button_confirmation_are_invalidated(self):
        grants = [{"hash": approvals._digest("git push"), "owner": "U1", "until": 2**40}]
        approvals.STATE_FILE.write_text(json.dumps({THREAD: {"pending": [], "granted": grants}}))
        self.assertFalse(approvals.consume(THREAD, "git push"))

    def test_owner_is_required_to_request_withdraw_approve_and_use_a_grant(self):
        with mock.patch.dict(os.environ, AGENT_OWNER=""):
            self.assertTrue(self.run_tool("git push")["isError"])
            self.assertFalse(approvals.pending(THREAD))
        rid = approvals.request(THREAD, "git push", "push")
        with mock.patch.dict(os.environ, AGENT_OWNER="U2"):
            self.assertTrue(self.run_tool(f"agent-approval --withdraw {rid}")["isError"])
            self.assertEqual(approvals.approve(THREAD, [rid], owner="U2", button=True), [])
        self.assertEqual(len(approvals.approve(THREAD, [rid], owner="U1", button=True)), 1)
        with mock.patch.dict(os.environ, AGENT_OWNER="U2"):
            self.assertFalse(approvals.consume(THREAD, "git push"))
        self.assertTrue(approvals.consume(THREAD, "git push"))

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

    def test_stdio_runs_directly_in_the_fixed_workspace_with_filtered_environment(self):
        command = "nvidia-smi --query-gpu=index,uuid --format=csv"
        requests = [
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            call({"command": command}),
        ]
        result = subprocess.run(
            [sys.executable, "-I", "-m", "src.guarded_shell", self.work],
            input="".join(json.dumps(req) + "\n" for req in requests), text=True, capture_output=True, check=True,
            cwd=self.root, env=self.env, timeout=10,
        )
        init, listing, reply = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(listing["result"]["tools"], [guarded_shell.TOOL])
        self.assertFalse(reply["result"]["isError"])
        argv, cwd, uid, env = json.loads(reply["result"]["content"][0]["text"].split("\n", 1)[1])
        self.assertEqual(argv, [str(self.root / "nvidia-smi"), "--query-gpu=index,uuid", "--format=csv"])
        self.assertEqual((cwd, uid), (str(self.work), os.getuid()))
        self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "")
        for name in ("LANG", "PATH", "VIRTUAL_ENV", "HTTPS_PROXY"):
            self.assertEqual(env[name], self.env[name])
        for name in ("AGENT_THREAD", "AGENT_SCOPE", "AGENT_OWNER", "AGENT_RUNTIME", "PASSWORD", "SLACK_BOT_TOKEN",
                     "SLACK_APP_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "SERVICE_API_KEY"):
            self.assertNotIn(name, env)

    def test_gpu_assignment_still_requires_the_experiment_button(self):
        with mock.patch.object(guarded_shell, "_execute") as execute:
            result = self.run_tool("CUDA_VISIBLE_DEVICES=0 python train.py")
            self.assertTrue(result["isError"])
            self.assertIn("propose_experiment", result["content"][0]["text"])
            self.assertFalse(approvals.pending(THREAD))
            execute.assert_not_called()

    def test_missing_rules_do_not_fall_back_to_a_shell(self):
        marker = self.work / "must-not-exist"
        with mock.patch.object(guarded_shell, "RULES", self.root / "missing"):
            response = guarded_shell.handle(call({"command": f"echo failed > {marker}"}), self.run_tool)
        self.assertTrue(response["result"]["isError"])
        self.assertFalse(marker.exists())

    def test_missing_scope_cannot_start_server(self):
        result = subprocess.run(
            [sys.executable, "-I", "-m", "src.guarded_shell", self.work],
            env={**self.env, "AGENT_SCOPE": ""}, input="", text=True, cwd=self.root,
            capture_output=True, timeout=5,
        )
        self.assertNotEqual(result.returncode, 0)

    def test_nonzero_exit_and_timeout(self):
        failure = self.run_tool("nvidia-smi fail")
        self.assertTrue(failure["isError"])
        self.assertIn("終了コード 7", failure["content"][0]["text"])
        with mock.patch.object(guarded_shell, "TIMEOUT_SEC", 0.1):
            timeout = self.run_tool("nvidia-smi wait")
        self.assertTrue(timeout["isError"])
        self.assertIn("中断", timeout["content"][0]["text"])

    def test_long_output_is_drained_and_truncated(self):
        result = self.run_tool("nvidia-smi long")
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        self.assertEqual(text.count("x"), guarded_shell.OUTPUT_LIMIT)
        self.assertIn("省略", text)
