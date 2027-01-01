"""再起動と添付の共通環境。子プロセスで処理を中断し、同じ一時フォルダから復旧する。"""

import json
import os
import signal
import threading
import traceback
import warnings
from unittest import mock

from bot_case import BotTestCase
from src import profiles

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

    starts_bot = True

    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.client.chat_postMessage.return_value = {"ts": "300.1"}
        self.profile = profiles.Profile("default", "指示", "{}", self.folder / "work")
        self.during_claude = init
        self.enterContext(mock.patch.object(self.bot.config, "ALLOWED_USER_IDS", {"U1"}))
        self.mocks = {"stop_leftovers": mock.Mock()}
        self.enterContext(mock.patch.object(profiles, "for_channel", lambda client, channel: self.profile))
        self.enterContext(mock.patch.multiple(
            self.bot, WORK_DIR=self.profile.work_dir,
            run_claude=self.fake_claude, stop_leftovers=self.mocks["stop_leftovers"]))
        self.enterContext(mock.patch.object(self.bot.slack_delivery, "post_reply", self.fake_post))
        self.enterContext(mock.patch.object(self.bot.memory, "start"))
        self.enterContext(mock.patch.object(self.bot.scheduler, "start"))
        self.enterContext(mock.patch.object(self.bot.app, "client", self.client))

    def fake_claude(self, prompt, session, model, profile, on_event, env=None):
        run = {"prompt": prompt, "session": session, "model": model, "effort": profile.effort, "system": profile.prompt}
        self._append("claude.jsonl", run)
        self.during_claude(on_event)
        return REPLY, SESSION, False

    def fake_post(self, client, channel, thread_ts, text, *, reply_id=None, metadata=None, footer=None):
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
        """本番と同様に、再開処理が終わるまで Bot の DB 接続を維持する。"""
        previous = set(threading.enumerate())

        def wait_for_resume():
            for thread in threading.enumerate():
                if thread not in previous and thread.name.startswith("resume-"):
                    thread.join(30)
                    self.assertFalse(thread.is_alive(), f"再開処理が完了しませんでした。{thread.name}")

        with mock.patch.object(self.bot, "_serve_slack", wait_for_resume):
            self.bot.main()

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
