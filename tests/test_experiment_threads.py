"""次の比較は別スレッドに引き継ぎ、開始済みの実験は移さない。"""

import json
import threading
import unittest
from unittest import mock

from slack_sdk.errors import SlackApiError
from support import AssistantTestCase

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import runner as runner_module
from research_agent.infrastructure.settings.contracts import NEW_THREAD_FILE
from research_agent.infrastructure.storage import experiments, sessions

OLD_LINK = "https://example.slack.com/archives/C1/p1001"
NEW_LINK = "https://example.slack.com/archives/C1/p3001"


class ExperimentThreadTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.client.conversations_replies.return_value = {"messages": []}
        self.client.chat_getPermalink.side_effect = lambda channel, message_ts: {
            "permalink": {"100.1": OLD_LINK, "300.1": NEW_LINK}[message_ts]
        }
        self.calls = []

    def job_dir(self, thread_ts, ts):
        return self.profile.work_dir.resolve() / "outbox" / thread_ts / ".experiments" / "C1" / ts

    def write(self, thread_ts, ts, name, data):
        folder = self.job_dir(thread_ts, ts)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(json.dumps(data, ensure_ascii=False))

    def runner(self, prompt, session, model, profile, on_event, env=None, **options):
        self.calls.append({"prompt": prompt, "system": profile.prompt, "session": session, "model": model, **options})
        turn = len(self.calls)
        if turn == 1:
            self.write("100.1", "200.1", "watch.json", {"name": "実験 A"})
            return ModelResult("実験 A を始めました", f"{model}-1")
        if turn == 2:
            self.write("100.1", "250.1", "new_thread.json", {"title": "実験 B <@U9>", "brief": "条件を 8B に変える"})
            return ModelResult("新しいスレッドで始めます", f"{model}-1")
        on_event({"type": "system", "session_id": f"{model}-2"})
        return ModelResult("実験 B を始めました", f"{model}-2")

    def run_flow(self, model):
        target = "run_claude" if sessions.backend(model) == "claude" else "run_codex"
        with self.patch_runner(target):
            event = {"channel": "C1", "thread_ts": "100.1", "user": "U1"}
            self.dispatch.run_turn(self.client, {**event, "ts": "200.1"}, "実験 A を回して", model)
            self.dispatch.run_turn(self.client, {**event, "ts": "250.1"}, "いいよ、次は 8B で", model)
            for thread in threading.enumerate():
                if thread.name.startswith("new-thread-"):
                    thread.join(5)

    def patch_runner(self, target):
        return mock.patch.object(runner_module, target, self.runner)

    def test_claude_continues_the_next_experiment_in_a_new_session(self):
        self.run_flow("opus")

        first, second, third = self.calls
        self.assertIn("1実験1スレッド", first["system"])
        self.assertNotIn("実験 A", second["prompt"])
        self.assertIn("同じ条件", second["system"])
        self.assertIn("new_thread.json", second["system"])
        # 新しいスレッドは、引き継ぎを渡して、同じモデルの新しいセッションで始める
        self.assertTrue(third["prompt"].startswith("【新しいスレッド】"))
        self.assertIn("条件を 8B に変える", third["prompt"])
        self.assertIn(OLD_LINK, third["prompt"])
        self.assertEqual((third["session"], third["model"]), (None, "opus"))
        self.assertIn("このスレッドで", third["prompt"])

        parent = self.client.chat_postMessage.call_args_list[0].kwargs
        self.assertNotIn("thread_ts", parent)
        self.assertEqual(parent["text"], "▶︎ 実験 B")
        self.assertFalse(parent["unfurl_links"])
        self.assertIn(f"「実験 B」は新しいスレッドで続けます: {NEW_LINK}", self.posts())

        self.assertEqual(sessions.get("C1:300.1", "opus"), "opus-2")
        self.assertEqual(sessions.get("C1:100.1", "opus"), "opus-1")

    def test_codex_also_starts_a_new_session_with_the_brief(self):
        self.run_flow("sol")

        third = self.calls[2]
        self.assertEqual((third["session"], third["model"]), (None, "sol"))
        self.assertIn("条件を 8B に変える", third["prompt"])
        self.assertEqual(sessions.get("C1:300.1", "sol"), "sol-2")

    def test_handoff_from_two_turns_starts_only_one_worker(self):
        args = (self.client, "C1", "100.1", "U1")
        with mock.patch.object(self.dispatch, "start_in_background") as start:
            self.dispatch.open_experiment_thread(*args, "opus", "比較", "条件A")
            self.dispatch.open_experiment_thread(*args, "sol", "比較", "条件A")
            self.client.chat_postMessage.assert_called_once()
            start.assert_called_once()
            self.assertIn(NEW_LINK, self.posts()[-1])
            self.dispatch.open_experiment_thread(*args, "opus", "比較", "条件B")
            self.assertEqual(start.call_count, 2)

    def test_rejected_handoff_can_be_requested_again(self):
        self.client.chat_postMessage.side_effect = [SlackApiError("denied", {"error": "not_in_channel"}), {"ts": "300.1"}]
        with mock.patch.object(self.dispatch, "start_in_background") as start:
            for _ in range(2):
                self.dispatch.open_experiment_thread(self.client, "C1", "100.1", "U1", "sol", "比較", "条件A")
            self.assertEqual(self.client.chat_postMessage.call_count, 2)
            start.assert_called_once()

    def test_unknown_handoff_does_not_create_another_parent(self):
        self.client.chat_postMessage.side_effect = TimeoutError
        with mock.patch.object(self.dispatch, "start_in_background") as start:
            for _ in range(2):
                self.dispatch.open_experiment_thread(self.client, "C1", "100.1", "U1", "sol", "比較", "条件A")
            self.client.chat_postMessage.assert_called_once()
            start.assert_not_called()
            self.assertIn("作成できたか分かりません", self.posts()[-1])

    def test_handoff_and_local_execution_are_mutually_exclusive(self):
        folder = self.job_dir("100.1", "250.1")
        self.write("100.1", "250.1", "watch.json", {"name": "B"})
        self.write("100.1", "250.1", NEW_THREAD_FILE, {"title": "B"})
        def register():
            experiments.watch(channel="C1", thread_ts="100.1", ts="250.1", user="U1", folder=folder)
        register()
        self.assertFalse(experiments.load())
        self.assertEqual(experiments.new_thread_request(folder), ("B", ""))
        self.write("100.1", "250.1", "started.json", {"started": 123})
        register()
        self.assertIn("C1:100.1:250.1", experiments.load())
        self.assertIsNone(experiments.new_thread_request(folder))

    def test_ignores_a_request_without_a_title(self):
        folder = self.job_dir("100.1", "250.1")
        folder.mkdir(parents=True)
        (folder / NEW_THREAD_FILE).write_text('{"brief": "x"}')
        self.assertIsNone(experiments.new_thread_request(folder))
        (folder / NEW_THREAD_FILE).write_text('{"title": "  題  ", "brief": 3}')
        self.assertEqual(experiments.new_thread_request(folder), ("題", ""))


if __name__ == "__main__":
    unittest.main()
