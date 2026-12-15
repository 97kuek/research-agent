"""assistant の再起動で止まったターンの続き（threadstate.record_turn、assistant.resume_thread、cli.process.stop_leftovers）を確かめる。

再起動で assistant が死ぬと finally は走らないので、依頼を子プロセスで動かして本当に SIGKILL で殺し、そのあとに assistant.main を動かす。

実行: uv run python -m unittest discover -s tests
"""

import logging
import signal
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from support import KEY, REPLY, SESSION, AssistantTestCase, die, init, init_and_die

from research_agent.infrastructure.cli import process as cli
from research_agent.infrastructure.settings.config import RESTART_GIVE_UP, RESTART_NOTICE
from research_agent.infrastructure.slack import replies
from research_agent.infrastructure.storage import sessions, threadstate


class ResumeTest(AssistantTestCase):
    def test_killed_while_posting_never_runs_the_turn_twice(self):
        with mock.patch.object(replies, "reply", side_effect=lambda *args, **kwargs: die()):
            self.killed_in(self.request)
        self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.assertIn("再送しません", self.posts()[0])
        self.assertFalse(threadstate.get(KEY).get("turns"))

    def test_restart_keeps_a_claim_until_the_worker_runs(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        claimed = threadstate.take_unfinished_turns()
        self.assertFalse(claimed[KEY]["200.1"]["resumed"])
        self.assertTrue(threadstate.get(KEY)["turns"]["200.1"]["resumed"])
        self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.assertFalse(threadstate.get(KEY).get("turns"))

    def test_revoked_user_is_not_resumed(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        with mock.patch.object(self.assistant, "ALLOWED_USER_IDS", set()):
            self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.assertFalse(self.posts())

    def test_finished_turn_is_not_resumed(self):
        self.request()
        self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.posts(), [REPLY])

    def test_killed_turn_continues_once_in_the_same_session(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        self.during_claude = init
        self.start_assistant()
        first, second = self.runs()
        self.assertIsNone(first["session"])
        self.assertEqual(second["session"], SESSION)
        self.assertTrue(second["prompt"].startswith("【再起動】"))
        self.assertIn("途中で止まったコマンドの結果は分からないものとして", second["prompt"])
        self.assertTrue(second["prompt"].endswith("【元の依頼】\n元の依頼"))
        self.assertEqual(self.posts(), [RESTART_NOTICE, REPLY])
        # 次の起動では、もう動かない
        self.start_assistant()
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(self.posts(), [RESTART_NOTICE, REPLY])

    def test_restarting_again_and_again_runs_the_continuation_only_once(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        for _ in range(4):
            self.in_assistant_process(self.start_assistant)
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(self.posts(), [RESTART_NOTICE, RESTART_GIVE_UP])
        self.assertEqual(threadstate.take_unfinished_turns(), {})

    def test_notice_comes_before_the_continuation_and_the_record_is_gone_by_then(self):
        def record_is_gone(on_event):
            # 続きを動かしているあいだの記録は、続きの実行のものだけ
            self.assertEqual(self.posts(), [RESTART_NOTICE])
            turns = threadstate.get(KEY)["turns"]
            self.assertEqual(list(turns), ["200.1"])
            self.assertTrue(turns["200.1"]["resumed"])

        self.during_claude = init_and_die
        self.killed_in(self.request)
        self.during_claude = record_is_gone
        self.start_assistant()
        self.assertEqual(self.posts(), [RESTART_NOTICE, REPLY])

    def test_giving_up_takes_the_running_mark_off_the_steps(self):
        tasks = {"1": {"subject": "調べる", "status": "in_progress"}}
        threadstate.update(KEY, plan={"ts": "150.1", "text": "", "session": SESSION, "tasks": tasks})
        self.during_claude = init_and_die
        self.killed_in(self.request)
        self.killed_in(self.start_assistant)
        self.during_claude = init
        self.start_assistant()
        self.assertEqual(self.posts(), [RESTART_NOTICE, RESTART_GIVE_UP])
        self.assertEqual(threadstate.get(KEY)["plan"]["title"], "返事待ち")

    def test_killed_before_the_session_is_known(self):
        self.during_claude = die
        self.killed_in(self.request)
        self.during_claude = init
        self.start_assistant()
        second = self.runs()[1]
        self.assertIsNone(second["session"])
        self.assertTrue(second["prompt"].endswith("【元の依頼】\n元の依頼"))

    def test_killed_before_claude_started_resumes_the_session_of_the_thread(self):
        sessions.save(KEY, "older-session")
        self.during_claude = die
        self.killed_in(self.request)
        self.during_claude = init
        self.start_assistant()
        self.assertEqual(self.runs()[1]["session"], "older-session")

    def test_model_and_effort_are_kept(self):
        self.during_claude = init_and_die
        self.killed_in(lambda: self.request(model="opus", effort="max"))
        self.during_claude = init
        self.start_assistant()
        second = self.runs()[1]
        self.assertEqual((second["model"], second["effort"]), ("opus", "max"))

    def test_request_waiting_for_its_turn_is_not_lost(self):
        def work():
            # 動いているターンがスレッドのロックを持っているあいだに、次の依頼が来る
            threading.Thread(target=self.request, daemon=True).start()
            while not self.runs():
                time.sleep(0.01)
            threading.Thread(target=self.request, args=("次の依頼", "200.2"), daemon=True).start()
            while len(threadstate.get(KEY).get("turns", {})) < 2:
                time.sleep(0.01)
            die()

        self.during_claude = lambda on_event: threading.Event().wait()
        self.killed_in(work)
        self.during_claude = init
        self.start_assistant()
        _, running, waiting = self.runs()
        self.assertTrue(running["prompt"].endswith("【元の依頼】\n元の依頼"))
        self.assertTrue(waiting["prompt"].endswith("【元の依頼】\n次の依頼"))
        self.assertEqual(self.posts(), [RESTART_NOTICE, REPLY, REPLY])


class NotResumedTest(AssistantTestCase):
    def assert_nothing_resumed(self):
        self.assertEqual(threadstate.get(KEY).get("turns", {}), {})
        before = len(self.runs())
        self.start_assistant()
        self.assertEqual(len(self.runs()), before)
        self.assertNotIn(RESTART_NOTICE, self.posts())

    def test_turn_that_failed_with_an_error(self):
        def fail(on_event):
            raise RuntimeError("だめだった")

        self.during_claude = fail
        self.request()
        self.assertIn("実行エラー", self.posts()[0])
        self.assert_nothing_resumed()

    def test_turn_whose_reply_could_not_be_posted(self):
        with mock.patch.object(replies, "reply", side_effect=RuntimeError("Slack")):
            self.request()
        self.assert_nothing_resumed()


class StartupTest(AssistantTestCase):
    def test_cleans_up_before_anything_can_start_a_new_turn(self):
        order = []
        take = threadstate.take_unfinished_turns
        self.mocks["stop_leftovers"].side_effect = lambda: order.append("stop")
        self.mocks["socket"].side_effect = lambda *args: order.append("socket") or mock.Mock()

        def take_and_note(*args):
            order.append("take")
            return take(*args)

        with mock.patch.object(threadstate, "take_unfinished_turns", take_and_note):
            self.start_assistant()
        self.assertEqual(order, ["stop", "take", "socket"])


class StopLeftoversTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.proc = Path(folder.name)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        for target, attr, value in ((cli, "PROC_DIR", self.proc), (cli, "CLAUDE_BIN", "/usr/local/bin/claude")):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (("getpgid", lambda pid: pid), ("getpgrp", lambda: 1)):
            patcher = mock.patch.object(cli.os, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(cli.os, "killpg")
        self.kill = patcher.start()
        self.addCleanup(patcher.stop)
        self.marker = f"{cli.PROCESS_GROUP_MARKER}={cli.INSTANCE_ID}".encode()

    def process(self, pid, comm, environ=None):
        folder = self.proc / str(pid)
        folder.mkdir()
        (folder / "comm").write_text(comm + "\n")
        # environ がないのは、ほかのユーザーのプロセス（読めない）の代わり
        if environ is not None:
            (folder / "environ").write_bytes(environ)

    def test_stops_only_the_cli_this_assistant_started(self):
        self.process(100, "claude", b"HOME=/home/a\0" + self.marker + b"\0")
        self.process(101, "claude", b"HOME=/home/a\0AGENT_THREAD=C1:100.1\0")
        self.process(102, "python3", self.marker + b"\0")
        self.process(103, "claude")
        # SIGTERM で止まる
        self.kill.side_effect = lambda pid, sig: (self.proc / str(pid) / "comm").unlink()
        cli.stop_leftovers()
        self.kill.assert_called_once_with(100, signal.SIGTERM)

    def test_kills_what_does_not_stop_in_time(self):
        self.process(100, "codex", self.marker + b"\0")
        with mock.patch.object(cli, "STOP_WAIT_SEC", 0):
            cli.stop_leftovers()
        self.assertEqual(self.kill.call_args_list, [mock.call(100, signal.SIGTERM), mock.call(100, signal.SIGKILL)])

    def test_does_nothing_when_nothing_is_left(self):
        self.process(101, "claude", b"HOME=/home/a\0")
        cli.stop_leftovers()
        self.kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
