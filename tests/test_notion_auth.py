"""テスト用の認証情報だけで、Slack の利用者とチャンネルをまたいだ接続を検査する。"""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from src.notion_auth import Auth


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tokens = {"U1": "synthetic-key-alice", "U2": "synthetic-key-bob"}
        self.auth = Auth(self.root, self.tokens)
        self.source = str(uuid4())
        self.version = self.auth.version("U1")

    def bind(self, owner="U1", channel="C1", source=None, name="議事録", write=False, kind="database"):
        return self.auth.bind(owner, channel, source or self.source, name, write,
                              version=self.auth.version(owner), kind=kind)

    def test_owner_and_channel_scope(self):
        first = self.bind()
        second = self.bind(source=uuid4().hex, name="文献", write=True)
        other_channel = self.bind(channel="C2")
        other_user = self.bind(owner="U2")
        self.assertEqual(len({row.key for row in (first, second, other_channel, other_user)}), 4)
        self.assertCountEqual(self.auth.bindings("U1", "C1"), [first, second])
        self.assertEqual(self.auth.bindings("U1", "C2"), [other_channel])
        self.assertEqual(self.auth.bindings("U2", "C1"), [other_user])
        self.assertFalse(self.auth.unbind("U2", "C1", first.key))
        self.assertFalse(self.auth.unbind("U1", "C2", first.key))
        self.assertTrue(self.auth.unbind("U1", "C1", first.key))
        self.assertFalse(self.auth.unbind("U1", "C1", first.key))
        self.assertEqual(self.auth.bindings("U1", "C1"), [second])
        self.assertNotEqual(self.bind().key, first.key)

    def test_permission_changes_replace_binding_but_renames_keep_it(self):
        initial = self.bind()
        renamed = self.bind(source=self.source.replace("-", ""), name="研究会")
        self.assertEqual(renamed.key, initial.key)
        self.assertFalse(renamed.write)
        write = self.bind(write=True)
        final = self.bind(write=False)
        self.assertEqual(len({row.key for row in (initial, write, final)}), 3)
        self.assertEqual(self.auth.bindings("U1", "C1"), [final])
        with self.assertRaises(ValueError):
            self.bind(write="false")

    def test_parent_page_and_database_cannot_share_a_permission_key(self):
        database = self.bind()
        page = self.bind(kind="page")
        self.assertNotEqual(page.key, database.key)
        self.assertEqual(self.bind(kind="page", name="研究会").key, page.key)
        writable = self.bind(kind="page", write=True)
        self.assertNotEqual(writable.key, page.key)
        self.assertEqual(Auth(self.root, self.tokens).bindings("U1", "C1"), [writable])
        with self.assertRaises(ValueError):
            self.bind(kind="workspace")
        self.assertNotEqual(self.bind(kind="database", write=True).key, writable.key)

    def test_missing_token_and_stale_dialog_cannot_bind(self):
        self.assertIsNone(self.auth.version("U3"))
        self.assertEqual(self.auth.bindings("U3", "C1"), [])
        with self.assertRaises(ValueError):
            self.auth.access_token("U3")
        for owner, version in (("U3", None), ("U1", self.auth.version("U2")), ("U1", "")):
            with self.assertRaises(ValueError):
                self.auth.bind(owner, "C1", self.source, "議事録", version=version)
        self.assertEqual(self.auth.bindings("U1", "C1"), [])

    def test_restart_preserves_scope_without_writing_secrets(self):
        current = self.bind()
        restarted = Auth(self.root, self.tokens)
        self.assertEqual(restarted.version("U1"), self.version)
        self.assertEqual(restarted.bindings("U1", "C1"), [current])
        self.assertEqual(restarted.access_token("U1", version=self.version), self.tokens["U1"])
        private = self.root / "notion"
        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
        for path in private.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for secret in self.tokens.values():
                self.assertNotIn(secret.encode(), path.read_bytes())
                self.assertNotIn(secret, repr(current))

    def test_rotation_and_removal_are_per_owner_and_do_not_reactivate_old_grants(self):
        self.bind()
        other = self.bind(owner="U2")
        rotated = Auth(self.root, self.tokens | {"U1": "replacement"})
        self.assertNotEqual(rotated.version("U1"), self.version)
        self.assertEqual(rotated.bindings("U1", "C1"), [])
        self.assertEqual(rotated.bindings("U2", "C1"), [other])
        with self.assertRaises(ValueError):
            self.auth.access_token("U1")
        with self.assertRaises(ValueError):
            rotated.access_token("U1", version=self.version)
        Auth(self.root, {})
        restored = Auth(self.root, self.tokens)
        self.assertNotEqual(restored.version("U1"), self.version)
        for owner in self.tokens:
            self.assertEqual(restored.bindings(owner, "C1"), [])

    def test_concurrent_selections_keep_one_key(self):
        with ThreadPoolExecutor(max_workers=4) as workers:
            keys = set(workers.map(lambda _: self.bind().key, range(8)))
        self.assertEqual(len(keys), 1)

    def test_reject_linked_state_directory(self):
        other = self.root / "other"
        other.mkdir()
        (other / "notion").symlink_to(self.root / "notion")
        with self.assertRaises(PermissionError):
            Auth(other, self.tokens)
