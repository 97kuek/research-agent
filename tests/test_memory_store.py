"""同じスレッドを使う架空の二人で、メモの保存と共有の境界を確かめる。"""

import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src import memory_protection
from src.memory_store import Store


def revision(item):
    return {"id": item["id"], "version": item["version"]}


class MemoryStoreTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "memory"
        self.file = self.path / "MEMORY.md"
        self.store = Store(self.path)

    @patch.object(memory_protection, "protect")
    def test_upgrade_preserves_settings_and_exclusions_then_no_longer_needs_a_key(self, protect):
        runtime = self.path.parent
        settings = self.store.save("T", "U", "nickname", "アオ", targets={"C": "lab"})
        self.file.unlink()
        keys = runtime / "old-keys"
        keys.mkdir(mode=0o700)
        key = os.urandom(32)
        path = keys / hashlib.sha256(os.fsencode(self.path)).hexdigest()
        path.touch(mode=0o600)
        path.write_bytes(key)
        index = hmac.digest(key, b"memory/index/v1", "sha256")
        cipher = AESGCM(hmac.digest(key, b"memory/encryption/v1", "sha256"))

        def tag(*parts):
            return hmac.digest(index, json.dumps(parts).encode(), "sha256")

        db = self.path / "memory.sqlite3"
        db.touch(mode=0o600)
        conn = sqlite3.connect(db)
        with conn:
            conn.execute("CREATE TABLE records(id BLOB PRIMARY KEY, data BLOB)")
            conn.execute("INSERT INTO records VALUES (?,?)", (b"check", tag("check")))
            for bucket, data in [(tag("personal", "T", "U"), {settings["id"]: settings}),
                                 (tag("excluded", "C"), {"T": ["100.1"]})]:
                nonce = os.urandom(12)
                blob = nonce + cipher.encrypt(nonce, json.dumps(data).encode(), bucket)
                conn.execute("INSERT INTO records VALUES (?,?)", (bucket, blob))
        conn.close()
        def load():
            return memory_protection.open_store(runtime, runtime / "dummy", keys=keys)

        path.write_bytes(os.urandom(32))
        with self.assertRaises(ValueError):
            load()
        self.assertTrue(db.exists())
        path.write_bytes(key)
        self.assertEqual(load().own("T", "U"), [settings])
        self.assertFalse(db.exists())
        self.assertTrue(self.path.joinpath("memory.sqlite3.bak").exists())
        path.unlink()
        self.assertEqual(load().excluded("T", "C"), {"100.1"})
        self.assertFalse(load().excluded("T", "other"))
        self.file.unlink()
        with self.assertRaises(FileNotFoundError):
            load()

    def test_private_across_restart_workspace_and_admin(self):
        item = self.store.save("T", "U1", "preference", "冒頭に結論を書く")
        self.store.exclude("T", "C1", "123.45")
        self.assertEqual(list(self.path.iterdir()), [self.file])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertIn(item["text"], self.file.read_text())
        self.assertIn("123.45", self.file.read_text())
        store = Store(self.path)
        self.assertEqual(store.own("T", "U1"), [item])
        for team, user in (("T", "U2"), ("T2", "U1")):
            self.assertIsNone(store.get(team, user, item["id"], admin=True))
            with self.assertRaises(ValueError):
                store.delete(team, user, **revision(item), admin=True)
        store.delete("T", "U1", **revision(item))
        self.assertFalse(store.own("T", "U1"))
        self.assertNotIn(item["text"], self.file.read_text())
        self.assertEqual(store.excluded("T", "C1"), {"123.45"})
        self.assertFalse(store.excluded("T2", "C1"))

    def test_permissions_and_links_are_checked_on_each_access(self):
        for path in (self.path, self.file):
            mode = path.stat().st_mode & 0o777
            path.chmod(mode | 0o040)
            with self.assertRaises(PermissionError):
                self.store.own("T", "U1")
            path.chmod(mode)
        original = self.file.rename(self.path.parent / "outside.md")
        for link in (self.file.symlink_to, self.file.hardlink_to):
            link(original)
            with self.assertRaises(PermissionError):
                self.store.exclude("T", "C1", "123.45")
            self.file.unlink()
        self.assertNotIn("123.45", original.read_text())

    def test_markdown_in_text_cannot_create_records(self):
        text = '比較表\n\n## 共有事項\n<!-- {"status":"active"} -->\n> 引用\n</details>'
        item = self.store.save("T", "U1", "preference", text)
        self.assertIn("> ## 共有事項", self.file.read_text())
        self.assertEqual(Store(self.path).own("T", "U1"), [item])

    def test_concurrent_writers_keep_every_preference(self):
        def save(index):
            return Store(self.path).save("T", "U1", "preference", f"設定 {index}")

        with ThreadPoolExecutor(max_workers=4) as workers:
            saved = list(workers.map(save, range(12)))
        self.assertCountEqual(self.store.own("T", "U1"), saved)

    def test_malformed_file_or_changed_owner_is_never_overwritten(self):
        self.store.save("T", "U1", "preference", "図で説明")
        saved = self.file.read_text()
        cases = {
            "truncated": saved[:len(saved) // 2],
            "owner": saved.replace("U1", "U2"),
            "extra": saved + "不明な行\n",
            "orphan": saved.replace("</details>", "> 他の人の設定\n</details>"),
            "empty": saved.replace("図で説明", ""),
            "oversize": saved.replace("図で説明", "長" * 1001),
        }
        for name, broken in cases.items():
            with self.subTest(name):
                self.file.write_text(broken)
                with self.assertRaises(ValueError):
                    self.store.save("T", "U2", "preference", "表で説明")
                self.assertEqual(self.file.read_text(), broken)

    def test_manual_edit_invalidates_old_actions_and_survives_restart(self):
        old = self.store.save("T", "U1", "preference", "短く答える")
        self.file.write_text(self.file.read_text().replace("短く答える", "先に結論を書く"))
        with self.assertRaises(ValueError):
            self.store.delete("T", "U1", **revision(old))
        current, = self.store.own("T", "U1")
        self.assertEqual(current["text"], "先に結論を書く")
        self.assertNotEqual(revision(current), revision(old))
        self.assertEqual(Store(self.path).own("T", "U1"), [current])

    def test_manual_edits_to_pending_or_approved_text_require_fresh_approval(self):
        store = self.store
        item = store.save("T", "U1", "shared", "月曜", targets={"C": "青葉"})
        for day in ("火曜", "水曜"):
            self.file.write_text(self.file.read_text().replace(item["text"], day))
            with self.assertRaises(ValueError):
                store.decide("T", "U2", **revision(item), approve=True)
            self.assertFalse(store.shared("T", "C", "青葉"))
            pending, = Store(self.path).pending("T")
            self.assertEqual(pending["text"], day)
            item = store.decide("T", "U2", **revision(pending), approve=True)
            self.assertEqual(store.shared("T", "C", "青葉"), [item])

    def test_reconnect_and_stale_actions(self):
        def save(text, scope):
            return self.store.save("T", "U1", "nickname", text, targets={"C": scope})

        old = save("ユウ", "青葉")
        self.assertEqual(save("ユウ", "青葉"), old)
        with self.assertRaises(ValueError):
            save("別の呼び名", "青葉")
        current = save("ユウ", "若葉")
        with self.assertRaises(ValueError):
            self.store.delete("T", "U1", **revision(old))
        self.assertEqual(self.store.own("T", "U1"), [current])

    def test_sharing_requires_approval_and_exact_destination(self):
        store = self.store
        args = {"targets": {"C1": "青葉", "C2": "若葉"}, "source": "C1:青葉"}
        proposal = store.save("T", "U1", "shared", "予約は佐藤さんへ", **args)
        self.assertFalse(store.shared("T", "C1", "青葉"))
        active = store.decide("T", "U2", **revision(proposal), approve=True)
        self.assertEqual(store.shared("T", "C2", "若葉"), [active])
        self.assertFalse(store.shared("T", "C1", "別の研究"))
        self.assertFalse(store.shared("T2", "C1", "青葉"))
        edit = store.save("T", "U1", "shared", "予約は山田さんへ", **args, **revision(active))
        self.assertEqual(store.shared("T", "C1", "青葉"), [active])
        self.assertEqual(store.pending("T"), [edit])
        changed = store.decide("T", "U2", **revision(edit), approve=True)
        self.assertEqual(changed["text"], "予約は山田さんへ")
        self.assertEqual(store.shared("T", "C1", "青葉"), [changed])
        with self.assertRaises(ValueError):
            store.delete("T", "U1", **revision(active))
        stale = store.save("T", "U1", "shared", "予約は鈴木さんへ", **args, **revision(changed))
        del args["targets"]["C2"]
        reduced = store.save("T", "U1", "shared", changed["text"], **args, **revision(changed))
        with self.assertRaises(ValueError):
            store.decide("T", "U2", **revision(stale), approve=True)
        self.assertFalse(store.shared("T", "C2", "若葉"))
        self.assertEqual(store.shared("T", "C1", "青葉"), [reduced])

    def test_expiry_stops_pending_approval_and_active_reply(self):
        with patch("src.memory_store.time.time", return_value=10):
            for approve in (True, False):
                item = self.store.save("T", "U1", "shared", f"確認 {approve}", targets={"C": "青葉"},
                                       expires=11, admin=True)
                self.assertEqual(item["status"], "pending")
                if approve:
                    self.store.decide("T", "U1", **revision(item), approve=True)
        with self.assertRaises(ValueError):
            self.store.decide("T", "U2", **revision(item), approve=True)
        self.assertFalse(self.store.pending("T"))
        self.assertFalse(self.store.shared("T", "C", "青葉"))

    def test_only_reply_settings_and_approved_sharing_are_supported(self):
        with self.assertRaises(ValueError):
            self.store.save("T", "U1", "note", "個人メモ")
