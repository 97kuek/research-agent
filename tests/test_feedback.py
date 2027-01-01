"""Bot の修正案は一時 Git で検証する。GitHub API と外部への push はすべて差し替える。"""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bot_case  # noqa: F401  本番設定を読み込む前に仮の設定を使う
from src import deployment, feedback, profiles, proposal_tests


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
        profile = feedback.profile(profiles.Profile("base", "private", "{}", work_dir=self.root,
                                                    guard=True, request_dir=self.root))
        self.assertEqual((profile.work_dir, profile.edit_dir), (self.work, self.work))
        self.assertNotIn("private", profile.prompt)
        self.assertFalse(profile.guard or profile.request_dir)
        self.assertIn("Bash", json.loads(profile.settings)["permissions"]["deny"])
        self.assertEqual((self.work / "README.md").read_text(), "sample\n")
        self.assertEqual(feedback.start("C2:2", "")["thread"], "C1:1")
        self.write()
        diff = self.show()
        self.assertIn("src/tool.py", diff)
        self.assertNotIn("秘密", diff)
        self.assertFalse(git(self.repo, "branch", "--list"))
        result = feedback.approve()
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

    def test_cleanup_failure_retains_saved_branch_and_next_request_starts_clean(self):
        self.start()
        self.write()
        self.show()
        with patch.object(feedback, "_remove", side_effect=RuntimeError), self.assertLogs(feedback.log, "WARNING"):
            result = feedback.approve()
        self.assertIsNone(feedback.pending())
        self.assertEqual(git(self.repo, "rev-parse", result["branch"]), result["commit"])
        self.assertTrue(self.work.exists())
        self.start()
        self.assertFalse((self.work / "src/tool.py").exists())
        self.assertEqual(git(self.repo, "rev-parse", result["branch"]), result["commit"])

    def test_changing_admin_channel_keeps_previous_work_separate(self):
        self.start()  # 旧版の共通フォルダで確認中の修正案
        self.write(text="previous = 1\n")
        self.show()
        original = feedback.pending()
        with patch.object(feedback.config, "ADMIN_CHANNEL_ID", "C2"):
            self.assertIsNone(feedback.pending())
            self.assertIsNone(feedback.start("C2:2", ""))
            current = feedback.profile(profiles.Profile("base", "", "{}")).work_dir
            self.assertFalse((current / "src/tool.py").exists())
            (current / "README.md").write_text("new draft")
            self.assertNotIn("previous", self.show())
            self.assertEqual(feedback.start("C2:3", "")["thread"], "C2:2")
            feedback.discard(reviewed=True)
            self.assertFalse(current.exists())
        with patch.object(feedback.config, "ADMIN_CHANNEL_ID", "C1"):
            self.assertEqual(feedback.pending(), original)
            self.assertIn("previous = 1", feedback.approve()["diff"])
            self.assertFalse(self.work.exists())
            self.assertIsNone(feedback.pending())

    def test_deploy_requires_new_review_and_tests_before_approval(self):
        self.start(remote=True)
        self.write()
        self.show()
        with patch.object(feedback.config, "GITHUB_DEPLOY", "public"):
            with self.assertRaisesRegex(RuntimeError, "設定"):
                feedback.approve(owner="U1")
            self.api.assert_not_called()
            feedback.discard()
            self.start(remote=True)
            self.write()
            with patch.object(proposal_tests, "run", side_effect=proposal_tests.TestFailure("失敗")):
                with self.assertRaises(proposal_tests.TestFailure):
                    feedback.proposal()
            with self.assertRaisesRegex(RuntimeError, "提示"):
                feedback.approve(owner="U1")
            for name in ("pyproject.toml", "src/startup.py", "src/deployment.py"):
                self.write(name, 'name="changed"')
                with self.assertRaisesRegex(feedback.UnsupportedChange, "依存関係"):
                    feedback.proposal()
                (self.work / name).unlink()
            self.assertFalse(self.pushes)

    def test_approved_tree_is_installed_only_after_the_worker_stops(self):
        git(self.root, "remote", "add", "origin", "git@github.com:team/bot.git")
        self.enterContext(patch.multiple(deployment, ROOT=self.root, PLAN=self.root / "runtime/deployment.json"))
        self.enterContext(patch.object(feedback.config, "GITHUB_DEPLOY", "public"))
        self.start(remote=True)
        self.write()
        with patch.object(proposal_tests, "run") as check:
            self.show()
            p = feedback.pending()
            tree = p["review"]["tree"]
            check.assert_called_once_with(self.repo, tree)
        repo = dict(full_name="team/bot", visibility="public", private=False)
        confirm = Mock()
        action = dict(owner="U1", card_ts="1.2", confirm=confirm)
        (self.root / "extra.txt").write_text("local")
        with self.assertRaisesRegex(deployment.Stopped, "作業中"):
            feedback.approve(**action)
        self.api.assert_not_called()
        (self.root / "extra.txt").unlink()
        head, main = {}, {"sha": self.base}
        pr = dict(number=12, html_url="https://github.com/team/bot/pull/12", state="open", draft=False,
                  head=head, base=dict(repo=repo, ref="main", sha=self.base), merged=False)

        def api(method, path, body=None):
            if path == "":
                return repo
            if path.startswith("/pulls?"):
                return []
            if path == "/commits/main":
                return main
            if path == "/pulls" and method == "POST":
                head.update(repo=repo, ref=p["branch"], sha=feedback.pending()["commit"])
                return pr
            if path == "/pulls/12":
                return pr
            if path.startswith("/actions/"):
                run = dict(id=1, event="pull_request", path=".github/workflows/ci.yml", head_repository=repo,
                           head_branch=head["ref"], head_sha=head["sha"], pull_requests=[pr],
                           status="completed", conclusion="success")
                return {"workflow_runs": [run]}
            if method == "PUT" and path == "/pulls/12/merge":
                sha = git(self.repo, "commit-tree", tree, "-p", self.base, "-p", head["sha"], "-m", "Merge")
                git(self.repo, "update-ref", "refs/heads/main", sha)
                main.update(sha=sha, parents=[{"sha": self.base}, head], commit={"tree": {"sha": tree}})
                return dict(merged=True, sha=sha)
            self.fail(path)

        local = feedback._git.side_effect

        def fetch(directory, *args):
            if directory == self.root and args[0] == "fetch":
                return git(self.root, "fetch", "-q", str(self.repo), args[-1])
            return local(directory, *args)

        self.api.side_effect = api
        feedback._git.side_effect = fetch
        result = feedback.approve(**action)
        self.assertEqual(result["status"], "deploying")
        self.assertEqual(confirm.call_count, 3)
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertIsNone(feedback.pending())
        plan = deployment.switch()
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), main["sha"])
        self.assertEqual(git(self.root, "write-tree"), tree)
        with self.assertRaises(deployment.Stopped):
            deployment.switch()
        deployment.restore(plan)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertEqual(git(self.root, "rev-parse", "main"), main["sha"])

    def test_no_approval_without_showing_exact_diff(self):
        self.start()
        self.write(text="return 42\n")
        self.assertEqual(feedback.proposal()[1], ["src/tool.py"])
        self.assertNotIn("review", feedback.pending())
        self.write()
        diff, _ = feedback.proposal()
        with self.assertRaises(RuntimeError):
            feedback.mark_shown(diff[:10])
        with self.assertRaises(RuntimeError):
            feedback.approve()
        feedback.mark_shown(diff)
        feedback.proposal()
        self.assertTrue(feedback.pending()["review"]["shown"])
        self.write(text="value = 2\n")
        feedback.proposal()
        with self.assertRaises(RuntimeError):
            feedback.approve()
        self.show()
        self.write(text="value = 42\n")
        with self.assertRaisesRegex(RuntimeError, "提示後"):
            feedback.approve()
        with self.assertRaisesRegex(RuntimeError, "提示後"):
            feedback.discard(reviewed=True)
        self.assertFalse(git(self.repo, "branch", "--list"))
        feedback.discard()
        self.assertFalse(self.work.exists())

    def test_hidden_binary_links_and_credentials_are_never_shown(self):
        self.start()
        for name, text in (("runtime/data.txt", "data"), ("config/channels.toml", "x=1"),
                           ("src/hidden.py", "a\0b"), ("src/secret.py", 'API_KEY="example_private_value"'),
                           ("docs/key.md", "ghp_" + "x" * 35)):
            with self.subTest(name=name):
                path = self.write(name, text)
                with self.assertRaises(RuntimeError) as blocked:
                    feedback.proposal()
                self.assertNotIn(text, str(blocked.exception))
                path.unlink()
        (self.work / "docs/link.md").symlink_to(self.root / "README.md")
        with self.assertRaises(RuntimeError):
            feedback.proposal()

    def test_slide_files_must_be_tracked_edits_and_reviewed_as_a_diff(self):
        assets = Path(".agents/skills/slides/assets")
        (self.root / assets).mkdir(parents=True)
        names = ["template.html", "components.html", "check.js"]
        for name in names:
            (self.root / assets / name).write_text("original\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "Add slide sources")
        self.start()
        for name in names:
            self.write(assets / name, "updated\n")
        diff = self.show()
        for name in names:
            self.assertIn(name, diff)
        extra = self.write(assets / "other.js")
        with self.assertRaisesRegex(feedback.UnsupportedChange, "JavaScript"):
            feedback.proposal()
        extra.unlink()
        (self.work / assets / "template.html").unlink()
        with self.assertRaisesRegex(feedback.UnsupportedChange, "template.html"):
            feedback.proposal()
        self.assertNotIn("review", feedback.pending())
        self.write(assets / "template.html", 'API_KEY="example_private_value"')
        with self.assertRaisesRegex(feedback.UnsupportedChange, "認証情報"):
            feedback.proposal()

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
            ("new", original + 'api_key = "private_sample"\n'),
        ):
            with self.subTest(case=case):
                self.write(name, text)
                with self.assertRaisesRegex(feedback.UnsupportedChange, "認証情報"):
                    feedback.proposal()
                self.assertNotIn("review", feedback.pending())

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
        self.api.side_effect = [self.private, [], {"sha": "other"}]
        with self.assertRaisesRegex(RuntimeError, "基点"):
            feedback.approve()
        feedback.GITHUB_REPO = "team/other"
        with self.assertRaisesRegex(RuntimeError, "設定"):
            feedback.approve()
        self.assertFalse(self.pushes)

    def test_retry_verifies_existing_pr_after_response_was_lost(self):
        for status in ("open", "closed", "merged"):
            with self.subTest(status=status):
                self.api.reset_mock()
                self.pushes.clear()
                self.retry_existing_pr(status)

    def retry_existing_pr(self, status):
        self.start(remote=True)
        self.write()
        self.show()
        self.api.assert_not_called()
        self.api.side_effect = [self.private, [], {"sha": self.base}, TimeoutError()]
        with self.assertRaises(TimeoutError):
            feedback.approve()
        sha = feedback.pending()["commit"]
        self.assertEqual(self.api.call_args.args[:2], ("POST", "/pulls"))
        self.assertNotIn("example.org", str(self.api.call_args))
        self.assertNotIn("秘密", str(self.api.call_args))
        self.assertEqual(self.pushes[0][-1], f"{sha}:refs/heads/{feedback.pending()['branch']}")
        pr = {"number": 7, "html_url": "pr", "head": {"sha": sha}, "base": {"ref": "main"},
              "state": "open" if status == "open" else "closed",
              "merged_at": "2026-01-01T00:00:00Z" if status == "merged" else None}
        self.api.side_effect = [self.private, [pr]]
        result = feedback.approve()
        self.assertEqual((result["commit"], result["status"]), (sha, status))
        self.assertEqual(len(self.pushes), 1)

    def test_owner_can_close_an_unconfirmed_pr_after_main_moves_and_keep_the_branch(self):
        self.start(remote=True)
        self.write()
        self.show()
        self.api.side_effect = [self.private, [], {"sha": self.base}, TimeoutError(), self.private, [], {"sha": "new"}]
        with self.assertRaises(TimeoutError):
            feedback.approve(owner="U9")
        saved = feedback.pending()
        with self.assertRaisesRegex(RuntimeError, "基点"):
            feedback.approve(owner="U9")
        self.api.reset_mock()
        with self.assertRaises(RuntimeError):
            feedback.discard()
        for commit, owner in ((saved["commit"], "U2"), ("other", "U9")):
            with self.assertRaises(RuntimeError):
                feedback.close_saved(commit, owner)
        feedback.close_saved(saved["commit"], "U9")
        self.assertEqual(git(self.repo, "rev-parse", saved["branch"]), saved["commit"])
        self.assertFalse(self.work.exists())
        self.assertIsNone(feedback.start("C2:2", ""))
        self.api.assert_not_called()
        self.assertEqual(len(self.pushes), 1)
