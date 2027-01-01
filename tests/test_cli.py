"""外部アカウントを使わず CLI の標準入出力と中断処理を確認する。"""

import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import bot_case  # noqa: F401  本番設定を読み込む前に仮の設定を使う
from src import cli, claude, profiles


class StreamTest(unittest.TestCase):
    def test_cli_environment_cannot_override_the_gpu_mask_or_restore_bot_tokens(self):
        script = """import json, os
print(json.dumps({k: os.getenv(k) for k in
                  ("CUDA_VISIBLE_DEVICES", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "TMPDIR")}))
"""
        events = []
        extra = {"CUDA_VISIBLE_DEVICES": "2", "SLACK_BOT_TOKEN": "test", "GH_TOKEN": "test"}
        with patch.object(cli, "CLI_ENV", {"CUDA_VISIBLE_DEVICES": "1", "GITHUB_TOKEN": "test",
                                          "SLACK_APP_TOKEN": "test", "TMPDIR": "/tmp"}):
            cli.stream([sys.executable, "-I", "-c", script], "", ".", extra, events.append)
        self.assertEqual(events, [{"CUDA_VISIBLE_DEVICES": "", "SLACK_BOT_TOKEN": None, "SLACK_APP_TOKEN": None,
                                   "GH_TOKEN": None, "GITHUB_TOKEN": None, "TMPDIR": "/tmp"}])

    def test_timeout(self):
        with patch.object(cli, "TIMEOUT_SEC", 0.1), self.assertRaises(subprocess.TimeoutExpired):
            cli.stream([sys.executable, "-c", "import time; time.sleep(10)"], "", ".", {}, self.fail)
        cancel = threading.Event()
        script = "import time; print('{}', flush=True); time.sleep(2)"
        with self.assertRaises(subprocess.TimeoutExpired):
            cli.stream([sys.executable, "-c", script], "", ".", {}, lambda _: cancel.set(), cancel=cancel)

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
