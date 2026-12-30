"""CLI セッションとスレッドの保存を、一時ファイルだけで確認する。"""

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from bot_case import sessions, threadstate
from src import controls, state_file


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

    def test_startup_migrates_restored_ids_and_cards_only_once(self):
        current = {"codex": {"id": "active", "scope": ["lab", {"owner": "U2"}]}}
        old = {"id": "old", "card": "101.1", "owner": "U1", "scope": "lab", "channel": "C1",
               "source_thread": self.key, "at": 10, "title": "比較", "command": "python compare.py"}
        card = {"ts": "101.2", "token": "new", "values": {"owner": "U2", "scope": "other"}}
        state_file.write(sessions.SESSIONS_FILE, {self.key: "claude-id", "C1:2": current, "C1:3": None})
        threadstate.update(self.key, experiment_card=old, experiment_cards={"U2": card}, model="sol")
        sessions.migrate_legacy_ids()
        threadstate.migrate_experiment_cards()
        with patch.object(state_file, "write") as write:
            sessions.migrate_legacy_ids()
            threadstate.migrate_experiment_cards()
            self.assertEqual(sessions.load(), {self.key: {"claude": {"id": "claude-id"}}, "C1:2": current, "C1:3": None})
            for provider in ("claude", "codex"):
                session, _ = sessions.for_turn(self.key, provider, ["lab"], "U1", "lab", review=None, prior_review=False)
                self.assertIsNone(session)
            self.assertNotIn("experiment_card", threadstate.get(self.key))
            self.assertEqual(threadstate.get(self.key)["model"], "sol")
            self.assertEqual(controls._cards(self.key, "experiment")["U2"], card)
            self.assertIsNone(controls.matching_card(self.key, "U2", "experiment", "101.1", "old"))
            migrated = controls.matching_card(self.key, "U1", "experiment", "101.1", "old", consume=False)
            self.assertEqual(migrated["values"], {k: v for k, v in old.items() if k not in ("id", "card")})
            write.assert_not_called()

    def test_migration_keeps_newer_cards_and_leaves_incomplete_records_inactive(self):
        old = {"id": "old", "card": "101.1", "owner": "U1", "scope": "lab", "channel": "C1",
               "at": 10, "title": "比較"}
        current = {"U1": {"ts": "101.2"}}
        threadstate.update(self.key, experiment_card=old, experiment_cards=current)
        threadstate.update("C1:2", experiment_card={**old, "owner": None})
        threadstate.update("C1:3", experiment_card={**old, "scope": None})
        threadstate.update("C2:4", experiment_card=old)
        threadstate.migrate_experiment_cards()
        self.assertEqual(threadstate.get(self.key), {"experiment_cards": current})
        for key in ("C1:2", "C1:3", "C2:4"):
            self.assertEqual(controls._cards(key, "experiment"), {})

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
                sessions.save(self.key, provider + "-id", provider, ["lab"])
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
            session, _ = sessions.for_turn(self.key, provider, ["lab"], "U1", "target", review=None, prior_review=False)
            self.assertEqual(session, provider + "-id")
