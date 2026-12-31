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
            token, binding = Auth(self.root, self.tokens).authorize("U1", "C1", current.key)
            self.assertEqual((token, binding), (self.tokens["U1"], current))
        self.assertEqual(path.stat().st_mtime, 1)
        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
        for path in private.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(self.tokens["U1"].encode(), path.read_bytes())
        # 元の鍵で作成したオブジェクトが残っても、交換後の保存先にはアクセスできない。
        replacement = Auth(self.root, {"U1": "synthetic-new-key"})
        fresh = discover_notion(replacement, "議事録")
        self.assertEqual(self.auth.credentials("U1"), (None, None))
        for auth, key in ((self.auth, current.key), (self.auth, fresh.key), (replacement, current.key)):
            with self.assertRaises(ValueError):
                auth.authorize("U1", "C1", key)

    def test_reject_linked_state_directory(self):
        other = self.root / "other"
        other.mkdir()
        (other / "notion").symlink_to(self.root / "notion")
        with self.assertRaises(PermissionError):
            Auth(other, self.tokens)
