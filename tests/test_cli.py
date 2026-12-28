"""外部アカウントを使わず CLI の標準入出力と中断処理を確認する。"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from src import cli, claude, profiles


class StreamTest(unittest.TestCase):
    def test_stream_filters_credentials_and_bad_lines(self):
        script = """
import sys, os, json
print('noise')
print('[]')
print(json.dumps(dict(text=sys.stdin.read(), arg=sys.argv[1:], token=os.getenv('SLACK_BOT_TOKEN'))))
"""
        events = []
        body = "--flag\n依頼" * 20000
        code = cli.stream([sys.executable, "-c", script], body, ".", {}, events.append)
        self.assertEqual(code, 0)
        self.assertEqual(events, [{"arg": [], "text": body, "token": None}])

    def test_timeout(self):
        with patch.object(cli, "TIMEOUT_SEC", 0.1), self.assertRaises(subprocess.TimeoutExpired):
            cli.stream([sys.executable, "-c", "import time; time.sleep(10)"], "", ".", {}, self.fail)

    def test_claude_result_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = Path(tmp, "claude")
            runner.write_text("""#!/usr/bin/env python3
import sys, json
assert sys.argv[sys.argv.index('--resume') + 1] == 's1'
assert sys.stdin.read() == 'request'
print(json.dumps({'type':'system', 'session_id':'s1'}))
print(json.dumps({'type':'result', 'result':'ok'}))
""")
            runner.chmod(0o700)
            profile = profiles.Profile("default", "instructions", "{}", Path(tmp))
            events = []
            with patch.object(claude, "CLAUDE_BIN", str(runner)):
                reply = claude.run_claude("request", "s1", "haiku", profile, events.append)
            self.assertEqual(reply, ("ok", "s1", False))
            self.assertEqual([e["type"] for e in events], ["system", "result"])
