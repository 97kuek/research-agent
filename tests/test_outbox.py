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
    def test_only_confirmed_uploads_are_sent_and_held_files_are_not_retried(self):
        cases = (
            ("容量", 4, [{"ok": True}, {"ok": False}, TimeoutError()], [0]),
            ("添付上限", 12, [TimeoutError(), *[{"ok": True}] * 9], range(1, 10)),
        )
        for limit, count, responses, confirmed in cases:
            with self.subTest(limit=limit), mock.patch.object(self.bot.config, "MAX_ATTACHMENT_BYTES", 1):
                outbox = workspace.outbox_dir(self.folder, limit)
                outbox.mkdir(parents=True)
                names = [f"{i:02}.csv" for i in range(count)]
                for name in names:
                    (outbox / name).write_text("x")
                client = mock.Mock()
                client.files_upload_v2.side_effect = responses
                if limit == "容量":
                    (outbox / names[-1]).write_text("xx")
                    client.chat_postMessage.return_value = {"ts": "200.1"}
                else:
                    client.chat_postMessage.side_effect = TimeoutError()

                self.bot.slack_delivery.upload_outbox(client, "C1", "100.1", outbox, can_share=lambda: True)
                self.bot.slack_delivery.upload_outbox(client, "C1", "100.1", outbox, can_share=lambda: True)
                attempted = [call.kwargs["filename"] for call in client.files_upload_v2.call_args_list]
                self.assertEqual(attempted, names[:len(responses)])
                sent = [names[i] for i in confirmed]
                held = [name for name in names if name not in sent]
                self.assertEqual(workspace.unsent(outbox), [])
                self.assertEqual(sorted(p.name for p in (outbox / "sent").iterdir()), sent)
                self.assertEqual(sorted(p.name for p in (outbox / "held").iterdir()), held)
                client.chat_postMessage.assert_called_once()
                text = client.chat_postMessage.call_args.kwargs["text"]
                self.assertIn(f"{names[-1]} は容量" if limit == "容量" else limit, text)
                self.assertNotIn("次の返信", text)
                for name in held:
                    self.assertIn(name, text)
                for name in sent:
                    self.assertNotIn(name, text)

    def test_access_lost_during_upload_holds_remaining_files_without_disclosing_names(self):
        outbox = workspace.outbox_dir(self.folder, "job-1")
        outbox.mkdir(parents=True)
        for name in ("01.csv", "02.csv", "03.csv"):
            (outbox / name).write_text("result")
        client = mock.Mock()
        client.files_upload_v2.return_value = {"ok": False}
        with mock.patch.object(self.bot.slack_delivery, "post_reply") as post:
            self.bot.slack_delivery.upload_outbox(client, "C1", "100.1", outbox, can_share=mock.Mock(side_effect=[True, False]))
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

    def test_links_cannot_redirect_upload_or_archive(self):
        sent = self.outbox / "sent"
        sent.mkdir()
        cases = (
            (self.outbox.parent, None), (self.outbox, None),
            (sent, self.outside.parent), (sent / self.report.name, self.outside),
        )
        for link, target in cases:
            with self.subTest(link=link):
                # 上位フォルダは元の実体を指し、送信済みの保存先は外部を指す。
                original = link.with_name("original")
                if link.exists():
                    link.rename(original)
                link.symlink_to(target or original)
                try:
                    self.assertEqual(workspace.unsent(self.outbox), [])
                    with self.assertRaises(ValueError):
                        workspace.archive(self.report, sent=True)
                finally:
                    link.unlink()
                    if original.exists():
                        original.rename(link)
                self.assertEqual(self.outside.read_text(), "outside")
                self.assertTrue(self.report.exists())


if __name__ == "__main__":
    unittest.main()
