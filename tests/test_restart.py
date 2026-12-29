"""bot の再起動で止まったターンの続き（threadstate.turn、bot.resume_thread、cli.stop_leftovers）を確かめる。

再起動で bot が死ぬと finally は走らないので、依頼を子プロセスで動かして本当に SIGKILL で殺し、そのあとに bot.main を動かす。

実行: uv run python -m unittest discover -s tests
"""

import json
import logging
import os
import signal
import tempfile
import threading
import time
import traceback
import unittest
import warnings
from dataclasses import replace
from pathlib import Path
from unittest import mock

from bot_case import BotTestCase
from src import cli, profiles, threadstate  # noqa: E402
from src.config import RESTART_GIVE_UP, RESTART_NOTICE  # noqa: E402

KEY = "C1:100.1"
SESSION = "session-1"
REPLY = "返答"


def init(on_event):
    """claude は最初のイベントでセッション ID を出す。"""
    on_event({"type": "system", "subtype": "init", "session_id": SESSION})


def die(on_event=None):
    os.kill(os.getpid(), signal.SIGKILL)


def init_and_die(on_event):
    init(on_event)
    die()


class RestartTestCase(BotTestCase):
    """状態は一時的なフォルダに置き、Claude の実行と投稿はファイルに残す（子プロセスの分も読めるように）。"""

    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.client.chat_postMessage.return_value = {"ts": "300.1"}
        self.profile = profiles.Profile("default", "指示", "{}", self.folder / "work")
        self.during_claude = init
        self.mocks = {name: mock.Mock() for name in ("stop_leftovers", "socket")}
        patches = (
            (profiles, "for_channel", lambda client, channel: self.profile),
            (self.bot, "ALLOWED_USER_IDS", {"U1"}),
            (self.bot, "WORK_DIR", self.folder / "work"),
            (self.bot, "run_claude", self.fake_claude),
            (self.bot, "post_reply", self.fake_post),
            (self.bot, "stop_leftovers", self.mocks["stop_leftovers"]),
            (self.bot.scheduler, "start", mock.Mock()),
            (self.bot.app, "client", self.client),
        )
        for target, attr, value in patches:
            self.enterContext(mock.patch.object(target, attr, value))

    def fake_claude(self, prompt, session, model, profile, on_event, env=None):
        run = {"prompt": prompt, "session": session, "model": model, "effort": profile.effort, "system": profile.prompt}
        self._append("claude.jsonl", run)
        self.during_claude(on_event)
        return REPLY, SESSION, False

    def fake_post(self, client, channel, thread_ts, text, footer=None, *, reply_id=None):
        self._append("posts.jsonl", text)
        return "300.1"

    def _append(self, name, item):
        with open(self.folder / name, "a") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

    def _read(self, name):
        path = self.folder / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def runs(self):
        return self._read("claude.jsonl")

    def posts(self):
        return self._read("posts.jsonl")

    def request(self, prompt="元の依頼", ts="200.1", model="opus", user="U1", **kwargs):
        event = {"channel": "C1", "ts": ts, "thread_ts": "100.1", "user": user}
        self.bot.handle_request(self.client, event, prompt, model, **kwargs)

    def start_bot(self):
        """bot を起動して、続きのターンが終わるのを待つ。"""
        with mock.patch.object(self.bot, "_serve_slack", self.mocks["socket"]):
            self.bot.main()
        for thread in threading.enumerate():
            if thread.name.startswith("resume-"):
                thread.join(30)

    def in_bot_process(self, work):
        """work を別のプロセスで動かして、終わるのを待つ。プロセスの終わり方（waitpid の status）を返す。"""
        with warnings.catch_warnings():
            # ほかのテストのスレッドが残っていると警告が出る。子プロセスは固まったら SIGALRM で死ぬので、テストは止まらない
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            signal.alarm(30)
            try:
                work()
                os._exit(0)
            except BaseException:
                traceback.print_exc()
                os._exit(1)
        return os.waitpid(pid, 0)[1]

    def killed_in(self, work):
        status = self.in_bot_process(work)
        self.assertTrue(os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, f"not killed: {status}")


class ResumeTest(RestartTestCase):
    def test_killed_turn_continues_once_in_the_same_session(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        self.during_claude = init
        self.start_bot()
        first, second = self.runs()
        self.assertIsNone(first["session"])
        self.assertEqual(second["session"], SESSION)
        self.assertTrue(second["prompt"].startswith("【再起動】"))
        self.assertIn("途中で止まったコマンドの結果は分からないものとして", second["prompt"])
        self.assertTrue(second["prompt"].endswith("【元の依頼】\n元の依頼"))
        self.assertEqual(self.posts(), [RESTART_NOTICE, REPLY])
        # 次の起動では、もう動かない
        self.start_bot()
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(self.posts(), [RESTART_NOTICE, REPLY])

    def test_restarting_again_and_again_runs_the_continuation_only_once(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        for _ in range(4):
            self.in_bot_process(self.start_bot)
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(self.posts(), [RESTART_NOTICE, RESTART_GIVE_UP])
        self.assertEqual(threadstate.take_unfinished_turns(), {})

    def test_revoked_user_is_not_resumed_or_notified(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        self.during_claude = init
        with mock.patch.object(self.bot, "ALLOWED_USER_IDS", set()):
            self.start_bot()
        self.assertEqual(len(self.runs()), 1)
        self.assertFalse(self.posts())

    def test_changed_workspace_is_not_resumed(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        self.profile = replace(self.profile, work_dir=self.folder / "other")
        self.during_claude = init
        self.start_bot()
        self.assertEqual(len(self.runs()), 1)
        self.assertIn("作業場", self.posts()[-1])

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
        self.start_bot()
        _, running, waiting = self.runs()
        self.assertTrue(running["prompt"].endswith("【元の依頼】\n元の依頼"))
        self.assertTrue(waiting["prompt"].endswith("【元の依頼】\n次の依頼"))
        self.assertEqual(self.posts(), [RESTART_NOTICE, REPLY, REPLY])


class NotResumedTest(RestartTestCase):
    def assert_nothing_resumed(self):
        self.assertEqual(threadstate.get(KEY).get("turns", {}), {})
        before = len(self.runs())
        self.start_bot()
        self.assertEqual(len(self.runs()), before)
        self.assertNotIn(RESTART_NOTICE, self.posts())

    def test_killed_after_the_reply_was_posted(self):
        # 返信後に添付を送るところで止まっても、届けた回答は生成し直さない。
        with mock.patch.object(self.bot, "upload_outbox", side_effect=lambda *args, **kwargs: die()):
            self.killed_in(self.request)
        self.assertEqual(self.posts()[0], REPLY)
        self.assert_nothing_resumed()


class StartupTest(RestartTestCase):
    def test_repeated_disconnects_replace_only_the_receiver(self):
        order = []
        first, second = mock.Mock(), mock.Mock()
        for handler in (first, second):
            handler.client.on_error_listeners = []
            handler.client.message_listeners = []

        def disconnect():
            order.append("connect")
            failed, = first.client.on_error_listeners
            received, = first.client.message_listeners
            received(first.client, {"type": "hello"}, "private")
            for now in (0, 70, 81, 92):
                clock.monotonic.return_value = now
                failed(BrokenPipeError())
                self.assertEqual(event.is_set(), now == 92)

        first.connect.side_effect = disconnect
        first.client.is_connected.side_effect = [True, False]
        first.close.side_effect = lambda: order.append("close")
        second.connect.side_effect = KeyboardInterrupt
        event = threading.Event()
        with (mock.patch.object(self.bot, "SocketModeHandler", side_effect=[first, second]),
              mock.patch.object(self.bot, "time") as clock,
              mock.patch.object(self.bot, "threading") as threads,
              mock.patch.object(self.bot, "log") as log):
            threads.Event.side_effect = [event, threading.Event()]
            clock.sleep.side_effect = lambda seconds: order.append(seconds)
            with self.assertRaises(KeyboardInterrupt):
                self.bot._serve_slack()
        self.assertEqual(order, ["connect", 0.05, "close", 10])
        second.connect.assert_called_once()
        second.close.assert_called_once()
        self.mocks["stop_leftovers"].assert_not_called()
        self.bot.scheduler.start.assert_not_called()
        log.info.assert_called_once_with("Slack Socket Mode hello received")
        self.assertNotIn("private", str(log.mock_calls))


class StopLeftoversTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.proc = Path(folder.name)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        for target, attr, value in ((cli, "PROC_DIR", self.proc), (cli, "CLAUDE_BIN", "/usr/local/bin/claude")):
            self.enterContext(mock.patch.object(target, attr, value))
        patcher = mock.patch.object(cli.os, "kill")
        self.kill = patcher.start()
        self.addCleanup(patcher.stop)

    def process(self, pid, comm, environ=None):
        folder = self.proc / str(pid)
        folder.mkdir()
        (folder / "comm").write_text(comm + "\n")
        # environ がないのは、ほかのユーザーのプロセス（読めない）の代わり
        if environ is not None:
            (folder / "environ").write_bytes(environ)

    def test_stops_only_the_claude_the_bot_started(self):
        self.process(100, "claude", b"HOME=/home/a\0AGENT_THREAD=C1:100.1\0")
        self.process(101, "claude", b"HOME=/home/a\0")
        self.process(102, "python3", b"AGENT_THREAD=C1:100.1\0")
        self.process(103, "claude")
        self.process(104, "codex", b"HOME=/home/a\0")
        # SIGTERM で止まる
        self.kill.side_effect = lambda pid, sig: (self.proc / str(pid) / "comm").unlink()
        cli.stop_leftovers()
        self.kill.assert_called_once_with(100, signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
