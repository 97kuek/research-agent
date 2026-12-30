"""合成スクリプトだけを使い、実験の起動前検査と引数を確認する。"""

import json
import os
import py_compile
import shlex
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import bot_case  # noqa: F401  本番設定を読み込む前に仮の設定を使う
from src import experiment_command as commands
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

    def install_venv(self):
        python = self.work / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        return python

    def test_replay_on_another_provider_does_not_import_the_experiment(self):
        package = self.work / "examples"
        package.mkdir()
        (package / "__init__.py").write_text("raise AssertionError('imported')")
        (package / "demo.py").write_text("raise AssertionError('imported')")
        self.install_venv()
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

    def test_recorded_form_still_requires_the_same_interpreter_flags_and_guard(self):
        python = self.install_venv()
        for command in (f"{sys.executable} -E -s train.py", f"{python} -E train.py", f"{python} -E -s -c pass"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.prepare(command, gpu=0)
        for pattern in ("^python train", "/bin/python -E -s"):
            rules = [{"name": "example", "pattern": pattern, "action": "deny"}]
            with patch.object(commands.guard, "load_rules", return_value=rules), self.assertRaisesRegex(ValueError, "ガード"):
                self.prepare(f"{python} -E -s train.py")

    def test_workspace_interpreter_and_untrusted_replacements(self):
        exe = self.install_venv()
        exe.unlink()
        exe.symlink_to("/bin/true")
        with self.assertRaises(ValueError):
            self.prepare()

    def test_rejects_nonlocal_scripts_modules_and_argument_paths(self):
        outside = self.base / "outside.py"
        outside.write_text("pass\n")
        (self.work / "linked.py").symlink_to(self.script)
        (self.work / "alias").symlink_to(self.base)
        (self.work / "hard.py").hardlink_to(outside)
        for args in ("linked.py", "hard.py", "../outside.py", str(outside), "-m http.server",
                     "train.py --config alias/secret", "train.py --data .env", "train.py --out=foo,../bad"):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.prepare("python " + args)

    def test_no_inline_commands_shell_or_dangerous_options(self):
        for command in ("python -cdata.py", "bash run.sh", "uv run python train.py", "python train.py --overwrite",
                        "python train.py && echo done", "python train.py --name s'u'do"):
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
