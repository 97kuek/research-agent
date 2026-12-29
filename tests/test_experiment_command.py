"""合成スクリプトだけを使い、実験の起動前検査と引数を確認する。"""

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

with (patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      patch("dotenv.load_dotenv"), patch("dotenv.dotenv_values", return_value={})):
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

    def test_direct_invocation_and_content_digest(self):
        for exe in ("python", "python3"):
            with self.subTest(exe=exe):
                argv, digest = self.prepare(f"{exe} train.py --label 'test 1' --device cpu")
                self.assertEqual(argv[0], sys.executable)
                self.assertEqual(digest, hashlib.sha256(self.script.read_bytes()).hexdigest())
                result = subprocess.run(argv, cwd=self.work, check=True, capture_output=True, text=True,
                                        env={"CUDA_VISIBLE_DEVICES": ""}, timeout=5)
                self.assertEqual(result.stdout.strip(), "['--label', 'test 1', '--device', 'cpu']")
        self.script.write_text("print(2)\n")
        self.assertNotEqual(self.prepare()[1], digest)

    def test_module_resolution_does_not_execute_package_code(self):
        package = self.work / "examples"
        package.mkdir()
        (package / "__init__.py").write_text("raise AssertionError('imported')\n")
        for name, filename in (("examples.run", "run.py"), ("examples", "__main__.py")):
            source = package / filename
            source.write_text(f"print('{name}')\n")
            argv, digest = self.prepare(f"python -m {name} --seed 1")
            self.assertEqual(argv[-4:], ["-m", name, "--seed", "1"])
            self.assertEqual(digest, hashlib.sha256(source.read_bytes()).hexdigest())

    def test_requested_environment_is_never_silently_replaced(self):
        with self.assertRaisesRegex(ValueError, "uv run"):
            self.prepare("uv run python train.py")
        with self.assertRaisesRegex(ValueError, ".venv/bin/python"):
            self.prepare(".venv/bin/python train.py")

    def test_recorded_script_and_module_can_be_proposed_again_without_importing_them(self):
        package = self.work / "examples"
        package.mkdir()
        (package / "__init__.py").write_text("raise AssertionError('imported')")
        (package / "demo.py").write_text("raise AssertionError('imported')")
        python = self.work / ".venv/bin/python"
        for venv in (False, True):
            if venv:
                python.parent.mkdir(parents=True)
                python.symlink_to(Path(sys.executable).resolve())
            for command in ("python train.py --label 'test 1'", "python -m examples.demo --device cuda:0"):
                with self.subTest(venv=venv, command=command):
                    argv, digest = self.prepare(command, gpu=2, model="astra")
                    replay = shlex.join(argv)
                    self.assertEqual(self.prepare(replay, gpu=2, model="opus"), (argv, digest))
                    self.assertEqual(self.prepare(replay, gpu=2, model="astra"), (argv, digest))

    def test_recorded_form_still_requires_the_same_interpreter_flags_and_guard(self):
        python = self.work / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        other = self.base / "other"
        other.symlink_to(python.resolve())
        for command in (f"{other} -E -s train.py", f"{sys.executable} -E -s train.py",
                        f"{python} train.py", f"{python} -E train.py", f"{python} -s -E train.py",
                        f"{python} -E -s -E -s train.py", f"{python} -E -s -m http.server",
                        f"{python} -E -s -c pass", f"{python} -E -s ../bad.py",
                        f"{python} -E -s train.py --device cuda:1", f"{python} -E -s train.py; true"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.prepare(command, gpu=0)
        for pattern in ("^python train", "/bin/python -E -s"):
            rules = [{"name": "example", "pattern": pattern, "action": "deny"}]
            with patch.object(commands.guard, "load_rules", return_value=rules), self.assertRaisesRegex(ValueError, "ガード"):
                self.prepare(f"{python} -E -s train.py")

    def test_workspace_interpreter_and_untrusted_replacements(self):
        exe = self.work / ".venv/bin/python"
        exe.parent.mkdir(parents=True)
        exe.symlink_to(Path(sys.executable).resolve())
        self.assertEqual(self.prepare()[0][0], str(exe))
        self.assertEqual(self.prepare(".venv/bin/python train.py")[0][0], str(exe))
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
        for args in ("linked.py", "hard.py", "alias/outside.py", "../outside.py", str(outside),
                     "-m linked", "-m http.server", "-m .train", "-m unknown", "missing.py", "train.py --out=../x",
                     "train.py --config alias/secret", "train.py --data /tmp/x", "train.py --out .git/config",
                     "train.py -o/etc/data", "train.py --data .env", "train.py --out=foo,../bad"):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.prepare("python " + args)

    def test_no_inline_commands_shell_or_dangerous_options(self):
        for command in ("", "python", "python -c 'print(1)'", "python -cdata.py", "python -m", "bash run.sh",
                        "uv run --with x python train.py", "env X=Y python train.py", "python train.py --overwrite",
                        "python train.py --exec bash", "python train.py | cat", "python train.py\necho ok",
                        "python train.py && echo done", "python train.py > /tmp/x", "python train.py $(date)",
                        "python train.py; true", "python train.py \x00", "python train.py '", "python train.py -c x",
                        "python train.py --name s'u'do", "python train.py CUDA_VISIBLE_DEVICES=0"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.prepare(command)

    def test_gpu_is_a_single_logical_device(self):
        for option in ("--device cuda", "--device=cuda:0", "--gpu-id=0", "--gpu 0"):
            self.prepare("python train.py " + option, gpu=3)
            with self.assertRaises(ValueError):
                self.prepare("python train.py " + option)
        for option in ("--device cpu", "--device cuda:1", "--gpu 3", "--gpus 0,1", "--device_ids 1",
                       "--cuda-visible-devices 1", "--gpu=1", "--env CUDA_VISIBLE_DEVICES=1", "--gpu-id"):
            with self.subTest(option=option), self.assertRaises(ValueError):
                self.prepare("python train.py " + option, gpu=3)
        for gpu in (True, -2, "1"):
            with self.assertRaises(ValueError):
                self.prepare(gpu=gpu)

    def test_profiles_and_independent_guard_rules(self):
        for model in ("sonnet", "astra"):
            for override in ({"name": "default"}, {"guard": False}, {"settings": "{}"},
                             {"settings": '{"permissions":{"allow":["Bash"],"deny":["Bash"]}}'}):
                with self.subTest(model=model, override=override), self.assertRaises(ValueError):
                    commands.prepare(replace(self.profile, **override), model, "python train.py", -1)
        gpu = {"name": "gpu", "action": "deny", "pattern": "train"}
        with patch.object(commands.guard, "load_rules", return_value=[gpu]):
            self.prepare(gpu=1)
            with self.assertRaises(ValueError):
                self.prepare()
        for action in ("deny", "approve"):
            other = {"name": "other", "action": action, "pattern": "train"}
            with patch.object(commands.guard, "load_rules", return_value=[gpu, other]), self.assertRaises(ValueError):
                self.prepare(gpu=1)

    def test_both_providers_use_the_same_direct_python_command(self):
        for gpu, args in ((-1, ["--device", "cpu"]), (2, ["--device", "cuda:0"])):
            command = "python train.py " + " ".join(args)
            argv, digest = self.prepare(command, gpu, "sonnet")
            self.assertEqual(argv, [sys.executable, "-E", "-s", "train.py", *args])
            self.assertEqual(self.prepare(command, gpu, "astra"), (argv, digest))
