"""毎晩の研究の棚卸しに、別々の利用者のメモが混ざらないことを確かめる。"""

import json
import time
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError

from bot_case import BotTestCase, config
from src import controls, memory, memory_review, profiles, scheduler
from src.memory_store import Store


class MemoryReviewTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.notes = Store(self.folder / "memory")
        self.enterContext(patch.multiple(memory, _store=self.notes, _team="T1"))
        self.enterContext(patch.multiple(config, ALLOWED_USER_IDS={"U1", "U2"}, ADMIN_USER_IDS={"U2"},
                                         ADMIN_CHANNEL_ID="C9"))
        admin = profiles.load("default", {"work_dir": str(self.folder), "model": "Opus"})
        self.enterContext(patch.object(profiles, "current", return_value=admin))
        self.client = Mock()
        self.turn = self.enterContext(patch("src.isolated.run_once", autospec=True))
        self.turn.return_value = ("[]", None, False)
        self.jobs = controls.store()
        self.jobs.sync_review(owner="U2", channel="C9", timezone="Asia/Tokyo", now=time.time())

    def night(self):
        due = self.jobs.list("U2", "C9", "rating-review")[0]["next_at"]
        run = self.jobs.claim(due)
        with patch.object(self.jobs, "finish", wraps=self.jobs.finish) as finish:
            scheduler.execute(self.client, self.jobs, run)
            return finish.call_args.args[1]

    def pair(self, user, note, team="T1", **options):
        self.notes.save(team, user, "personal", note + "かもしれない", basis="inferred", **options)
        return self.notes.save(team, user, "personal", note, source="C1:123.45", **options)

    def test_isolated_once_per_changed_person_and_scope(self):
        keep = self.pair("U1", "本文より図を先に読む")
        self.pair("U2", "休日は返信を控える")
        self.pair("U1", "研究室限定", targets={"C1": "lab"})
        self.pair("U3", "許可外")
        self.pair("U1", "別ワークスペース", team="T2")
        self.notes.save("T1", "U1", "shared", "承認待ち", targets={"C1": "lab"})
        self.turn.return_value = ("[[1, 2]]", None, False)
        with patch.object(memory, "access", return_value=(self.notes, "T1", "lab")):
            self.assertEqual(self.night(), "reviewed")
            self.assertEqual(self.night(), "skipped")
        self.assertEqual(self.turn.call_count, 3)
        self.assertEqual(self.notes.get("T1", "U1", keep["id"]), keep)
        self.assertEqual(len(self.notes.personal("T1", "U2")), 1)
        for call in self.turn.call_args_list:
            payload, isolated, usage, env = call.args
            self.assertEqual((usage.model, isolated.name), ("opus", "nightly-review"))
            self.assertEqual(env["AGENT_THREAD"], usage.key)
            self.assertIsNone(isolated.request_dir)
            self.assertTrue(isolated.transient)
            self.assertFalse(isolated.work_dir.exists())
            self.assertEqual(len(json.loads(payload)), 2)
            self.assertEqual(sum(s in payload for s in ("研究室限定", "本文より図を先に読む", "休日は返信を控える")), 1)
            for hidden in ("U1", "C1:123.45", "承認待ち", "許可外", "別ワークスペース"):
                self.assertNotIn(hidden, payload)
        self.assertFalse(self.client.mock_calls)
        for path in self.folder.glob("*"):
            if path.is_file():
                self.assertNotIn(keep["text"].encode(), path.read_bytes())
        self.notes.save("T1", "U1", "personal", "図を好みそう", basis="inferred")
        self.turn.return_value = ("[]", None, False)
        self.assertEqual(self.night(), "reviewed")
        self.assertEqual(self.night(), "skipped")
        self.assertEqual(self.turn.call_count, 4)

    def test_inaccessible_research_does_not_block_other_settings(self):
        self.pair("U1", "共通の好み")
        self.pair("U1", "以前の研究", targets={"C1": "old"})
        self.pair("U1", "退出した研究", targets={"C2": "left"})
        self.pair("U1", "削除された研究", targets={"C3": "deleted"})
        self.turn.return_value = ("[[1, 2]]", None, False)

        def access(client, owner, channel):
            if channel == "C2":
                raise ValueError
            if channel == "C3":
                raise SlackApiError("deleted", {"error": "channel_not_found"})
            return self.notes, "T1", "new"

        with patch.object(memory, "access", access):
            self.assertEqual(self.night(), "reviewed")
            self.assertEqual(self.night(), "skipped")
        self.turn.assert_called_once()
        self.assertIn("共通の好み", self.turn.call_args.args[0])
        self.assertNotIn("研究", self.turn.call_args.args[0])
        self.assertEqual(len(self.notes.personal("T1", "U1")), 7)

    def test_owner_can_restore_one_scope_once_without_publishing_or_repeating_the_cleanup(self):
        self.pair("U1", "全体で表を使う")
        self.pair("U1", "この研究で図を使う", targets={"C1": "lab"})
        self.turn.return_value = ("[[1, 2]]", None, False)
        self.enterContext(patch.object(memory, "access", return_value=(self.notes, "T1", "lab")))
        self.assertEqual(self.night(), "reviewed")
        listing = memory_review.history(self.client, "U1", "C1", "lab")
        self.assertEqual(len(listing), 2)
        self.assertEqual(memory_review.history(self.client, "U2", "C1", "lab"), [])
        common, = memory_review.history(self.client, "U1", "C2", "lab")
        local, = [r for r in listing if r != common]
        self.assertEqual(set(local), {"id", "at", "kind", "count", "undone"})
        self.assertEqual((local["kind"], local["count"], local["undone"]), ("personal", 1, False))
        for user, channel, scope in (("U2", "C1", "lab"), ("U1", "C2", "lab"), ("U1", "C1", "old")):
            with self.assertRaises(ValueError):
                memory_review.undo(self.client, user, channel, scope, local["id"])
        memory_review.undo(self.client, "U1", "C1", "lab", local["id"])
        rows = self.notes.personal("T1", "U1")
        self.assertEqual(len(rows), 3)
        restored, = [r for r in rows if r["basis"] == "inferred"]
        self.assertEqual((restored["targets"], restored["version"]), ({"C1": "lab"}, 2))
        with self.assertRaises(ValueError):
            memory_review.undo(self.client, "U1", "C1", "lab", local["id"])
        memory_review.undo(self.client, "U1", "C2", "lab", common["id"])
        self.assertTrue(all(r["undone"] for r in memory_review.history(self.client, "U1", "C1", "lab")))
        self.assertEqual(len(self.notes.personal("T1", "U1")), 4)
        self.assertEqual(self.night(), "skipped")
        self.assertEqual(self.turn.call_count, 2)
        for path in self.folder.glob("*"):
            if path.is_file():
                self.assertNotIn(restored["text"].encode(), path.read_bytes())

    def test_correction_expiry_and_forgetting_each_prevent_restore(self):
        until = int(time.time()) + 3600
        self.pair("U1", "図が好き", expires=until)
        self.pair("U1", "研究室の好み", targets={"C1": "lab"})
        keep = self.pair("U2", "忘れてほしい設定")
        self.enterContext(patch.object(memory, "access", return_value=(self.notes, "T1", "lab")))
        self.turn.return_value = ("[[1, 2]]", None, False)
        self.assertEqual(self.night(), "reviewed")
        common, = memory_review.history(self.client, "U1", "C2", "lab")
        local, = [r for r in memory_review.history(self.client, "U1", "C1", "lab") if r != common]
        forget, = memory_review.history(self.client, "U2", "C1", "lab")
        with patch("time.time", return_value=until + 1), self.assertRaises(ValueError):
            memory_review.undo(self.client, "U1", "C1", "lab", common["id"])
        path = self.folder / "memory/T1/users/U1/MEMORY.md"
        path.write_text(path.read_text().replace("研究室の好み", "本人が編集した内容"))
        with self.assertRaises(ValueError):
            memory_review.undo(self.client, "U1", "C1", "lab", local["id"])
        self.assertIn("本人が編集した内容", path.read_text())
        self.notes.delete("T1", "U2", keep["id"], keep["version"])
        with self.assertRaises(ValueError):
            memory_review.undo(self.client, "U2", "C1", "lab", forget["id"])
        self.assertEqual(self.notes.personal("T1", "U2"), [])

    def test_rechecks_membership_and_versions_and_retries_without_private_logs(self):
        keep = self.pair("U1", "計測は夜", targets={"C1": "lab"})
        access = self.enterContext(patch.object(memory, "access", return_value=(self.notes, "T1", "lab")))
        self.turn.return_value = ("[[1, 2]]", None, False)
        access.side_effect = [(self.notes, "T1", "lab"), (self.notes, "T1", "changed")]
        self.assertEqual(self.night(), "access_changed")
        access.side_effect = None
        self.turn.side_effect = ValueError(keep["text"])
        with patch.object(memory_review.log, "warning") as logs:
            self.assertEqual(self.night(), "failed")
        self.assertNotIn(keep["text"], str(logs.call_args))

        def correction(*args):
            self.notes.save("T1", "U1", "personal", "計測は朝", id=keep["id"], version=1, targets=keep["targets"])
            return "[[1, 2]]", None, False

        self.turn.side_effect = correction
        self.assertEqual(self.night(), "access_changed")
        self.assertEqual(len(self.notes.personal("T1", "U1")), 2)
        self.turn.side_effect = None
        self.assertEqual(self.night(), "reviewed")
        self.assertEqual([item["text"] for item in self.notes.personal("T1", "U1")], ["計測は朝"])

    def test_no_delete_without_retained_evidence(self):
        self.pair("U1", "学部３年")
        rows = self.notes.personal("T1", "U1")
        for text in ("[[1, 1]]", "[[2, 1]]", "[[1, 2], [2, 1]]", "[[1, 3]]", "[[true, 2]]", "{}"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                memory_review._drops(text, rows)
        for mismatch in ({"expires": 1}, {"use": "style"}, {"basis": "inferred", "updated": 0}):
            with self.subTest(mismatch=mismatch), self.assertRaises(ValueError):
                memory_review._drops("[[1, 2]]", [rows[0], rows[1] | mismatch])
        duplicate = rows[1] | {"id": "another"}
        self.assertEqual(memory_review._drops("[[1, 2]]", [duplicate, rows[1]]), {"another"})
        with self.assertRaises(ValueError):
            memory_review._drops("[[1, 2]]", [duplicate | {"section": "昨年度"}, rows[1]])
        self.notes.delete("T1", "U1", rows[0]["id"], 1)
        self.notes.save("T1", "U1", "personal", "今は学部４年")
        self.assertEqual(self.night(), "skipped")
        self.turn.assert_not_called()
