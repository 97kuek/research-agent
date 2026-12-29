"""CLI セッションとスレッドの保存を、一時ファイルだけで確認する。"""

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

with (patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      patch("dotenv.load_dotenv"), patch("dotenv.dotenv_values", return_value={})):
    from src import sessions, threadstate


class StateTests(unittest.TestCase):
    key = "C1:100.1"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "runtime"
        self.enterContext(patch.object(threadstate, "THREADS_FILE", root / "threads.json"))
        self.enterContext(patch.object(sessions, "SESSIONS_FILE", root / "sessions.json"))

    def test_failed_write_preserves_last_record_and_cleans_up(self):
        threadstate.update(self.key, model="astra")
        with self.assertRaises(TypeError):
            threadstate.update(self.key, model=object())
        self.assertEqual(threadstate.get(self.key), {"model": "astra"})
        path = threadstate.THREADS_FILE
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_damaged_records_are_never_overwritten(self):
        for path, save in [(sessions.SESSIONS_FILE, sessions.register), (threadstate.THREADS_FILE, threadstate.update)]:
            with self.subTest(path=path.name):
                save(self.key)
                path.write_text("{")
                with self.assertRaises(json.JSONDecodeError):
                    save("C1:100.2")
                self.assertEqual(path.read_text(), "{")

    def test_delayed_or_replayed_watch_changes_do_not_overwrite_newer_instructions(self):
        self.assertTrue(threadstate.set_watch(self.key, "123.000001", enabled=False))
        self.assertFalse(threadstate.set_watch(self.key, "122.999999", enabled=True))
        self.assertFalse(threadstate.set_watch(self.key, "123.000001", enabled=True))
        self.assertFalse(threadstate.accepts_reply(threadstate.get(self.key), "124.1"))
        self.assertTrue(threadstate.set_watch(self.key, "124.2", enabled=True))
        self.assertFalse(threadstate.accepts_reply(threadstate.get(self.key), "124.1"))
        self.assertTrue(threadstate.accepts_reply(threadstate.get(self.key), "124.3"))

    def test_concurrent_turns_keep_both_sessions_and_exchanges(self):
        barrier = threading.Barrier(2, timeout=5)

        def record(provider):
            with threadstate.turn(self.key, provider, user="U1"):
                barrier.wait()
                sessions.save(self.key, provider + "-id", provider)
                threadstate.remember(self.key, "scope", "claude", "U1", provider, "回答", [provider])
                barrier.wait()
                self.assertEqual(set(threadstate.get(self.key)["turns"]), {"claude", "codex"})
                barrier.wait()

        providers = ["claude", "codex"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(record, providers))
        self.assertEqual(threadstate.get(self.key)["turns"], {})
        text, files = threadstate.handoff(self.key, "scope", "codex", {"U1"})
        self.assertCountEqual(files, providers)
        sessions.register(self.key)
        for provider in providers:
            self.assertIn(provider, text)
            self.assertEqual(sessions.get(self.key, provider), provider + "-id")
