"""承認前のテストには、提案した版と使い捨ての作業場所だけを渡す。"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import proposal_tests


class ProposalTests(unittest.TestCase):
    def test_errors_stop_review_without_relaying_process_output(self):
        for error in (FileNotFoundError("private"), subprocess.TimeoutExpired("private", 30),
                      subprocess.CalledProcessError(1, "private", stderr=b"private")):
            with self.subTest(error=type(error)), patch.object(subprocess, "run", side_effect=error) as run:
                with self.assertRaises(proposal_tests.TestFailure) as failure:
                    proposal_tests.run(Path("."), "a" * 40)
                self.assertNotIn("private", str(failure.exception))
                run.assert_called_once()

    def test_tests_see_the_selected_tree_but_not_the_host(self):
        if not shutil.which("bwrap") or subprocess.run(
            ["bwrap", "--unshare-all", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
             "--symlink", "usr/lib64", "/lib64", "/usr/bin/true"], capture_output=True
        ).returncode:
            self.skipTest("この環境では bubblewrap を起動できません。")
        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        git("init", "-q")
        (repo / "tests").mkdir()
        sample = repo / "tests/test_example.py"
        sample.write_text(f"""import os, socket, unittest
from pathlib import Path

class Example(unittest.TestCase):
    def test_isolated(self):
        self.assertNotIn("GITHUB_TOKEN", os.environ)
        self.assertFalse(Path({str(repo)!r}).exists())
        self.assertFalse(Path("config/.env").exists())
        self.assertFalse(Path(".git").exists())
        self.assertFalse(Path("runtime").exists())
        self.assertTrue(all(name == "lo" for _, name in socket.if_nameindex()))
        with self.assertRaises(OSError):
            Path("tests/test_example.py").write_text("replace")
""")
        git("add", "tests")
        tree = git("write-tree")
        sample.write_text("raise RuntimeError('untrusted output')")
        git("add", "tests")
        with patch.dict(os.environ, GITHUB_TOKEN="dummy"):
            proposal_tests.run(repo, tree)
            with self.assertRaises(proposal_tests.TestFailure) as failure:
                proposal_tests.run(repo, git("write-tree"))
        self.assertNotIn("untrusted output", str(failure.exception))
