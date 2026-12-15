"""実験の報告: 作業役が書いた材料から、コードを見ない報告役が Slack の文を書く。"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from research_agent.application.usage import RunUsage
from research_agent.domain.models import REPORTER_MODEL, Model
from research_agent.infrastructure.cli import runner as runner_module
from research_agent.infrastructure.entrypoints import dispatch
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.settings.contracts import REPORT_MATERIALS_FILE


class RewriteReportTest(unittest.TestCase):
    def setUp(self):
        self.job_dir = Path(tempfile.mkdtemp())

    def write_materials(self, text):
        (self.job_dir / REPORT_MATERIALS_FILE).write_text(text, encoding="utf-8")

    def test_the_reporter_writes_the_reply_from_the_materials(self):
        self.write_materials("## 結果\nRecall@10 は 75.2%")
        with mock.patch.object(runner_module, "write_without_tools", return_value="確認できませんでした。") as write:
            self.assertEqual(runner_module.write_report(self.job_dir, "材料を書いた"), "確認できませんでした。")
        prompt, system_prompt, model = write.call_args.args
        self.assertIn("Recall@10 は 75.2%", prompt)
        self.assertIn("## 報告役", system_prompt)
        self.assertIn(prompts.common_instructions(), system_prompt)
        self.assertIn("1行目", system_prompt)
        self.assertIn("承認後", system_prompt)
        self.assertEqual(model, REPORTER_MODEL)

    def test_codex_uses_an_isolated_session_and_does_not_switch_on_failure(self):
        target = Model("codex", "gpt-6.2-sol", "Sol")
        self.write_materials("材料")
        with mock.patch.object(runner_module, "run_codex") as codex, mock.patch.object(runner_module, "write_without_tools") as claude:
            codex.return_value = runner_module.ModelResult("報告")
            self.assertEqual(runner_module.write_report(self.job_dir, "完了", target), "報告")
            _, session, model, profile, _ = codex.call_args.args
            self.assertIsNone(session)
            self.assertEqual((model, profile.target, profile.builtin_tools), (target.id, target, ()))
            self.assertIn(prompts.common_instructions(), profile.prompt)
            self.assertIn(prompts.REPORTER_INSTRUCTIONS, profile.prompt)
            self.assertTrue(codex.call_args.kwargs["ephemeral"])
            self.assertNotEqual(profile.work_dir, self.job_dir)
            usage = RunUsage("Sol", None, role="reporter")
            codex.return_value = runner_module.ModelResult("エラー", failed=True, failure_kind="limit")
            self.assertEqual(runner_module.write_report(self.job_dir, "完了", target, usage.observe), "材料")
            self.assertTrue(usage.failed)
            self.assertEqual(usage.failure_kind, "limit")
            claude.assert_not_called()

    def test_the_materials_are_posted_when_the_reporter_fails(self):
        self.write_materials("## 結果\nRecall@10 は 75.2%")
        with mock.patch.object(runner_module, "write_without_tools", return_value=None):
            self.assertEqual(runner_module.write_report(self.job_dir, "材料を書いた"), "## 結果\nRecall@10 は 75.2%")
        with mock.patch.object(runner_module, "write_without_tools", side_effect=RuntimeError):
            self.assertEqual(runner_module.write_report(self.job_dir, "材料を書いた"), "## 結果\nRecall@10 は 75.2%")

    def test_the_worker_reply_is_kept_without_materials(self):
        with mock.patch.object(runner_module, "write_without_tools") as write:
            self.assertEqual(runner_module.write_report(self.job_dir, "止めたことを確かめました"), "止めたことを確かめました")
            self.write_materials("  \n")
            self.assertEqual(runner_module.write_report(self.job_dir, "止めたことを確かめました"), "止めたことを確かめました")
        write.assert_not_called()

    def test_only_experiment_reports_go_through_the_reporter(self):
        with mock.patch.object(dispatch, "start_in_background") as start:
            dispatch.report_experiment(mock.Mock(), {"key": "C1:1.1:2.1", "channel": "C1", "thread_ts": "1.1", "user": "U1"}, "【実験の終了】")
        self.assertEqual(start.call_args.kwargs["report_key"], "C1:1.1:2.1")


if __name__ == "__main__":
    unittest.main()
