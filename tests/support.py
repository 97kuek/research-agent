"""テストの共通の準備。状態を一時フォルダに置き、Slack と CLI を偽物に差し替えた assistant（AssistantTestCase）と、偽の CLI が使う関数。

実行: uv run python -m unittest discover -s tests
"""

import importlib
import json
import logging
import os
import runpy
import signal
import tempfile
import threading
import traceback
import unittest
import warnings
from pathlib import Path
from unittest import mock

# config.py は Slack のトークンを環境変数から読むので、試すときは仮の値を入れておく
for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import runner as runner_module
from research_agent.infrastructure.entrypoints import notifications
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.slack import channels, conversation, replies
from research_agent.infrastructure.storage import approvals, experiments, profiles, sessions, threadstate, traces

dispatch_hook = runpy.run_path(str(prompts.AGENTS_DIR / "hooks/pre_tool_use.py"))["dispatch"]

KEY = "C1:100.1"
SESSION = "session-1"
REPLY = "返答"
HINT_SUFFIX = "\n\n" + prompts.WATCHING_HINT  # どの依頼の末尾にも付く（test_watching.py で確かめる）


def init(on_event):
    """claude は最初のイベントでセッション ID を出す。"""
    on_event({"type": "system", "subtype": "init", "session_id": SESSION})


def die(on_event=None):
    os.kill(os.getpid(), signal.SIGKILL)


def init_and_die(on_event):
    init(on_event)
    die()


class AssistantTestCase(unittest.TestCase):
    """状態は一時的なフォルダに置き、Claude の実行と投稿はファイルに残す（子プロセスの分も読めるように）。"""

    @classmethod
    def setUpClass(cls):
        # assistant.py は読み込むときにログの出力先を設定するので、ほかのテストの出力に混ざらないよう止める
        with mock.patch("slack_bolt.App") as app, mock.patch("logging.basicConfig"):
            app.return_value.event.side_effect = lambda name: lambda handler: handler
            app.return_value.action.side_effect = lambda name: lambda handler: handler
            cls.assistant = importlib.import_module("research_agent.infrastructure.entrypoints.assistant")
            cls.dispatch = importlib.import_module("research_agent.infrastructure.entrypoints.dispatch")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.client = mock.MagicMock()
        self.client.auth_test.return_value = {"user_id": "BOT", "bot_id": "B1"}
        self.client.chat_postMessage.return_value = {"ts": "300.1"}
        self.profile = profiles.Profile("default", "指示", "{}", self.folder / "work")
        self.enterContext(mock.patch.dict(os.environ, AGENT_USER="U1", AGENT_APPROVAL_DIR=str(self.profile.work_dir)))
        self.during_claude = init
        self.mocks = {name: mock.Mock() for name in ("stop_leftovers", "socket")}
        store = self.assistant.schedule.Jobs(self.folder / "jobs.sqlite3")
        store.initialize()
        patches = (
            (self.assistant, "ALLOWED_USER_IDS", {"U1", "test"}),
            (self.assistant.schedule, "store", store),
            (self.assistant.schedule, "active", {}),
            (approvals, "RUNTIME_DIR", self.folder),
            (approvals, "STATE_FILE", self.folder / "approvals.json"),
            (approvals, "LOCK_FILE", self.folder / "approvals.lock"),
            (approvals, "LOG_FILE", self.folder / "guard.log"),
            (threadstate, "THREADS_FILE", self.folder / "threads.json"),
            (traces, "TRACE_FILE", self.folder / "traces.jsonl"),
            (sessions, "SESSIONS_FILE", self.folder / "sessions.json"),
            (experiments, "STATE_FILE", self.folder / "experiments.json"),
            (notifications, "notifications", notifications.Notifications()),
            (notifications, "start", lambda client, on_finish=None: None),
            (self.assistant.discovery, "start", lambda: None),
            (self.assistant.schedule, "start", lambda client: None),
            (self.assistant.monitor, "start", lambda *args: None),
            (channels, "refresh", lambda client, channel: self.profile),
            (channels, "for_channel", lambda client, channel: self.profile),
            # 招待されたチャンネルの登録（channels.register）が、本物の設定とホームに書かないようにする
            (profiles, "CHANNELS_FILE", self.folder / "channels.toml"),
            (profiles, "REGISTER_ROOT", self.folder / "home"),
            (channels, "_channel_names", {}),
            (self.assistant, "RUNTIME_DIR", self.folder / "runtime"),
            (conversation, "RUNTIME_DIR", self.folder),
            (self.assistant, "WORK_DIR", self.folder / "work"),
            (runner_module, "run_claude", self.fake_claude),
            (replies, "reply", self.fake_post),
            (self.assistant, "stop_leftovers", self.mocks["stop_leftovers"]),
            (self.assistant, "SocketModeHandler", self.mocks["socket"]),
            (self.assistant.app, "client", self.client),
        )
        for target, attr, value in patches:
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def report_channel(self):
        self.enterContext(mock.patch.object(channels, "ALLOWED_USER_IDS", {"U1"}))
        self.enterContext(mock.patch.object(channels, "current_entry", side_effect=lambda *_: {
            "profile": self.profile.name, "work_dir": str(self.profile.work_dir), "auto_review": self.profile.auto_review,
        }))

    def fake_claude(self, prompt, session, model, profile, on_event, env=None):
        run = {"prompt": prompt.removesuffix(HINT_SUFFIX), "session": session, "model": model, "effort": profile.effort, "system": profile.prompt}
        self._append("claude.jsonl", run)
        self.during_claude(on_event)
        return ModelResult(REPLY, SESSION)

    def fake_post(self, client, channel, thread_ts, text, *, footer="", blocks=(), report_key=None):
        self.blocks = blocks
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
        self.dispatch.run_turn(self.client, event, prompt, model, **kwargs)

    def start_assistant(self):
        """assistant を起動して、続きのターンが終わるのを待つ。"""
        self.assistant.main()
        for thread in threading.enumerate():
            if thread.name.startswith("resume-"):
                thread.join(30)

    def in_assistant_process(self, work):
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
        status = self.in_assistant_process(work)
        self.assertTrue(os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, f"not killed: {status}")
