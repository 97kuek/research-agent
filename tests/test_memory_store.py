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

from src import memory_migration, memory_protection
from src.memory_store import Store


def revision(item):
    return {"id": item["id"], "version": item["version"]}


class MemoryStoreTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "memory"
        self.file = self.path / "T/users/U1/MEMORY.md"
        self.index = self.path / "index.sqlite3"
        self.store = Store(self.path)

    @patch.object(memory_protection, "protect")
    def test_upgrade_preserves_settings_and_exclusions_then_no_longer_needs_a_key(self, protect):
        runtime = self.path.parent
        settings = dict(id="A", version=1, kind="nickname", team="T", owner="U1", text="アオ",
                        status="active", targets={"C": "lab"}, expires=0, updated=1)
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
            for bucket, data in [(tag("personal", "T", "U1"), {settings["id"]: settings}),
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
        current, = load().personal("T", "U1")
        self.assertEqual(current, dict(settings, kind="personal", section="呼び名", use="style", basis="stated"))
        self.assertFalse(db.exists())
        self.assertTrue(self.path.joinpath("memory.sqlite3.bak").exists())
        path.unlink()
        self.assertEqual(load().excluded("T", "C"), {"100.1"})
        self.assertFalse(load().excluded("T", "other"))
        self.file.unlink()
        with self.assertRaises(FileNotFoundError):
            load()

    def test_private_across_restart_workspace_and_admin(self):
        item = self.store.save("T", "U1", "personal", "冒頭に結論を書く")
        self.store.exclude("T", "C1", "123.45", "123.46", "123.45")
        with self.assertRaises(ValueError):
            self.store.exclude("T", "C1", "123.47", "")
        self.assertFalse((self.path / "MEMORY.md").exists())
        self.assertTrue(self.index.exists())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertIn(item["text"], self.file.read_text())
        self.assertNotIn("123.45", self.file.read_text())
        self.assertNotIn(item["id"], self.file.read_text())
        self.assertNotIn(item["text"].encode(), self.index.read_bytes())
        store = Store(self.path)
        self.assertEqual(store.personal("T", "U1"), [item])
        for team, user in (("T", "U2"), ("T2", "U1")):
            self.assertIsNone(store.get(team, user, item["id"], admin=True))
            with self.assertRaises(ValueError):
                store.delete(team, user, **revision(item), admin=True)
        store.delete("T", "U1", **revision(item))
        self.assertFalse(store.personal("T", "U1"))
        self.assertNotIn(item["text"], self.file.read_text())
        self.assertEqual(store.excluded("T", "C1"), {"123.45", "123.46"})
        self.assertFalse(store.excluded("T2", "C1"))

    def test_permissions_and_links_are_checked_on_each_access(self):
        self.store.save("T", "U1", "personal", "短く")
        for path in (self.path, self.index, self.file.parent, self.file):
            mode = path.stat().st_mode & 0o777
            path.chmod(mode | 0o040)
            with self.assertRaises(PermissionError):
                self.store.personal("T", "U1")
            path.chmod(mode)
        original = self.file.rename(self.path.parent / "outside.md")
        for link in (self.file.symlink_to, self.file.hardlink_to):
            link(original)
            with self.assertRaises(PermissionError):
                self.store.save("T", "U1", "personal", "123.45")
            self.store.exclude("T", "C1", "123.45")
            self.assertEqual(self.store.excluded("T", "C1"), {"123.45"})
            self.file.unlink()
        self.assertNotIn("123.45", original.read_text())

    def test_markdown_in_text_cannot_create_records(self):
        text = '比較表\n\n## 共有事項\n<!-- {"status":"active"} -->\n> 引用\n</details>'
        item = self.store.save("T", "U1", "personal", text)
        self.assertIn("  ## 共有事項", self.file.read_text())
        self.assertEqual(Store(self.path).personal("T", "U1"), [item])

    def test_concurrent_writers_keep_every_preference(self):
        def save(index):
            return Store(self.path).save("T", "U1", "personal", f"設定 {index}")

        with ThreadPoolExecutor(max_workers=4) as workers:
            saved = list(workers.map(save, range(12)))
        self.assertCountEqual(self.store.personal("T", "U1"), saved)

    def test_malformed_file_or_changed_owner_is_never_overwritten(self):
        self.store.save("T", "U1", "personal", "図で説明")
        self.store.save("T", "U1", "personal", "ここでは短く", targets={"C1": "lab"})
        saved = self.file.read_text()
        cases = {
            "truncated": saved[:len(saved) // 2],
            "title": saved.replace("個人メモリー", "研究室のメモリー"),
            "extra": saved + "不明な行\n",
            "orphan": saved + "- ほかの文\n",
            "empty": saved.replace("図で説明", ""),
            "oversize": saved.replace("図で説明", "長" * 1001),
            "swap": saved.replace("- 図で説明\n- ここでは短く", "- ここでは短く\n- 図で説明"),
        }
        for name, broken in cases.items():
            with self.subTest(name):
                self.file.write_text(broken)
                with self.assertRaises(ValueError):
                    self.store.save("T", "U1", "personal", "表で説明")
                other = self.store.save("T", "U2", "personal", "表で説明")
                self.assertEqual(self.store.personal("T", "U2"), [other])
                self.assertEqual(self.file.read_text(), broken)

    def test_manual_edit_invalidates_old_actions_and_survives_restart(self):
        old = self.store.save("T", "U1", "personal", "短く答える", basis="inferred")
        self.file.write_text(self.file.read_text().replace("短く答える", "先に結論を書く"))
        with self.assertRaises(ValueError):
            self.store.delete("T", "U1", **revision(old))
        current, = self.store.personal("T", "U1")
        self.assertEqual(current["text"], "先に結論を書く")
        self.assertNotEqual(revision(current), revision(old))
        self.assertEqual(current["basis"], "stated")
        self.assertNotIn("（推測）", self.file.read_text())
        self.assertEqual(Store(self.path).personal("T", "U1"), [current])

    def test_manual_edits_to_pending_or_approved_text_require_fresh_approval(self):
        store = self.store
        personal = store.save("T", "U1", "personal", "短く回答")
        item = store.save("T", "U1", "shared", "月曜", targets={"C": "青葉"})
        shared = self.path / "T/workspace/MEMORY.md"
        # 個人の整理は共有文書の状態に、共有の審査は本人の設定に依存しない。
        shared.chmod(0o640)
        self.assertEqual(store.personal("T", "U1"), [personal])
        shared.chmod(0o600)
        self.file.chmod(0o640)
        self.assertEqual(store.get("T", "U1", item["id"], shared=True), item)
        with self.assertRaises(PermissionError):
            store.visible("T", "C", "青葉", "U1")
        self.file.chmod(0o600)
        for day in ("火曜", "水曜"):
            shared.write_text(shared.read_text().replace(item["text"], day))
            with self.assertRaises(ValueError):
                store.decide("T", "U2", **revision(item), approve=True)
            self.assertFalse(store.shared("T", "C", "青葉"))
            pending, = Store(self.path).pending("T")
            self.assertEqual(pending["text"], day)
            item = store.decide("T", "U2", **revision(pending), approve=True)
            self.assertEqual(store.shared("T", "C", "青葉"), [item])

    def test_team_and_user_ids_must_be_safe_path_components(self):
        for team, owner in (("../a", "U1"), ("T", ".."), ("T", "U/sub"), ("T", "/tmp")):
            with self.assertRaises(ValueError):
                self.store.save(team, owner, "personal", "短く")
        outside = self.path.parent / "other"
        outside.mkdir(mode=0o700)
        (self.path / "T").symlink_to(outside)
        with self.assertRaises(PermissionError):
            self.store.save("T", "U1", "personal", "短く")
        self.assertFalse(list(outside.iterdir()))

    def test_split_legacy_markdown_restarts_after_interrupted_publication(self):
        self.index.unlink()
        legacy = self.path / "MEMORY.md"
        backup = self.path / "MEMORY.md.bak"
        (self.path / "memory.sqlite3.bak").touch(mode=0o600)
        lines = ["# メモリー", ""]
        for i, (owner, kind, text) in enumerate((("U1", "nickname", "青"), ("U2", "preference", "短く"),
                                                 ("U2", "shared", "ゼミは月曜"))):
            row = dict(id=str(i), team="T", owner=owner, kind=kind, expires=0, updated=1, targets={"C": "lab"},
                       version=3, status="active", text_sha256=hashlib.sha256(text.encode()).hexdigest())
            lines.extend(["<!-- " + json.dumps(row) + " -->", "", "> " + text, ""])
        lines.extend(['- ["T","C",["1.1"]]',''])
        raw = "\n".join([*lines, memory_migration._footer(lines), ""])
        legacy.touch(mode=0o600)
        legacy.write_text(raw)

        replace = os.replace
        calls = []
        def interrupt(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise OSError
            return replace(*args, **kwargs)

        with patch("src.memory_markdown.os.replace", side_effect=interrupt), self.assertRaises(OSError):
            Store(self.path)
        self.assertEqual(legacy.read_text(), raw)
        self.assertFalse(backup.exists())
        store = Store(self.path)
        self.assertEqual(backup.read_text(), raw)
        self.assertFalse(legacy.exists())
        item, = store.personal("T", "U1")
        self.assertEqual((item["text"], item["kind"], item["section"], item["targets"], item["version"]),
                         ("青", "personal", "呼び名", {"C": "lab"}, 3))
        self.assertEqual(store.shared("T", "C", "lab")[0]["text"], "ゼミは月曜")
        self.assertEqual(store.excluded("T", "C"), {"1.1"})
        self.assertIn("短く", (self.path / "T/users/U2/MEMORY.md").read_text())
        self.assertNotIn("短く", self.file.read_text())
        self.assertEqual(Store(self.path).personal("T", "U1"), [item])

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
            store.delete("T", "U1", shared=True, **revision(active))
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

    def test_nightly_history_undo_and_forget_are_scoped_to_the_same_research_and_owner(self):
        store = self.store
        scope = ("T", "U1", "C", "青葉")
        shared = self.path / "T/workspace/MEMORY.md"

        def ref():
            item, = store.shared("T", "C", "青葉")
            return [item["id"], item["version"]]

        first = store.nightly(*scope, "add", None, "ゼミは月曜", reason="全員に連絡済み", at=101)
        self.assertEqual(set(first), {"id"})
        self.assertEqual(store.shared_review_count("T", {"C": "青葉"}, 101, 102), 1)
        self.assertEqual(store.shared_review_count("T", {"C": "別"}, 101, 102), 0)
        self.assertEqual(store.shared_review_count("T", {"C": "青葉"}, 100, 101), 0)
        self.assertIn("（未評価）", shared.read_text())
        self.assertFalse(store.pending("T"))
        self.assertFalse(store.shared("T", "D", "青葉"))
        self.assertFalse(store.shared("T", "C", "別"))
        for wrong in (("T", "U2", "C", "青葉"), ("T", "U1", "D", "青葉"),
                      ("T", "U1", "C", "別"), ("T2", "U1", "C", "青葉")):
            self.assertFalse(store.nightly_history(*wrong))
            with self.assertRaises(ValueError):
                store.undo_nightly(*wrong, first)
            with self.assertRaises(ValueError):
                store.nightly(*wrong, "edit", ref(), "ゼミは火曜")

        old = ref()
        change = store.nightly(*scope, "edit", old, "ゼミは水曜", at=102)
        store = Store(self.path)
        self.assertNotIn("ゼミは月曜", shared.read_text())
        entry, edit = store.nightly_history(*scope)
        self.assertEqual((entry["at"], entry["reason"]), (101, "全員に連絡済み"))
        self.assertEqual((edit["before"], edit["text"]), ("ゼミは月曜", "ゼミは水曜"))
        with self.assertRaises(ValueError):
            store.undo_nightly(*scope, first)
        store.undo_nightly(*scope, change)
        self.assertTrue(store.nightly_history(*scope)[1]["undone"])
        self.assertNotIn("ゼミは水曜", str(store.nightly_history(*scope)))
        self.assertEqual(store.shared_review_count("T", {"C": "青葉"}, 101, 103), 1)
        self.assertIn("ゼミは月曜", shared.read_text())
        with self.assertRaises(ValueError):
            store.nightly(*scope, "delete", old, "")
        remove = store.nightly(*scope, "delete", ref(), "")
        self.assertFalse(store.shared("T", "C", "青葉"))
        store.undo_nightly(*scope, remove)
        with self.assertRaises(ValueError):
            store.undo_nightly(*scope, remove)
        key, version = ref()
        store.delete("T", "U1", key, version, shared=True)
        self.assertFalse(store.nightly_history(*scope))
        addition = store.nightly(*scope, "add", None, "別の予定", reason="別の予定が必要")
        store.undo_nightly(*scope, addition)
        self.assertFalse(store.shared("T", "C", "青葉"))
        self.assertNotIn("別の予定", str(store.nightly_history(*scope)))

    def test_nightly_edits_can_be_undone_in_order_without_reviving_old_references(self):
        store = self.store
        scope = ("T", "U1", "C", "青葉")

        def ref():
            item, = store.shared("T", "C", "青葉")
            return [item["id"], item["version"]]

        add = store.nightly(*scope, "add", None, "月曜")
        initial = ref()
        edit = store.nightly(*scope, "edit", initial, "水曜")
        remove = store.nightly(*scope, "delete", ref(), "")
        store.undo_nightly(*scope, remove)
        store.undo_nightly(*scope, edit)
        with self.assertRaises(ValueError):
            store.nightly(*scope, "edit", initial, "金曜")
        Store(self.path).undo_nightly(*scope, add)
        self.assertFalse(store.shared("T", "C", "青葉"))

    def test_nightly_updates_cannot_replace_approved_pending_or_human_changes(self):
        store = self.store
        scope = ("T", "U1", "C", "青葉")
        shared = self.path / "T/workspace/MEMORY.md"
        saved = store.nightly(*scope, "add", None, "提出日は月曜")
        item, = store.shared("T", "C", "青葉")
        pending = store.save("T", "U1", "shared", "提出日は火曜", targets=item["targets"],
                             source=item["source"], **revision(item))
        with self.assertRaises(ValueError):
            store.undo_nightly(*scope, saved)
        with self.assertRaises(ValueError):
            store.nightly(*scope, "add", None, "提出日は火曜")
        active = store.decide("T", "U2", **revision(pending), approve=True)
        self.assertNotIn("nightly", active)
        with self.assertRaises(ValueError):
            store.nightly(*scope, "edit", [active["id"], active["version"]], "提出日は水曜")
        entry = store.nightly(*scope, "add", None, "連絡は事前")
        shared.write_text(shared.read_text().replace("連絡は事前", "連絡は前日"))
        with self.assertRaises(ValueError):
            store.undo_nightly(*scope, entry)
        self.assertEqual(store.shared("T", "C", "青葉"), [active])
        correction, = store.pending("T")
        self.assertNotIn("nightly", correction)
        self.assertEqual(correction["text"], "連絡は前日")

    def test_only_personal_and_shared_records_are_supported(self):
        with self.assertRaises(ValueError):
            self.store.save("T", "U1", "note", "個人メモ")
