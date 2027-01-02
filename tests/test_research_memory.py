"""研究者の記録と実験結果を保ったまま、夜間の教訓だけを変更する。"""

import tempfile
import unittest
from pathlib import Path

import bot_case  # テスト用の設定を先に読み込む。
from src import research_memory as memory


class AutoLessonsTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.work / memory.FILE

    def apply(self, action, before, after):
        digest = memory.fingerprint(memory.documents(self.work))
        return memory.apply_auto_lesson(self.work, digest, action, before, after)

    def test_only_automatic_lessons_can_change_and_be_reverted(self):
        agreed = "## 合意した教訓\r\n\r\n- 本人が決めた基準\r\n\r\n"
        original = agreed + "## 夜間の棚卸し\r\n"
        self.file.write_bytes(original.encode())
        self.apply("add", "", "比較相手を明記")
        docs = self.apply("add", "", "標本数も表示")
        self.assertTrue(docs[memory.FILE].startswith(agreed))
        self.assertEqual(set(memory.auto_lessons(docs).values()), {"比較相手を明記", "標本数も表示"})
        self.assertIn("未評価", docs[memory.FILE])
        self.assertNotIn("\n", docs[memory.FILE].replace("\r\n", ""))
        for change in (("edit", "本人が決めた基準", "別の基準"), ("delete", "本人が決めた基準", ""),
                       ("add", "", "比較相手を明記"), ("add", "", "本人が決めた基準"), ("add", "", "行\n- 追加")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.apply(*change)
        self.apply("edit", "標本数も表示", "標本数と単位を表示")
        self.apply("delete", "比較相手を明記", "")
        self.apply("add", "", "比較相手を明記")
        self.assertEqual(self.apply("edit", "標本数と単位を表示", "標本数も表示"), docs)
        self.apply("delete", "標本数も表示", "")
        self.apply("delete", "比較相手を明記", "")
        self.assertEqual(self.file.read_bytes(), original.encode())
        for i in range(4):
            saved = self.apply("add", "", str(i) + "あ" * 239)
        with self.assertRaises(ValueError):
            self.apply("add", "", "あ" * 240)
        self.assertEqual(memory.documents(self.work), saved)

    def test_measurements_and_lessons_update_independently_and_respect_hand_edits(self):
        self.file.write_text("現在の問い")
        docs = self.apply("add", "", "以前の条件を確認")
        _, digest = memory.update_progress(self.work, memory.fingerprint(docs), "前回の結果", None)
        with self.assertRaises(ValueError):
            memory.apply_auto_lesson(self.work, memory.fingerprint(docs), "delete", "以前の条件を確認", "")
        docs = self.apply("edit", "以前の条件を確認", "前回の条件を明記")
        docs, _ = memory.update_progress(self.work, memory.fingerprint(docs), "今回の結果", digest)
        self.assertEqual(memory.auto_lessons(docs), {"L1": "前回の条件を明記"})
        self.assertIn("今回の結果", docs[memory.FILE])
        self.assertNotIn("前回の結果", docs[memory.FILE])
        for edited in (docs[memory.FILE].replace("前回の条件を明記", "本人が編集"),
                       docs[memory.FILE].replace("未評価", "確認済み", 1)):
            self.file.write_text(edited)
            self.assertEqual(memory.auto_lessons(memory.documents(self.work)), {})
            with self.assertRaises(ValueError):
                self.apply("add", "", "新しい教訓")
            self.assertEqual(self.file.read_text(), edited)
