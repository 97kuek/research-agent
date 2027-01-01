"""PR の作成後から本番に渡す版の確定まで。GitHub の応答だけを差し替える。"""

import unittest
from unittest.mock import Mock, call, patch

from src import github_merge


class GitHubMergeTest(unittest.TestCase):
    def setUp(self):
        self.pending = dict(destination="lab/bot", deploy="public", branch="feedback/test",
                            base="b" * 40, commit="c" * 40, review={"tree": "d" * 40})
        repo = dict(full_name="lab/bot", visibility="public")
        self.pr = dict(number=21, state="open", merged=False, draft=False,
                       head=dict(ref="feedback/test", sha="c" * 40, repo=repo),
                       base=dict(ref="main", sha="b" * 40, repo=repo))
        self.run = dict(id=42, event="pull_request", path=".github/workflows/ci.yml", head_branch="feedback/test",
                        head_sha="c" * 40, head_repository=repo, pull_requests=[{"number": 21, "base": self.pr["base"]}],
                        status="completed", conclusion="success")
        self.main = dict(sha="a" * 40, parents=[{"sha": "b" * 40}, {"sha": "c" * 40}],
                         commit={"tree": {"sha": "d" * 40}})
        self.api = Mock()
        self.verify = Mock()
        self.sleep = self.enterContext(patch.object(github_merge.time, "sleep"))

    def merge(self, *responses):
        self.api.reset_mock()
        self.api.side_effect = responses
        return github_merge.merge(self.api, self.pending, self.pr, before_merge=self.verify)

    def test_only_the_latest_pr_run_can_authorize_the_exact_merge(self):
        first = [self.run, dict(self.run, id=43, status="in_progress", conclusion=None)]
        sha = self.merge(self.pr, {"workflow_runs": first}, {"workflow_runs": [dict(self.run, id=43)]}, self.pr,
                         {"sha": self.pending["base"]}, {"merged": True, "sha": self.main["sha"]}, self.main)
        self.assertEqual(sha, self.main["sha"])
        self.sleep.assert_called_once_with(10)
        self.verify.assert_called_once_with()
        self.assertEqual(self.api.call_args_list[-2:], [
            call("PUT", "/pulls/21/merge", {"sha": self.pending["commit"], "merge_method": "merge"}),
            call("GET", "/commits/main")])

    def test_missing_unrelated_failed_or_stale_checks_stop_before_merge(self):
        unrelated = [dict(self.run, **change) for change in [
            dict(event="push"), dict(path=".github/workflows/other.yml"), dict(head_sha="old"),
            dict(head_branch="another"), dict(head_repository={"full_name": "fork/bot"}),
            dict(pull_requests=[{"number": 22}]), dict(pull_requests=[{"number": 21, "base": {"sha": "old"}}])]]
        with patch.object(github_merge.time, "monotonic", side_effect=[0, 1, 1100]):
            with self.assertRaisesRegex(github_merge.Stopped, "18分"):
                self.merge(self.pr, {"workflow_runs": unrelated})
        with self.assertRaisesRegex(github_merge.Stopped, "成功"):
            self.merge(self.pr, {"workflow_runs": [self.run, dict(self.run, id=43, conclusion="failure")]})
        for changes in (dict(head=dict(self.pr["head"], sha="other")), dict(base=dict(self.pr["base"], ref="other")),
                        dict(head=dict(self.pr["head"], repo={"full_name": "fork/bot"})),
                        dict(base=dict(self.pr["base"], repo={"full_name": "lab/bot", "visibility": "private"})),
                        dict(state="closed"), dict(draft=True), {}):
            with self.subTest(changes=changes), self.assertRaises(github_merge.Stopped):
                self.merge(self.pr, {"workflow_runs": [self.run]}, dict(self.pr, **changes), {"sha": "updated"})
        self.verify.assert_not_called()

    def test_retry_after_lost_response_only_accepts_the_verified_main(self):
        with self.assertRaises(TimeoutError):
            self.merge(self.pr, {"workflow_runs": [self.run]}, self.pr, {"sha": "b" * 40}, TimeoutError())
        merged = dict(self.pr, state="closed", merged=True, merge_commit_sha=self.main["sha"])
        with self.assertRaisesRegex(github_merge.Stopped, "テスト成功"):
            self.merge(merged, self.main)
        self.pending["ci_commit"] = self.pending["commit"]
        self.assertEqual(self.merge(merged, self.main), self.main["sha"])
        self.assertEqual(self.api.call_args_list, [call("GET", "/pulls/21"), call("GET", "/commits/main")])
        for changes in (dict(sha="new"), dict(parents=[{"sha": "other"}, {"sha": "c" * 40}]),
                        dict(commit={"tree": {"sha": "other"}})):
            with self.subTest(changes=changes), self.assertRaisesRegex(github_merge.Stopped, "本番反映"):
                self.merge(merged, dict(self.main, **changes))
        self.verify.assert_called_once_with()
