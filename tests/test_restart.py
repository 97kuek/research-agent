"""返信・会話・コマンドの途中で Bot が停止した場合の復旧。"""

import logging
import os
import signal
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from restart_case import REPLY, SESSION, RestartTestCase, die, init, init_and_die
from src import approvals, cli, profiles, threadstate  # noqa: E402
from src.config import RESTART_GIVE_UP, RESTART_NOTICE  # noqa: E402

KEY = "C1:100.1"


class ResumeTest(RestartTestCase):
    def defer_reply(self):
        with mock.patch.object(self.bot.slack_delivery, "post_reply", side_effect=ConnectionRefusedError()):
            self.request()
        return threadstate.get(KEY)["replies"]["200.1"]

    def interrupt_turn(self):
        self.during_claude = init_and_die
        self.killed_in(self.request)
        self.during_claude = init

    def test_reconnect_only_sends_the_saved_answer_and_its_attachments(self):
        def prepare(_):
            outbox = self.profile.work_dir / "outbox/reply-C1-200.1"
            outbox.mkdir(parents=True)
            (outbox / "result.csv").write_text("123")

        self.during_claude = prepare
        self.client.files_upload_v2.return_value = {"ok": True}
        pending = self.defer_reply()
        self.assertNotIn("receipt", pending)
        self.start_bot()
        self.assertFalse(self.bot.accept({"user": "U1", "channel": "C1", "thread_ts": "100.1", "ts": "200.1"}))
        with (mock.patch.object(profiles, "current", return_value=self.profile),
              mock.patch("time.time", return_value=pending["retry_at"] + 1)):
            self.bot.retry_replies(self.client)
            self.bot.retry_replies(self.client)
        self.assertEqual(self.posts(), [REPLY])
        self.assertEqual(len(self.runs()), 1)
        self.client.files_upload_v2.assert_called_once()
        state = threadstate.get(KEY)
        self.assertNotIn("replies", state)
        self.assertEqual(state["deliveries"]["200.1"], {"status": "sent", "reply_id": pending["reply_id"]})
        self.assertIn(REPLY, state["context"]["exchanges"][0]["text"])

    def test_crash_after_slack_receives_a_chunk_only_posts_the_remainder(self):
        def accepted(*args, metadata, **kwargs):
            self._append("posts.jsonl", args[3])
            self._append("metadata.jsonl", metadata)
            die()

        def request():
            with (mock.patch.object(self.bot.slack_delivery, "post_reply", accepted),
                  mock.patch("src.config.SLACK_CHUNK", 1)):
                self.request()

        self.killed_in(request)
        self.start_bot()
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.return_value = {"messages": [
            dict(ts="300.2", thread_ts="100.1", bot_id="B1", metadata=self._read("metadata.jsonl")[0])]}
        with mock.patch.object(profiles, "current", return_value=self.profile):
            self.bot.retry_replies(self.client)
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.posts(), list(REPLY))
        self.assertNotIn("replies", threadstate.get(KEY))

    def test_crash_after_receipt_resumes_only_the_unsent_attachment(self):
        outbox = self.profile.work_dir / "outbox/reply-C1-200.1"
        outbox.mkdir(parents=True)
        (outbox / "result.csv").write_text("123")
        with mock.patch.object(threadstate, "remember", side_effect=lambda *args, **kwargs: die()):
            self.killed_in(self.request)
        self.start_bot()
        self.client.files_upload_v2.return_value = {"ok": True}
        with mock.patch.object(profiles, "current", return_value=self.profile):
            self.bot.retry_replies(self.client)
            self.bot.retry_replies(self.client)
        self.assertEqual(self.posts(), [REPLY])
        self.client.files_upload_v2.assert_called_once()
        self.assertEqual(len(self.runs()), 1)

    def test_card_admin_and_memory_proposals_do_not_restart_while_sending(self):
        def prepare(turn, result):
            if name == "manage_memory":
                turn.memories.interactive = True
                (turn.directory / "memory.json").write_text("{}")
            return None, [dict(name=name, arguments={})]

        for i, (name, target, method) in enumerate([
            ("schedule_task", self.bot.controls, "offer_card"),
            ("propose_improvement", self.bot.controls, "submit_admin"),
            ("manage_memory", self.bot, "_show_memory"),
        ], 1):
            ts = f"200.{i}"
            with (self.subTest(name=name), mock.patch.object(self.bot, "_prepare_actions", prepare),
                  mock.patch.object(target, method, side_effect=lambda *args, **kwargs: die())):
                self.killed_in(lambda: self.request(ts=ts))
                self.start_bot()
                self.assertEqual(len(self.runs()), i)
                self.assertFalse(self.bot.accept(dict(channel="C1", thread_ts="100.1", ts=ts, user="U1")))
                self.assertEqual(threadstate.get(KEY)["deliveries"][ts]["status"], "no_retry")

    def test_a_deferred_reply_never_follows_a_changed_workspace(self):
        with mock.patch.object(profiles, "current", return_value=None):
            self.request(ts="200.0", profile=self.profile)
        self.assertEqual(threadstate.get(KEY)["deliveries"]["200.0"]["status"], "access_changed")
        self.assertNotIn("replies", threadstate.get(KEY))
        pending = self.defer_reply()
        with (mock.patch.object(profiles, "current", return_value=replace(self.profile, work_dir=self.folder)),
              mock.patch("time.time", return_value=pending["retry_at"] + 1)):
            self.bot.retry_replies(self.client)
        self.assertEqual(self.posts(), [])
        self.assertEqual(threadstate.get(KEY)["deliveries"]["200.1"]["status"], "access_changed")
        self.assertNotIn("replies", threadstate.get(KEY))

    def test_late_delivery_does_not_reopen_a_later_request_on_restart(self):
        pending = self.defer_reply()
        self.request("次の依頼", ts="200.2")
        with (mock.patch.object(profiles, "current", return_value=self.profile),
              mock.patch("time.time", return_value=pending["retry_at"] + 1)):
            self.bot.retry_replies(self.client)
        self.start_bot()
        for ts in ("200.1", "200.2"):
            self.assertFalse(self.bot.accept(dict(channel="C1", thread_ts="100.1", ts=ts, user="U1")))
        context = threadstate.get(KEY)["context"]
        self.assertEqual(context["last_ts"], "200.2")
        self.assertEqual([x["ts"] for x in context["exchanges"]], ["200.1", "200.2"])

    def test_killed_turn_continues_once_in_the_same_session(self):
        self.interrupt_turn()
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
        self.interrupt_turn()
        with mock.patch.object(self.bot.config, "ALLOWED_USER_IDS", set()):
            self.start_bot()
        self.assertEqual(len(self.runs()), 1)
        self.assertFalse(self.posts())

    def test_changed_workspace_is_not_resumed(self):
        self.interrupt_turn()
        self.profile = replace(self.profile, work_dir=self.folder / "other")
        self.start_bot()
        self.assertEqual(len(self.runs()), 1)
        self.assertIn("作業場", self.posts()[-1])

    def test_restart_checks_permission_changes_even_in_the_same_workspace(self):
        self.interrupt_turn()
        self.profile = replace(self.profile, settings='{"permissions":{"deny":["Bash"]}}')
        self.start_bot()
        self.assertEqual(len(self.runs()), 1)
        self.assertIn("権限設定", self.posts()[-1])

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

    def test_restart_expires_only_granted_operations_and_does_not_replay_them(self):
        with mock.patch.dict(os.environ, AGENT_OWNER="U1"):
            grant = approvals.request(KEY, "git push", "送信")
            pending = approvals.request(KEY, "git push origin other", "送信")
            approvals.approve(KEY, [grant], owner="U1", button=True)
            with threadstate.turn(KEY, "200.1", user="U1", approved=True, prompt="承認済み", model="opus"):
                self.start_bot()
            self.assertFalse(approvals.consume(KEY, "git push"))
            self.assertEqual([r["id"] for r in approvals.pending(KEY)], [pending])
            self.assertEqual(self.runs(), [])
            self.assertIn("承認", self.posts()[0])
            self.assertFalse(self.bot.accept(dict(channel="C1", thread_ts="100.1", ts="200.1", user="U1")))

    def test_killed_after_the_reply_was_posted(self):
        # 返信後に添付を送るところで止まっても、届けた回答は生成し直さない。
        with mock.patch.object(self.bot.slack_delivery, "upload_outbox", side_effect=lambda *args, **kwargs: die()):
            self.killed_in(self.request)
        self.assertEqual(self.posts()[0], REPLY)
        self.assert_nothing_resumed()


class StartupTest(RestartTestCase):
    def test_reconnect_after_temporary_error_but_stop_on_invalid_token(self):
        from slack_sdk.errors import SlackApiError

        first, second = mock.Mock(), mock.Mock()
        with (mock.patch.object(self.bot, "SocketModeHandler", side_effect=[first, second]),
              mock.patch.object(self.bot, "_receive_slack", side_effect=[
                  SlackApiError("retry", {"error": "internal_error"}),
                  SlackApiError("stop", {"error": "invalid_auth"}),
              ]), mock.patch.object(self.bot.deployment.requested, "wait") as wait):
            with self.assertRaises(SlackApiError):
                self.bot._serve_slack()
        wait.assert_called_once_with(10)
        first.close.assert_called_once()
        second.close.assert_called_once()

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
              mock.patch.object(self.bot.deployment.requested, "wait", side_effect=order.append),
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

    def test_release_closes_slack_and_waits_for_accepted_work(self):
        handler = mock.Mock()
        handler.client.message_listeners = []
        stop = threading.Event()
        closed = threading.Event()
        done = []

        def notice(client):
            if closed.wait(5):
                done.append(client)

        def connect():
            handler.client.message_listeners[0](handler.client, {"type": "hello"}, "")
            stop.set()

        handler.connect.side_effect = connect
        handler.close.side_effect = closed.set
        with (mock.patch.object(self.bot, "SocketModeHandler", return_value=handler) as create,
              mock.patch.object(self.bot, "_listeners") as listeners,
              mock.patch.multiple(self.bot.deployment, requested=stop, connected=notice)):
            self.bot.main()
        create.assert_called_once()
        handler.close.assert_called_once()
        listeners.shutdown.assert_called_once()
        self.bot.scheduler.start.return_value.assert_called_once()
        self.assertEqual(done, [self.client])


class StopLeftoversTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.proc = Path(folder.name)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        for target, attr, value in ((cli, "PROC_DIR", self.proc), (cli, "CLAUDE_BIN", "/usr/local/bin/claude")):
            self.enterContext(mock.patch.object(target, attr, value))
        self.sessions = {}
        self.alive = set()
        # このテストの PID は架空。実際のプロセスの照会・停止や FD の操作を一切行わない。
        self.os = self.enterContext(mock.patch.object(cli, "os"))
        self.os.fsencode = os.fsencode
        self.os.geteuid.return_value = self.proc.stat().st_uid
        self.os.getsid.side_effect = self.sessions.__getitem__
        self.os.pidfd_open.side_effect = lambda pid: pid + 1000
        self.os.kill.side_effect = self.os.killpg.side_effect = AssertionError("PID への直接送信")
        self.signals = self.enterContext(mock.patch.object(signal, "pidfd_send_signal", create=True))
        self.enterContext(mock.patch.object(cli, "STOP_WAIT_SEC", 0))

    def process(self, pid, comm, environ=None, session=None):
        self.sessions[pid] = session or pid
        self.alive.add(pid + 1000)
        folder = self.proc / str(pid)
        folder.mkdir()
        (folder / "comm").write_text(comm + "\n")
        if environ is not None:
            (folder / "environ").write_bytes(environ)

    def test_only_stop_orphans_from_this_bot_and_their_session(self):
        self.os.getpid.return_value = 42
        env = cli.environment({"AGENT_THREAD": KEY})
        marker = "AGENT_CLI_PARENT="
        thread = b"AGENT_THREAD=C1:100.1\0"
        owned = thread + os.fsencode(marker + env["AGENT_CLI_PARENT"])
        self.process(100, "claude", owned)
        self.process(101, "codex", thread)
        self.process(102, "python3", owned)
        self.process(103, "claude")
        self.process(104, "codex", thread + b"AGENT_CLI_PARENT=/another/bot:42")
        self.process(105, "claude", owned.replace(b":42", b":102"))  # 親がまだ稼働中
        self.process(106, "sleep", session=100)
        self.process(107, "claude", owned, session=102)
        self.process(108, "sleep", session=102)
        self.signals.side_effect = lambda fd, sig: self.alive.discard(fd) if fd == 1100 else None
        with mock.patch.object(cli, "_running", side_effect=self.alive.__contains__):
            cli.stop_leftovers()
        self.assertEqual(self.signals.call_args_list, [
            mock.call(1100, signal.SIGTERM), mock.call(1106, signal.SIGTERM), mock.call(1106, signal.SIGKILL)])
        for fd in (1100, 1106):
            self.assertIn(mock.call(fd), self.os.close.call_args_list)


if __name__ == "__main__":
    unittest.main()
