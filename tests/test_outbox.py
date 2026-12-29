"""Bot 本体の編集制限と、スレッドごとのファイルの送信範囲を確認する。

実行: uv run python -m unittest discover -s tests
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bot_case import BotTestCase
from src import profiles, workspace
from src.config import ROOT_DIR


class OwnRepositoryTest(unittest.TestCase):
    RULE = f"Edit(/{ROOT_DIR}/**)"

    def test_a_guarded_profile_cannot_edit_the_bot(self):
        # ガードの規則や承認の状態を、Claude に書き換えさせない
        profile = profiles.load("research", {"work_dir": "~/research-workspace"})
        self.assertTrue(profile.guard)
        self.assertIn(self.RULE, json.loads(profile.settings)["permissions"]["deny"])


class DeliveryTest(BotTestCase):
    def test_excess_and_uncertain_files_stay_with_their_run(self):
        outbox = workspace.outbox_dir(self.folder, "100.1")
        outbox.mkdir(parents=True)
        for i in range(12):
            (outbox / f"{i:02}.csv").write_text("result")
        client = mock.Mock()
        client.files_upload_v2.side_effect = [TimeoutError(), *[{"ok": True}] * 9]
        with mock.patch.object(self.bot, "post_reply", side_effect=TimeoutError) as post:
            self.bot.upload_outbox(client, "C1", "100.1", outbox)
            self.bot.upload_outbox(client, "C1", "100.1", outbox)
        self.assertEqual(client.files_upload_v2.call_count, 10)
        self.assertEqual(workspace.unsent(outbox), [])
        self.assertEqual(sorted(p.name for p in (outbox / "held").iterdir()), ["00.csv", "10.csv", "11.csv"])
        post.assert_called_once()
        text = post.call_args.args[3]
        for name in ("00.csv", "10.csv", "11.csv"):
            self.assertIn(name, text)
        self.assertNotIn("次の返信", text)
        self.assertNotIn("09.csv", text)

    def test_access_lost_during_upload_holds_remaining_files_without_disclosing_names(self):
        outbox = workspace.outbox_dir(self.folder, "job-1")
        outbox.mkdir(parents=True)
        for name in ("01.csv", "02.csv", "03.csv"):
            (outbox / name).write_text("result")
        client = mock.Mock()
        client.files_upload_v2.return_value = {"ok": False}
        with mock.patch.object(self.bot, "post_reply") as post:
            self.bot.upload_outbox(client, "C1", "100.1", outbox, can_share=mock.Mock(side_effect=[True, False]))
        client.files_upload_v2.assert_called_once()
        post.assert_not_called()
        self.assertEqual(workspace.unsent(outbox), [])
        self.assertEqual(sorted(p.name for p in (outbox / "held").iterdir()), ["01.csv", "02.csv", "03.csv"])


class UploadTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = root / "work"
        self.outbox = workspace.outbox_dir(self.work, "100.1")
        self.outbox.mkdir(parents=True)
        self.outside = root / "outside"
        self.outside.write_text("outside")
        self.report = self.outbox / "report"
        self.report.write_text("report")

    def test_only_regular_files_are_uploaded_and_archived(self):
        (self.outbox / "link").symlink_to(self.outside)
        self.assertEqual(workspace.unsent(self.outbox), [self.report])
        workspace.archive(self.report, sent=True)
        self.assertEqual(workspace.unsent(self.outbox), [])
        self.assertEqual((self.outbox / "sent/report").read_text(), "report")

    def test_parent_or_thread_directory_cannot_redirect_the_upload(self):
        for folder in (self.outbox.parent, self.outbox):
            with self.subTest(folder=folder):
                original = folder.with_name("original")
                folder.rename(original)
                folder.symlink_to(original)
                self.assertEqual(workspace.unsent(self.outbox), [])
                with self.assertRaises(ValueError):
                    workspace.archive(self.report, sent=True)
                folder.unlink()
                original.rename(folder)

    def test_sent_directory_and_destination_cannot_be_links(self):
        sent = self.outbox / "sent"
        sent.symlink_to(self.outside.parent)
        self.assertEqual(workspace.unsent(self.outbox), [])
        with self.assertRaises(ValueError):
            workspace.archive(self.report, sent=True)
        sent.unlink()
        sent.mkdir()
        (sent / self.report.name).symlink_to(self.outside)
        self.assertEqual(workspace.unsent(self.outbox), [])
        with self.assertRaises(ValueError):
            workspace.archive(self.report, sent=True)
        self.assertEqual(self.outside.read_text(), "outside")
        self.assertTrue(self.report.exists())


if __name__ == "__main__":
    unittest.main()
