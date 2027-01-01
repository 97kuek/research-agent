"""実際の Slack・ログイン情報・運用フォルダを使わずに起動経路を確かめる。"""

import io
import signal
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from bot_case import config
from src import startup


class StartupTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.runtime = root / "runtime"
        self.enterContext(patch.object(startup, "ROOT", root))
        self.enterContext(patch.multiple(
            config, ROOT_DIR=root, ENV_FILE=root / ".env", RUNTIME_DIR=self.runtime,
            RESEARCH_ROOT=root.parent / "research-test", WORK_DIR=self.runtime / "work",
            SLACK_BOT_TOKEN="xoxb-example", SLACK_APP_TOKEN="xapp-example",
            ADMIN_USER_IDS={"U1"}, ALLOWED_USER_IDS={"U1"}, ADMIN_CHANNEL_ID="",
            DEFAULT_MODEL="sol", SCHEDULE_TIMEZONE="UTC",
        ))
        self.probe = self.enterContext(patch.object(startup, "_available", return_value=True))
        self.enterContext(patch.object(startup.shutil, "which", return_value="installed"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def test_check_is_local_and_distinguishes_missing_login_from_optional_tools(self):
        for missing, expected in (("bwrap", 0), ("codex", startup.CONFIG_ERROR)):
            with self.subTest(missing=missing):
                self.probe.side_effect = lambda argv, env: missing not in argv[0]
                self.assertEqual(startup._worker(True), expected)
                self.assertFalse(self.runtime.exists())
        self.assertNotIn("xoxb-example", self.output.getvalue())

    def test_invalid_setup_stops_before_slack_without_printing_values(self):
        with patch.multiple(config, SLACK_APP_TOKEN="secret", ALLOWED_USER_IDS={"U2"}, RESEARCH_ROOT=self.runtime):
            self.assertEqual(startup._worker(False), startup.CONFIG_ERROR)
        text = self.output.getvalue()
        for key in ("SLACK_APP_TOKEN", "ADMIN_USER_IDS", "RESEARCH_ROOT"):
            self.assertIn(key, text)
        self.assertNotIn("secret", text)
        self.assertNotIn("U2", text)

    def test_log_rejects_links_and_restarts_only_after_an_unexpected_exit(self):
        self.runtime.mkdir()
        log = self.runtime / "bot.log"
        log.symlink_to(self.runtime / "private")
        with patch.object(startup.subprocess, "Popen") as popen, patch.object(startup.time, "sleep") as wait:
            self.assertEqual(startup._serve(), startup.CONFIG_ERROR)
            popen.assert_not_called()
            self.assertFalse(log.exists())
            log.unlink()
            worker = MagicMock(stdout=["worker log\n"])
            worker.wait.side_effect = [1, startup.CONFIG_ERROR]
            popen.return_value.__enter__.return_value = worker
            self.assertEqual(startup._serve(), startup.CONFIG_ERROR)
            wait.assert_called_once_with(10)
            self.assertEqual(log.read_text().count("worker log"), 2)
            self.assertEqual(log.stat().st_mode & 0o077, 0)

    def test_stop_wins_even_when_worker_cleanup_fails(self):
        with patch.object(startup.subprocess, "Popen") as popen, patch.object(startup.time, "sleep") as wait:
            worker = popen.return_value.__enter__.return_value

            def stop_during_wait():
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
                return 1

            worker.wait.side_effect = stop_during_wait
            self.assertEqual(startup._serve(), 0)
            worker.terminate.assert_called_once()
            wait.assert_not_called()

    def test_only_a_fresh_slack_connection_confirms_the_new_worker(self):
        for hello in (False, True):
            with (self.subTest(hello=hello),
                  patch.object(startup.deployment, "switch", return_value={"sha": "latest"}),
                  patch.object(startup.deployment, "restore") as rollback,
                  patch.object(startup.threading, "Timer") as timer,
                  patch.object(startup.subprocess, "Popen") as popen):
                online = ["date INFO src.bot Slack Socket Mode hello received\n"]
                exits = [(startup.deployment.RESTART, online), (startup.CONFIG_ERROR, online if hello else [])]
                if not hello:
                    exits.append((startup.CONFIG_ERROR, online))
                popen.side_effect = [MagicMock(__enter__=MagicMock(return_value=MagicMock(
                    stdout=lines, wait=MagicMock(return_value=code)))) for code, lines in exits]
                self.assertEqual(startup._serve(), startup.CONFIG_ERROR)
                timer.assert_called_once()
                timer.return_value.cancel.assert_called()
                if hello:
                    rollback.assert_not_called()
                else:
                    rollback.assert_called_once_with({"sha": "latest"})
