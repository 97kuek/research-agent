"""Slack と接続せず、テストごとにダミーの設定と保存先を使う。"""

import importlib
import logging
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from uuid import uuid4

with (mock.patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      mock.patch("dotenv.load_dotenv"), mock.patch("dotenv.dotenv_values", return_value={})):
    from src import approvals, config, sessions, threadstate


def require_local_socket(folder):
    path = folder / "probe.sock"
    try:
        with socket.socket(socket.AF_UNIX) as probe:
            probe.bind(str(path))
    except PermissionError:
        raise unittest.SkipTest("この環境ではローカルソケットを開けません。") from None
    path.unlink()


def approval_files(folder):
    """対話・Claude Code・Codex の承認記録を同じ配置で一時フォルダに隔離する。"""
    return mock.patch.multiple(approvals, RUNTIME_DIR=folder, STATE_FILE=folder / "approvals.json",
                               LOCK_FILE=folder / "approvals.lock", LOG_FILE=folder / "guard.log")


def discover_notion(auth, title, *, kind="database"):
    """架空の検索結果を U1 の C1 で使える保存先にする。"""
    item = {"id": str(uuid4()), "title": title}
    target, = auth.discover("U1", "C1", [item], kind=kind, version=auth.version("U1"))
    _, binding = auth.authorize("U1", "C1", target["database"])
    return binding


def install_venv(work):
    """実験の承認時と実行時に照合する Python を一時作業場に用意する。"""
    python = work / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable).resolve())
    return python


MIDNIGHT = 1_800_025_200  # 日本時間の0時


class NightlyCase(unittest.TestCase):
    """管理先で登録した0時の予定を、一時 DB と架空の Slack で実行する。"""

    def setUp(self):
        from src import controls
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(threadstate, "THREADS_FILE", self.root / "threads.sqlite3"))
        self.enterContext(mock.patch.multiple(config, ALLOWED_USER_IDS={"U1", "U2"}, ADMIN_USER_IDS={"U1"},
                                              ADMIN_CHANNEL_ID="C9", RUNTIME_DIR=self.root,
                                              RESEARCH_ROOT=self.root / "research"))
        self.store = controls.store()
        self.store.sync_review(owner="U1", channel="C9", timezone="Asia/Tokyo", now=MIDNIGHT - 1)
        self.client = mock.Mock()
        self.turn = self.enterContext(mock.patch("src.isolated.run_once", autospec=True))


class BotTestCase(unittest.TestCase):
    """状態は一時的なフォルダに置く。"""

    KEY = "C1:100.1"
    starts_bot = False

    @classmethod
    def setUpClass(cls):
        # bot.py は読み込むときにログの出力先を設定するので、ほかのテストの出力に混ざらないよう止める
        with mock.patch("slack_bolt.App") as app, mock.patch("logging.basicConfig"):
            app.return_value.event.return_value = lambda handler: handler
            app.return_value.action.return_value = lambda handler: handler
            cls.bot = importlib.import_module("src.bot")

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.CRITICAL)
        self.enterContext(mock.patch.object(self.bot, "RUNTIME_DIR", self.folder))
        self.bot._seen_events.clear()
        self.enterContext(mock.patch.multiple(config, RUNTIME_DIR=self.folder, ENV_FILE=self.folder / ".env",
                                              NOTION_TOKENS={}))
        self.enterContext(mock.patch.object(threadstate, "THREADS_FILE", self.folder / "threads.sqlite3"))
        if not self.starts_bot:
            self.enterContext(threadstate.running())
        self.enterContext(approval_files(self.folder))
