"""Slack と接続せず、テストごとにダミーの設定と保存先を使う。"""

import importlib
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

with (mock.patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      mock.patch("dotenv.load_dotenv"), mock.patch("dotenv.dotenv_values", return_value={})):
    from src import approvals, config, sessions, threadstate


class BotTestCase(unittest.TestCase):
    """状態は一時的なフォルダに置く。"""

    KEY = "C1:100.1"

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
        self.enterContext(mock.patch.multiple(self.bot, RUNTIME_DIR=self.folder, seen_events=set()))
        self.enterContext(mock.patch.multiple(config, RUNTIME_DIR=self.folder, ENV_FILE=self.folder / ".env",
                                              NOTION_TOKENS={}))
        self.enterContext(mock.patch.object(sessions, "SESSIONS_FILE", self.folder / "sessions.json"))
        self.enterContext(mock.patch.object(threadstate, "THREADS_FILE", self.folder / "threads.json"))
        self.enterContext(mock.patch.multiple(approvals, RUNTIME_DIR=self.folder,
                                              STATE_FILE=self.folder / "approvals.json",
                                              LOCK_FILE=self.folder / "approvals.lock",
                                              LOG_FILE=self.folder / "guard.log"))
