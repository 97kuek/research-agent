"""段取りのメッセージ（plan.py）。ターンをまたいで更新し、いま待っていることを添え、手順が全部終わったら消す。

実行: uv run python -m unittest discover -s tests
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# config.py は Slack のトークンを環境変数から読むので、試すときは仮の値を入れておく
for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from research_agent.infrastructure.cli.activity import ClaudeProgress
from research_agent.infrastructure.slack.plan import PlanReporter
from research_agent.infrastructure.storage import threadstate

KEY = "C1:100.1"
SESSION = "session-1"


def created(task_id, subject):
    call = f"c{task_id}"
    return [
        {"type": "assistant", "session_id": SESSION, "message": {"content": [{"type": "tool_use", "id": call, "name": "TaskCreate", "input": {"subject": subject}}]}},
        {"type": "user", "session_id": SESSION, "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": f"Task #{task_id} created successfully: {subject}"}]}},
    ]


def updated(task_id, status, session=SESSION):
    call = f"u{task_id}{status}"
    return [
        {"type": "assistant", "session_id": session, "message": {"content": [{"type": "tool_use", "id": call, "name": "TaskUpdate", "input": {"taskId": task_id, "status": status}}]}},
        {"type": "user", "session_id": session, "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": f"Updated task #{task_id} status"}]}},
    ]


class PlanTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = mock.patch.object(threadstate, "THREADS_FILE", Path(folder.name) / "threads.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.slack = mock.Mock()
        self.slack.chat_postMessage.return_value = {"ts": "201.1"}

    def turn(self, *events, approval=False):
        """1 回のターンを流す。"""
        reporter = PlanReporter(self.slack, "C1", "100.1", KEY)
        progress = ClaudeProgress()
        reporter.start()
        for event in events:
            reporter.on_event(progress.translate(event))
        reporter.finish(approval)
        return reporter


    def test_native_plan_updated_in_place_and_deleted_once(self):
        self.turn(*created("1","調べる"), *created("2","まとめる"), *updated("1","in_progress"))
        blocks = self.slack.chat_update.call_args_list[-2].kwargs["blocks"]
        self.assertEqual(blocks[0], {"type":"plan", "title":"進捗", "tasks":[{"task_id":"1","title":"調べる","status":"in_progress"}]})
        self.assertIn("まとめる", blocks[1]["elements"][0]["text"])
        self.turn(*updated("1","completed"), approval=True)
        saved = self.slack.chat_update.call_args.kwargs
        self.assertEqual(saved["ts"], "201.1")
        self.assertEqual(saved["blocks"][0]["tasks"][0]["status"], "complete")
        self.assertEqual(saved["text"], "承認待ち")
        self.turn(*updated("2","completed"))
        self.slack.chat_postMessage.assert_called_once()
        self.slack.chat_delete.assert_called_once_with(channel="C1",ts="201.1")

    def test_failed_turn_marks_only_active_steps_and_can_resume(self):
        reporter = self.turn(*created("1", "準備"), *created("2", "確認"), *created("3", "報告"),
                             *updated("1", "completed"), *updated("2", "in_progress"))
        reporter.finish(failed=True)
        saved = self.slack.chat_update.call_args.kwargs
        self.assertEqual(saved["text"], "中断")
        self.assertEqual([task["status"] for task in saved["blocks"][0]["tasks"]], ["complete", "error"])
        self.assertIn("報告", saved["blocks"][1]["elements"][0]["text"])
        restored = PlanReporter(self.slack, "C1", "100.1", KEY)
        restored.start()
        self.assertEqual(self.slack.chat_update.call_args.kwargs["blocks"][0]["tasks"][1]["status"], "in_progress")
        restored.finish(approval=True, failed=True)
        self.assertEqual(self.slack.chat_update.call_args.kwargs["text"], "承認待ち")
        self.slack.chat_postMessage.assert_called_once()

    def test_codex_snapshots_are_split_at_slack_limit(self):
        reporter = PlanReporter(self.slack, "C1", "100.1", KEY)
        event = {"type":"progress", "tasks":{str(i):{"subject":"作業","status":"in_progress"} for i in range(51)}}
        reporter.on_event(event)
        reporter.on_event(event)
        self.assertEqual([len(b["tasks"]) for b in self.slack.chat_postMessage.call_args.kwargs["blocks"]], [50,1])
        self.slack.chat_update.assert_not_called()
        reporter.on_event({"type":"progress","tasks":{}})
        self.slack.chat_delete.assert_called_once()

    def test_display_failure_keeps_the_tasks(self):
        self.slack.chat_postMessage.side_effect = TimeoutError
        self.turn(*created("1","確認"))
        self.assertIn("1",threadstate.get(KEY)["plan"]["tasks"])
        self.slack.chat_postMessage.side_effect = None
        self.turn(*updated("1","deleted"))
        self.assertFalse(threadstate.get(KEY)["plan"]["tasks"])

    def test_new_session_resets_task_ids(self):
        self.turn(*created("1","確認"))
        self.turn(*updated("1","in_progress","new-session"))
        self.assertFalse(threadstate.get(KEY)["plan"]["tasks"])
