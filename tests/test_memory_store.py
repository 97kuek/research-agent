"""同じスレッドを使う架空の二人で、メモの保存と共有の境界を確かめる。"""

import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.memory_store import Store


def revision(item):
    return {"id": item["id"], "version": item["version"]}


class MemoryStoreTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "memory"
        self.key = secrets.token_bytes(32)
        self.store = Store(self.path, self.key)

    def test_private_across_restart_workspace_and_admin(self):
        item = self.store.save("T", "U1", "note", "佐藤さんは私の先輩")
        self.store.exclude("T", "C1", "123.45")
        store = Store(self.path, self.key)
        self.assertEqual(store.own("T", "U1"), [item])
        for team, user in (("T", "U2"), ("T2", "U1")):
            self.assertIsNone(store.get(team, user, item["id"], admin=True))
            with self.assertRaises(ValueError):
                store.delete(team, user, **revision(item), admin=True)
        for path in self.path.iterdir():
            self.assertNotIn(item["text"].encode(), path.read_bytes())
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        with self.assertRaises(ValueError):
            Store(self.path, secrets.token_bytes(32))
        store.delete("T", "U1", **revision(item))
        self.assertFalse(store.own("T", "U1"))
        self.assertEqual(store.excluded("T", "C1"), {"123.45"})
        self.assertFalse(store.excluded("T2", "C1"))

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
            for admin in (True, False):
                item = self.store.save("T", "U1", "shared", f"確認 {admin}", targets={"C": "青葉"},
                                       expires=11, admin=admin)
        with self.assertRaises(ValueError):
            self.store.decide("T", "U2", **revision(item), approve=True)
        self.assertFalse(self.store.pending("T"))
        self.assertFalse(self.store.shared("T", "C", "青葉"))

    def test_suggestion_has_no_effect_until_chosen(self):
        def suggest(person):
            return self.store.save("T", person, "preference", "比較は表で", suggested=True)

        item = suggest("U1")
        self.store.mark_seen("T", "U1", **revision(item))
        self.assertEqual(Store(self.path, self.key).own("T", "U1"), [item | {"seen": 1}])
        self.assertIsNone(suggest("U1"))
        self.store.delete("T", "U1", **revision(item))
        self.assertIsNone(suggest("U1"))
        accepted = self.store.save("T", "U2", "preference", item["text"], **revision(suggest("U2")))
        self.assertEqual(accepted["status"], "active")
