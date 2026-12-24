"""実験報告は元の依頼に結びつける。週報の生成は隔離する。"""

import json
import unittest
from unittest import mock

from research_agent.domain.models import Model
from research_agent.infrastructure.cli import runner
from research_agent.infrastructure.entrypoints import dispatch, operations
from research_agent.infrastructure.settings import prompts


class WeeklySummaryTest(unittest.TestCase):
    def test_weekly_uses_an_isolated_session_and_does_not_switch_on_failure(self):
        target = Model("codex", "gpt-6.2-sol", "Sol")
        with (mock.patch.object(operations.catalog, "resolve", return_value=target),
              mock.patch.object(runner.traces, "append"), mock.patch.object(runner, "run_codex") as codex,
              mock.patch.object(runner, "write_without_tools") as claude):
            codex.return_value = runner.ModelResult("報告")
            self.assertEqual(operations.weekly_summary({}), "報告")
            _, session, model, profile, _ = codex.call_args.args
            self.assertIsNone(session)
            self.assertEqual((model, profile.target, profile.builtin_tools), (target.id, target, ()))
            self.assertIn(prompts.common_instructions(), profile.prompt)
            self.assertIn(prompts.workflow["weekly"], json.loads(codex.call_args.args[0])["question"])
            self.assertTrue(codex.call_args.kwargs["ephemeral"])
            codex.return_value = runner.ModelResult("エラー", failed=True, failure_kind="limit")
            self.assertIn("この週の内訳", operations.weekly_summary({}))
            claude.assert_not_called()

    def test_reports_keep_the_monitored_key(self):
        with mock.patch.object(dispatch, "start_in_background") as start:
            dispatch.report_experiment(mock.Mock(), {"key": "C1:1.1:2.1", "channel": "C1", "thread_ts": "1.1", "user": "U1"}, "【実験の終了】")
        self.assertEqual(start.call_args.kwargs["report_key"], "C1:1.1:2.1")


if __name__ == "__main__":
    unittest.main()
