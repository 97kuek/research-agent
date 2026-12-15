"""Linux の常駐プロセスを、実際の CLI や Slack に接続せずに検証する。"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "linux", "Linux の flock と Bash を使う")
class ServiceTest(unittest.TestCase):
    def wait_for(self, path):
        deadline = time.monotonic() + 20
        while not path.exists():
            if time.monotonic() >= deadline:
                self.fail(f"timed out waiting for {path}")
            time.sleep(0.05)

    def test_experiment_survives_cleanup_of_launching_shell_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            command = """
nohup /bin/sh "$1" "$PWD/result.json" -- /bin/sh -c '
    touch running
    for i in $(seq 1 100); do
        if test -e finish; then exit 7; fi
        sleep 0.05
    done
    exit 1
' > run.log 2>&1 < /dev/null &
exec sleep 60
"""
            with subprocess.Popen(["/bin/sh", "-c", command, "launcher", ROOT / "bin/agent-experiment"], cwd=root, start_new_session=True) as shell:
                try:
                    self.wait_for(root / "running")
                finally:
                    os.killpg(shell.pid, signal.SIGKILL)
                    shell.wait(timeout=5)
            (root / "finish").touch()
            self.wait_for(root / "result.json")
            self.assertEqual(json.loads((root / "result.json").read_text()), {"exit_code": 7})

    def test_reload_keeps_experiment_and_rejects_duplicate_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher = shutil.copy(ROOT / "run.sh", root)
            shutil.copy(ROOT / "bin/agent-experiment", root)
            binary = root / ".venv/bin/research-agent"
            binary.parent.mkdir(parents=True)
            binary.write_text("""#!/bin/bash
if [[ ! -e first ]]; then
  nohup /bin/sh ./agent-experiment "$PWD/result.json" -- /bin/bash -c '
    touch running
    until [[ -e second ]]; do sleep 0.05; done
  ' > experiment.log 2>&1 &
  echo "$$" > first
else
  echo "$$" > second
fi
exec sleep 60
""")
            binary.chmod(0o700)
            with subprocess.Popen([launcher], cwd=root, start_new_session=True) as supervisor:
                try:
                    self.wait_for(root / "running")
                    self.wait_for(root / "first")
                    duplicate = subprocess.run([launcher], cwd=root, capture_output=True, timeout=3)
                    self.assertEqual(duplicate.returncode, 75)
                    supervisor.send_signal(signal.SIGHUP)
                    self.wait_for(root / "second")
                    self.wait_for(root / "result.json")
                    self.assertNotEqual((root / "first").read_text(), (root / "second").read_text())
                    self.assertEqual(json.loads((root / "result.json").read_text()), {"exit_code": 0})
                    self.assertEqual((root / "runtime/logs/assistant.log").stat().st_mode & 0o077, 0)
                finally:
                    if supervisor.poll() is None:
                        os.killpg(supervisor.pid, signal.SIGTERM)
                    supervisor.wait(timeout=5)
