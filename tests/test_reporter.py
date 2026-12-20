"""実験報告は元の依頼に結びつける。振り返りの報告役は隔離する。"""

import unittest
from unittest import mock

from research_agent.domain.models import Model
from research_agent.domain.review import Review
from research_agent.infrastructure.cli import runner
from research_agent.infrastructure.entrypoints import dispatch
from research_agent.infrastructure.settings import prompts


class ReporterTest(unittest.TestCase):
    def test_review_uses_an_isolated_session_and_does_not_switch_on_failure(self):
        target = Model("codex", "gpt-6.2-sol", "Sol")
        review = Review("結果", "", "", ("C1:1.1:2.1",), "", "")
        with mock.patch.object(runner, "run_codex") as codex, mock.patch.object(runner, "write_without_tools") as claude:
            codex.return_value = runner.ModelResult("報告")
            self.assertEqual(runner.write_review(review, target, mock.Mock()), "報告")
            _, session, model, profile, _ = codex.call_args.args
            self.assertIsNone(session)
            self.assertEqual((model, profile.target, profile.builtin_tools), (target.id, target, ()))
            self.assertIn(prompts.common_instructions(), profile.prompt)
            self.assertIn(prompts.REPORTER_INSTRUCTIONS, profile.prompt)
            self.assertTrue(codex.call_args.kwargs["ephemeral"])
            codex.return_value = runner.ModelResult("エラー", failed=True, failure_kind="limit")
            self.assertEqual(runner.write_review(review, target, mock.Mock()), "結果")
            claude.assert_not_called()

    def test_reports_keep_the_monitored_key(self):
        with mock.patch.object(dispatch, "start_in_background") as start:
            dispatch.report_experiment(mock.Mock(), {"key": "C1:1.1:2.1", "channel": "C1", "thread_ts": "1.1", "user": "U1"}, "【実験の終了】")
        self.assertEqual(start.call_args.kwargs["report_key"], "C1:1.1:2.1")


if __name__ == "__main__":
    unittest.main()
