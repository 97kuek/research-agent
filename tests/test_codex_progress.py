"""Codex の JSON イベントから作る Slack のステータスと段取り。"""

import unittest
from unittest import mock

from test_plan import KEY, PlanTestCase

from src import threadstate
from src.plan import PlanReporter
from src.status import StatusReporter, status_from_event


def todos(event_type, *steps):
    items = [{"text": name, "completed": done} for name, done in steps]
    return {"type": event_type, "item": {"type": "todo_list", "items": items}}


class CodexStatusTest(unittest.TestCase):
    def test_status_uses_the_model_label_and_never_the_payload(self):
        client = mock.Mock()
        reporter = StatusReporter(client, "C1", "100.1", "Codex", "high")
        self.addCleanup(reporter.stop)
        reporter.start()
        for kind in ("command_execution", "file_change", "web_search", "mcp_tool_call", "tool_call", "collab_tool_call"):
            item = {"type": kind, "command": "raw command", "aggregated_output": "raw output", "query": "raw query"}
            reporter.on_event({"type": "item.started", "item": item})
            self.assertNotIn("結果を確認", client.assistant_threads_setStatus.call_args.kwargs["status"])
            reporter.on_event({"type": "item.completed", "item": item})
            self.assertIn("結果を確認", client.assistant_threads_setStatus.call_args.kwargs["status"])
        reporter.on_event({"type": "item.completed", "item": {"type": "reasoning", "text": "raw reasoning"}})
        calls = client.assistant_threads_setStatus.call_args_list
        self.assertEqual(calls[-1].kwargs["status"], "(Codex/high) 考え中...")
        self.assertNotIn("Claude", str(calls[0].kwargs["loading_messages"]))
        self.assertNotIn("raw", str(calls))

    def test_response_and_unrecognized_items(self):
        item = {"type": "agent_message", "text": "raw message", "phase": "commentary"}
        event = {"type": "item.completed", "item": item}
        self.assertEqual(status_from_event(event), "作業を進めています...")
        item["phase"] = "final_answer"
        self.assertEqual(status_from_event(event), "返答をまとめています...")
        self.assertIsNone(status_from_event({"type": "item.completed", "item": {"type": "other"}}))

    def test_claude_tool_description_still_works(self):
        block = {"type": "tool_use", "name": "Bash", "input": {"description": "テストを実行"}}
        self.assertEqual(status_from_event({"type": "assistant", "message": {"content": [block]}}), "実行中: テストを実行")


class CodexPlanTest(PlanTestCase):
    def test_list_replaces_the_previous_steps_and_disappears_when_done(self):
        plan = PlanReporter(self.slack, "C1", "100.1", KEY)
        plan.start()
        plan.on_event({"type": "thread.started", "session_id": "thread-1"})
        plan.on_event(todos("item.started", ("調査", False), ("実装", False)))
        changed = todos("item.updated", ("調査", True), ("検証", False))
        plan.on_event(changed)
        plan.on_event(changed)
        self.assertEqual(self.slack.calls, ["post", "update"])
        self.assertEqual(self.slack.last, "*Steps*  ▰▱\n✅ 調査\n⬜ 検証")
        plan.on_event(todos("item.completed", ("調査", True), ("検証", True)))
        self.assertFalse(self.slack.messages)
        self.assertEqual(threadstate.get(KEY)["plan"]["session"], "thread-1")

    def test_unfinished_steps_survive_the_end_of_the_turn(self):
        thread = {"type": "thread.started", "session_id": "thread-1"}
        self.turn(thread, todos("item.completed", ("調査", False)))
        self.assertIn("返事を待って", self.slack.last)
        self.turn(thread, {"type": "item.updated", "item": {"type": "todo_list"}})
        self.assertIn("調査", self.slack.last)
        self.turn(thread, todos("item.updated"))
        self.assertFalse(self.slack.messages)
