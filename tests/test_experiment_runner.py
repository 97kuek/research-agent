"""一時作業場の短い CPU 処理で、実験の監視と再起動後の照合を確認する。"""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from src.experiment_runner import inspect_run, launch


class ExperimentRunnerTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = root / "work"
        self.work.mkdir()
        self.folder = root / "experiments" / "id"

    def finished(self):
        deadline = time.monotonic() + 5
        while inspect_run(self.folder) == ("running", None) and time.monotonic() < deadline:
            time.sleep(0.01)
        return inspect_run(self.folder)

    def test_cpu_environment_literal_arguments_and_both_output_streams(self):
        command = """import json, os, sys
print(json.dumps([os.getcwd(), sys.argv[1:], dict(os.environ)]), flush=True)
print("diagnostic", file=sys.stderr)
sys.exit(7)
"""
        args = ["a b", "$HOME", ";", "*.txt"]
        env = dict(LANG="C.UTF-8", CUDA_VISIBLE_DEVICES="all", AGENT_THREAD="thread", RESEARCH_FIGURE_DIR="outside",
                   AGENT_EXPERIMENT_DIR="outside", SLACK_BOT_TOKEN="test", PASSWORD="example", GITHUB_TOKEN="test", PYTHONPATH="other")
        launch(self.folder, self.work, [sys.executable, "-I", "-c", command, *args], None, env)
        self.assertEqual(self.finished(), ("finished", 7))
        line, diagnostic = (self.folder / "output.log").read_text().splitlines()
        cwd, received, child_env = json.loads(line)
        self.assertEqual((cwd, received, diagnostic), (str(self.work), args, "diagnostic"))
        figures = self.folder / "figures"
        outputs = self.folder / "outputs"
        self.assertEqual(child_env, {"LANG": "C.UTF-8", "CUDA_VISIBLE_DEVICES": "",
                                     "AGENT_EXPERIMENT_DIR": str(outputs), "RESEARCH_FIGURE_DIR": str(figures)})
        for directory in (outputs, figures):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_partial_run_directory_is_never_reused(self):
        self.folder.mkdir(parents=True)
        (self.folder / "returncode").write_text("7\n")
        with self.assertRaises(FileExistsError):
            launch(self.folder, self.work, [sys.executable, "-I", "-c", "pass"], None, {})
        self.assertFalse((self.folder / "runner.lock").exists())

    def test_exit_records_must_be_local_and_complete(self):
        self.folder.mkdir(parents=True)
        lock = self.folder / "runner.lock"
        code = self.folder / "returncode"
        lock.touch()
        for value in ("0", "256\n"):
            with self.subTest(value=value):
                code.write_text(value)
                self.assertEqual(inspect_run(self.folder), ("unknown", None))
        code.write_text("-15\n")
        self.assertEqual(inspect_run(self.folder), ("finished", -15))
        for path in (lock, code, self.folder):
            original = path.rename(path.with_suffix(".original"))
            path.symlink_to(original)
            with self.subTest(path=path):
                self.assertEqual(inspect_run(self.folder), ("unknown", None))
            path.unlink()
            original.rename(path)

    def test_uuid_overrides_environment_without_accessing_hardware(self):
        command = "import os; print(os.environ['CUDA_VISIBLE_DEVICES'])"
        uuid = "GPU-00000000-0000-0000-0000-000000000001"
        launch(self.folder, self.work, [sys.executable, "-I", "-c", command], uuid, {"CUDA_VISIBLE_DEVICES": "0,1"})
        self.assertEqual(self.finished(), ("finished", 0))
        self.assertEqual((self.folder / "output.log").read_text().strip(), uuid)

    def test_survives_parent_exit_and_cannot_be_started_twice(self):
        # 呼び出し元の Python が終了してから実験の終了を許可する。
        parent = """import sys
from pathlib import Path
from src.experiment_runner import launch
launch(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:], None, {})
"""
        task = """from pathlib import Path
import time
for _ in range(300):
    if Path("finish").exists():
        print("done")
        break
    time.sleep(0.01)
else:
    raise SystemExit(2)
"""
        argv = [sys.executable, "-I", "-c", task]
        subprocess.run([sys.executable, "-S", "-B", "-c", parent, self.folder, self.work, *argv],
                       cwd=Path(__file__).resolve().parents[1], env={}, check=True, timeout=5)
        self.assertEqual(inspect_run(self.folder), ("running", None))
        with self.assertRaises(FileExistsError):
            launch(self.folder, self.work, argv, None, {})
        (self.work / "finish").touch()
        self.assertEqual(self.finished(), ("finished", 0))
        with self.assertRaises(FileExistsError):
            launch(self.folder, self.work, argv, None, {})
        self.assertEqual((self.folder / "output.log").read_text(), "done\n")
