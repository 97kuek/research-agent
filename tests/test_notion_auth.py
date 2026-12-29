"""接続先の記録に鍵を残さず、他者が読める場所にも書かない。"""

import os
import tempfile
import unittest
from pathlib import Path

from bot_case import discover_notion
from src.notion_auth import Auth


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tokens = {"U1": "synthetic-key-alice"}
        self.auth = Auth(self.root, self.tokens)

    def test_restart_preserves_scope_without_writing_secrets(self):
        current = discover_notion(self.auth, "議事録")
        private = self.root / "notion"
        path = private / "bindings.sqlite3"
        os.utime(path, (1, 1))
        # 別の依頼が更新中でも、鍵が同じなら読み取りだけで確認できる。
        with self.auth._db(write=True):
            self.assertEqual(Auth(self.root, self.tokens).binding("U1", "C1", current.key), current)
        self.assertEqual(path.stat().st_mtime, 1)
        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
        for path in private.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(self.tokens["U1"].encode(), path.read_bytes())

    def test_reject_linked_state_directory(self):
        other = self.root / "other"
        other.mkdir()
        (other / "notion").symlink_to(self.root / "notion")
        with self.assertRaises(PermissionError):
            Auth(other, self.tokens)
