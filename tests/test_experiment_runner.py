"""実験コマンドの検査から実行・監視・再起動後の照合までを一時作業場で確かめる。"""

import json
import os
import py_compile
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from bot_case import install_venv
from src import experiment_command as commands
from src.experiment_runner import inspect_run, launch
from src.profiles import Profile


class ExperimentCommandTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.base / "work"
        self.work.mkdir()
        self.script = self.work / "train.py"
        self.script.write_text("import sys; print(sys.argv[1:])\n")
        self.settings = json.dumps({"permissions": {"allow": ["Bash", "Edit", "Write"]}})
        self.profile = Profile("research", "", self.settings, work_dir=self.work, guard=True)

    def prepare(self, command="python train.py", gpu=-1, model="sonnet"):
        return commands.prepare(self.profile, model, command, gpu)

    def test_replay_on_another_provider_does_not_import_the_experiment(self):
        package = self.work / "examples"
        package.mkdir()
        (package / "__init__.py").write_text("raise AssertionError('imported')")
        (package / "demo.py").write_text("raise AssertionError('imported')")
        install_venv(self.work)
        argv, digest = self.prepare("python -m examples.demo --device cuda:0", gpu=2, model="astra")
        self.assertEqual(self.prepare(shlex.join(argv), gpu=2, model="opus"), (argv, digest))

    def test_module_runs_the_reviewed_source_even_when_cached_bytecode_matches_time_and_size(self):
        self.script.write_text("print('old')\n")
        original = self.script.stat()
        py_compile.compile(str(self.script), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        self.script.write_text("print('new')\n")
        os.utime(self.script, ns=(original.st_atime_ns, original.st_mtime_ns))
        prior = [sys.executable, "-E", "-s", "-m", "train"]
        argv, digest = self.prepare("python -m train")
        self.assertEqual(commands.recorded_argv(argv), prior)
        self.assertEqual(self.prepare(shlex.join(prior)), (argv, digest))
        self.assertEqual(subprocess.check_output(argv, cwd=self.work, env={}, timeout=5), b"new\n")

    def test_recorded_form_rechecks_the_interpreter_flags_and_guard(self):
        python = install_venv(self.work)
        for command in (f"{sys.executable} -E -s train.py", f"{python} -E train.py", f"{python} -E -s -c pass"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.prepare(command, gpu=0)
        for pattern in ("^python train", "/bin/python -E -s"):
            rules = [{"name": "example", "pattern": pattern, "action": "deny"}]
            with patch.object(commands.guard, "load_rules", return_value=rules), self.assertRaisesRegex(ValueError, "ガード"):
                self.prepare(f"{python} -E -s train.py")
        python.unlink()
        python.symlink_to("/bin/true")
        with self.assertRaises(ValueError):
            self.prepare()

    def test_only_local_python_commands_without_unsafe_arguments_are_accepted(self):
        outside = self.base / "outside.py"
        outside.write_text("pass\n")
        (self.work / "linked.py").symlink_to(self.script)
        (self.work / "alias").symlink_to(self.base)
        (self.work / "hard.py").hardlink_to(outside)
        for command in (
            "python linked.py", "python hard.py", "python ../outside.py", f"python {outside}", "python -m http.server",
            "python train.py --config alias/secret", "python train.py --data .env", "python train.py --out=foo,../bad",
            "python -cdata.py", "bash run.sh", "uv run python train.py", "python train.py --overwrite",
            "python train.py && echo done", "python train.py --name s'u'do",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.prepare(command)

    def test_gpu_is_a_single_logical_device(self):
        with self.assertRaises(ValueError):
            self.prepare("python train.py --device cuda")
        for option in ("--device cuda:1", "--gpus 0,1", "CUDA_VISIBLE_DEVICES=1"):
            with self.subTest(option=option), self.assertRaises(ValueError):
                self.prepare("python train.py " + option, gpu=3)

    def test_profiles_and_independent_guard_rules(self):
        for override in ({"guard": False}, {"experiments": False},
                         {"settings": '{"permissions":{"allow":["Bash"],"deny":["Bash"]}}'}):
            with self.subTest(**override), self.assertRaises(ValueError):
                commands.prepare(replace(self.profile, **override), "astra", "python train.py", -1)
        gpu = {"name": "gpu", "action": "deny", "pattern": "train"}
        with patch.object(commands.guard, "load_rules", return_value=[gpu]):
            self.prepare(gpu=1)
            with self.assertRaises(ValueError):
                self.prepare()
        for action in ("deny", "approve"):
            other = {"name": "other", "action": action, "pattern": "train"}
            with patch.object(commands.guard, "load_rules", return_value=[gpu, other]), self.assertRaises(ValueError):
                self.prepare(gpu=1)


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

    def test_gpu_binding_survives_parent_exit_and_cannot_be_started_twice(self):
        uuid = "GPU-00000000-0000-0000-0000-000000000001"
        # 呼び出し元の Python が終了してから実験の終了を許可する。
        parent = """import sys
from pathlib import Path
from src.experiment_runner import launch
launch(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[4:], sys.argv[3], {"CUDA_VISIBLE_DEVICES": "0,1"})
"""
        task = """from pathlib import Path
import os, time
for _ in range(300):
    if Path("finish").exists():
        print(os.environ["CUDA_VISIBLE_DEVICES"])
        break
    time.sleep(0.01)
else:
    raise SystemExit(2)
"""
        argv = [sys.executable, "-I", "-c", task]
        subprocess.run([sys.executable, "-S", "-B", "-c", parent, self.folder, self.work, uuid, *argv],
                       cwd=Path(__file__).resolve().parents[1], env={}, check=True, timeout=5)
        self.assertEqual(inspect_run(self.folder), ("running", None))
        with self.assertRaises(FileExistsError):
            launch(self.folder, self.work, argv, None, {})
        (self.work / "finish").touch()
        self.assertEqual(self.finished(), ("finished", 0))
        with self.assertRaises(FileExistsError):
            launch(self.folder, self.work, argv, None, {})
        self.assertEqual((self.folder / "output.log").read_text().strip(), uuid)
