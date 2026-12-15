"""運用中の状態とセッションを保ったまま配置を移す。"""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from research_agent.infrastructure.storage import layout
from research_agent.infrastructure.storage.jobs import Jobs


class LayoutTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_repeated_start_keeps_database_and_files(self):
        db = Jobs(self.root / "jobs.sqlite3")
        db.initialize()
        db.seed("nightly_review", datetime(2026, 12, 15))
        for name in ("sessions.json", "guard.log", "assistant.lock"):
            (self.root / name).write_text(name)
        layout.prepare(self.root)
        layout.prepare(self.root)
        self.assertEqual((self.root / "logs/guard.log").read_text(), "guard.log")
        self.assertEqual((self.root / "state/sessions.json").read_text(), "sessions.json")
        self.assertEqual((self.root / "assistant.lock").read_text(), "assistant.lock")
        self.assertEqual(Jobs(self.root / "state/jobs.sqlite3").latest(), {"nightly_review": "2026-12-15T00:00"})

    def test_conflicts_stop_before_moving_any_state(self):
        (self.root / "sessions.json").write_text("original")
        (self.root / "logs").mkdir()
        (self.root / "guard.log").write_text("old")
        (self.root / "logs/guard.log").write_text("new")
        with self.assertRaises(ValueError):
            layout.prepare(self.root)
        self.assertEqual((self.root / "sessions.json").read_text(), "original")
        self.assertEqual((self.root / "logs/guard.log").read_text(), "new")

    def test_symlinks_are_not_followed(self):
        (self.root / "state").symlink_to(self.root)
        with self.assertRaises(ValueError):
            layout.prepare(self.root)
