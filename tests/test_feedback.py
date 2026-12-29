"""Bot の修正案は一時 Git で検証する。GitHub API と外部への push はすべて差し替える。"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SLACK_BOT_TOKEN", "test")
os.environ.setdefault("SLACK_APP_TOKEN", "test")
os.environ.setdefault("ALLOWED_USER_IDS", "test")

from src import feedback, profiles  # noqa: E402


def git(directory, *args):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Example",
         "-c", "user.email=example@example.org", *args], cwd=directory, text=True
    ).strip()


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        private = self.root / "runtime" / "feedback"
        self.work = private / "worktree"
        self.repo = private / "repository.git"
        self.enterContext(patch.multiple(
            feedback, ROOT_DIR=self.root, STATE_FILE=private / "state.json", WORKTREE=self.work,
            REPOSITORY=self.repo, GITHUB_TOKEN="", GITHUB_REPO="",
        ))
        self.api = self.enterContext(patch.object(feedback, "_api", side_effect=AssertionError("外部アクセス")))
        run = feedback._git
        self.pushes = []

        def local(directory, *args):
            if args[0] == "push":
                self.pushes.append(args)
                return ""
            return run(directory, *args)

        self.enterContext(patch.object(feedback, "_git", side_effect=local))
        git(self.root, "init", "-q", "-b", "main")
        (self.root / ".gitignore").write_text("runtime/\n*.tmp\n")
        (self.root / "README.md").write_text("sample\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "Initial")
        self.base = git(self.root, "rev-parse", "HEAD")
        self.private = {"private": True, "full_name": "team/bot"}

    def start(self, remote=False):
        if remote:
            feedback.GITHUB_REPO = "team/bot"
            feedback.GITHUB_TOKEN = "fake"
        self.assertIsNone(feedback.start("C1:1", "https://example.org/秘密"))

    def write(self, name="src/tool.py", text="value = 1\n"):
        path = self.work / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
        return path

    def show(self):
        diff, broken = feedback.proposal()
        self.assertFalse(broken)
        feedback.mark_shown(diff)
        return diff

    def test_only_reviewed_changes_reach_isolated_local_branch(self):
        (self.root / "README.md").write_text("稼働中の編集")
        self.start()
        self.assertEqual((self.work / "README.md").read_text(), "sample\n")
        self.assertEqual(feedback.start("C2:2", "")["thread"], "C1:1")
        self.assertFalse(feedback._allowed("skills/compare/SKILL.md"))
        for name in ("src/tool.py", "tests/test_tool.py", ".agents/skills/compare/SKILL.md",
                     ".agents/skills/compare/assets/paper.mplstyle",
                     ".agents/profiles/feedback.md", "docs/guide.md", "config/.env.example"):
            self.write(name)
        diff = self.show()
        self.assertIn("tests/test_tool.py", diff)
        self.assertNotIn("秘密", diff)
        self.assertFalse(git(self.repo, "branch", "--list"))
        result = feedback.approve()
        self.assertEqual(result["repo"], str(self.repo))
        self.assertTrue(result["branch"].startswith("feedback/"))
        self.assertEqual(git(self.repo, "rev-parse", result["branch"]), result["commit"])
        self.assertEqual(git(self.repo, "rev-parse", result["commit"] + "^"), self.base)
        self.assertNotIn("秘密", git(self.repo, "show", result["commit"]))
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertEqual((self.root / "README.md").read_text(), "稼働中の編集")
        self.assertFalse((self.root / "src").exists())
        self.assertFalse(self.work.exists())
        self.assertIsNone(feedback.pending())
        self.assertFalse(self.pushes)
        self.api.assert_not_called()

    def test_work_dir_and_edit_dir_both_isolated(self):
        profile = feedback.profile(profiles.Profile("base", "private", "{}", work_dir=self.root,
                                                    guard=True, git_sync=True, request_dir=self.root))
        self.assertEqual((profile.work_dir, profile.edit_dir), (self.work, self.work))
        self.assertNotIn("private", profile.prompt)
        self.assertIn(".agents/README.md", profile.prompt)
        self.assertNotIn(".agents/profiles/base/", profile.prompt)
        self.assertFalse(profile.guard or profile.git_sync or profile.request_dir)
        self.assertIn("Bash", json.loads(profile.settings)["permissions"]["deny"])

    def test_no_approval_without_showing_exact_diff(self):
        self.start()
        self.write()
        diff, _ = feedback.proposal()
        with self.assertRaises(RuntimeError):
            feedback.mark_shown(diff[:10])
        with self.assertRaises(RuntimeError):
            feedback.approve()
        feedback.mark_shown(diff)
        feedback.add_request()
        with self.assertRaises(RuntimeError):
            feedback.approve()
        self.show()
        self.write(text="value = 42\n")
        with self.assertRaisesRegex(RuntimeError, "提示後"):
            feedback.approve()
        self.assertFalse(git(self.repo, "branch", "--list"))
        feedback.discard()
        self.assertFalse(self.work.exists())
        self.start()
        self.assertEqual(feedback.proposal(), ("", []))

    def test_hidden_binary_links_and_credentials_are_never_shown(self):
        self.start()
        for name, text in (("runtime/data.txt", "data"), ("config/channels.toml", "x=1"),
                           ("src/private.tmp", "sample"), (".github/workflows/run.yml", "demo"),
                           ("src/hidden.py", "a\0b"), ("src/secret.py", 'API_KEY="example_private_value"'),
                           ("docs/token.md", "ghp_" + "x" * 35)):
            with self.subTest(name=name):
                path = self.write(name, text)
                with self.assertRaises(RuntimeError):
                    feedback.proposal()
                path.unlink()
        (self.work / "docs/link.md").symlink_to(self.root / "README.md")
        with self.assertRaises(RuntimeError):
            feedback.proposal()

    def test_invalid_toml_is_not_approvable(self):
        self.start()
        self.write("pyproject.toml", "[project")
        self.write("src/tool.py", "def :")
        self.write(".agents/skills/example/schema.json", "{")
        diff, broken = feedback.proposal()
        self.assertCountEqual(broken, ["pyproject.toml", "src/tool.py", ".agents/skills/example/schema.json"])
        with self.assertRaises(RuntimeError):
            feedback.mark_shown(diff)

    def test_existing_test_values_are_allowed_only_outside_the_displayed_diff(self):
        name = "tests/test_buttons.py"
        sample = 'cases = [{"token": "invalid"}, {"token": "wrong"}]\n'
        original = sample + "".join(f"value_{i} = {i}\n" for i in range(8))
        (self.root / "tests").mkdir()
        (self.root / name).write_text(original)
        git(self.root, "add", name)
        git(self.root, "commit", "-qm", "Existing button tests")
        self.start()
        self.write(name, original + "added = True\n")
        diff = self.show()
        self.assertIn("+added = True", diff)
        self.assertNotIn("invalid", diff)
        for case, text in (
            ("context", "added = True\n" + original),
            ("deleted", original.removeprefix(sample)),
            ("duplicate", original + sample),
            ("new", original + 'api_key = "private_sample"\n'),
        ):
            with self.subTest(case=case):
                self.write(name, text)
                with self.assertRaisesRegex(RuntimeError, "認証情報"):
                    feedback.proposal()
                self.assertNotIn("review", feedback.pending())

    def test_credential_formats_and_non_test_assignments_still_block_the_whole_file(self):
        files = {"src/tool.py": 'token = "invalid"',
                 "tests/test_app.py": "xapp-" + "x" * 32,
                 "tests/test_notion.py": "ntn_" + "x" * 32,
                 "tests/test_auth.py": "Authorization: Bearer " + "x" * 32}
        for name, value in files.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"# {value}\n" + "# padding\n" * 8)
        git(self.root, "add", *files)
        git(self.root, "commit", "-qm", "Existing credential patterns")
        self.start()
        for name in files:
            with self.subTest(name=name):
                original = (self.root / name).read_text()
                self.write(name, original + "value = 1\n")
                with self.assertRaisesRegex(RuntimeError, "認証情報"):
                    feedback.proposal()
                self.write(name, original)

    def test_forbidden_file_invalidates_previous_review_and_does_not_appear_in_error(self):
        self.start()
        self.write()
        self.show()
        bad = self.write("src/private.py", 'SLACK_BOT_TOKEN = "private_sample"')
        with self.assertRaises(RuntimeError) as error:
            feedback.proposal()
        self.assertNotIn("private_sample", str(error.exception))
        bad.unlink()
        with self.assertRaises(RuntimeError):
            feedback.approve()

    def test_staged_and_ignored_files_are_checked(self):
        self.start()
        self.write("src/private.tmp")
        git(self.work, "add", "--force", "src/private.tmp")
        with self.assertRaises(RuntimeError):
            feedback.proposal()

    def test_changed_worktree_pointer_is_rejected(self):
        self.start()
        self.write(".git", f"gitdir: {self.root / '.git'}\n")
        with self.assertRaises(RuntimeError):
            feedback.proposal()
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.base)

    def test_never_pushes_to_public_wrong_or_changed_destination(self):
        self.start(remote=True)
        self.write()
        self.show()
        for result in ({"private": False, "full_name": "team/bot"}, {"private": True, "full_name": "team/other"}):
            self.api.side_effect = [result]
            with self.assertRaisesRegex(RuntimeError, "非公開"):
                feedback.approve()
        self.api.side_effect = [self.private, {"sha": "other"}]
        with self.assertRaisesRegex(RuntimeError, "基点"):
            feedback.approve()
        feedback.GITHUB_REPO = "team/other"
        with self.assertRaisesRegex(RuntimeError, "設定"):
            feedback.approve()
        self.assertFalse(self.pushes)

    def test_only_approved_private_pr_without_slack_content(self):
        self.start(remote=True)
        self.write()
        self.show()
        self.api.assert_not_called()
        self.assertFalse(self.pushes)
        self.api.side_effect = [self.private, {"sha": self.base}, [], {"number": 7, "html_url": "pr"}]
        result = feedback.approve()
        self.assertEqual(result["url"], "pr")
        self.assertEqual(self.pushes[0][-1], f"{result['commit']}:refs/heads/{result['branch']}")
        self.assertIn("POST", str(self.api.call_args))
        self.assertNotIn("秘密", str(self.api.call_args))
        self.assertNotIn("example.org", str(self.api.call_args))
        self.assertIsNone(feedback.pending())

    def test_retry_verifies_existing_pr_after_response_was_lost(self):
        self.start(remote=True)
        self.write()
        self.show()
        self.api.side_effect = [self.private, {"sha": self.base}, [], TimeoutError()]
        with self.assertRaises(TimeoutError):
            feedback.approve()
        sha = feedback.pending()["commit"]
        self.api.side_effect = [self.private, {"sha": self.base}, [
            {"number": 7, "html_url": "pr", "head": {"sha": sha}, "base": {"ref": "main"}}
        ]]
        self.assertEqual(feedback.approve()["commit"], sha)
        self.assertEqual(len(self.pushes), 1)
