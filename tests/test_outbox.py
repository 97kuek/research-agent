"""プロファイルの Edit の許可（スレッドの outbox、ガードのあるプロファイルの bot のリポジトリ）を確かめる。

実行: uv run python -m unittest discover -s tests
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# config.py は Slack のトークンを環境変数から読むので、試すときは仮の値を入れておく
for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from src import profiles, workspace  # noqa: E402
from src.config import ROOT_DIR  # noqa: E402
from test_turns import BotTestCase  # noqa: E402


class OutboxTest(unittest.TestCase):
    def test_every_channel_can_write_its_outbox(self):
        # Write を許していないプロファイルでも、スレッドの outbox にだけは書ける
        entries = [*profiles.entries(), ("対応づけのないチャンネル", {"profile": profiles.DEFAULT_PROFILE})]
        for channel, entry in entries:
            with self.subTest(channel=channel):
                profile = profiles.load(entry["profile"], entry)
                outbox = workspace.outbox_dir(profile.work_dir, "100.1")
                # 規則の // は絶対パスの印なので、outbox も絶対パスでないといけない
                self.assertTrue(outbox.is_absolute())
                rule = f"Edit(/{outbox}/**)"
                self.assertIn(rule, json.loads(profiles.allow_edit(profile, outbox).settings)["permissions"]["allow"])
                self.assertNotIn(rule, json.loads(profile.settings)["permissions"]["allow"])


class OwnRepositoryTest(unittest.TestCase):
    RULE = f"Edit(/{ROOT_DIR}/**)"

    def test_a_guarded_profile_cannot_edit_the_bot(self):
        # ガードの規則や承認の状態を、Claude に書き換えさせない
        profile = profiles.load("research", {"work_dir": "~/research-workspace"})
        self.assertTrue(profile.guard)
        self.assertIn(self.RULE, json.loads(profile.settings)["permissions"]["deny"])

    def test_the_default_profile_can_write_in_its_workspace(self):
        # 既定の作業場（runtime/workspace）はリポジトリの中にあり、ガードもない
        profile = profiles.load(profiles.DEFAULT_PROFILE)
        self.assertFalse(profile.guard)
        self.assertNotIn(self.RULE, json.loads(profile.settings)["permissions"]["deny"])


class ScheduledUploadTest(BotTestCase):
    def test_excess_and_uncertain_files_stay_with_their_run(self):
        outbox = workspace.outbox_dir(self.folder, "job-first")
        outbox.mkdir(parents=True)
        for i in range(12):
            (outbox / f"{i:02}.csv").write_text("result")
        client = mock.Mock()
        client.files_upload_v2.side_effect = [TimeoutError(), *[{"ok": True}] * 9]
        with mock.patch.object(self.bot, "post_reply") as post:
            self.bot.upload_outbox(client, "C1", "100.1", outbox, scheduled=True)
            self.bot.upload_outbox(client, "C1", "100.1", workspace.outbox_dir(self.folder, "job-next"), scheduled=True)
        self.assertEqual(client.files_upload_v2.call_count, 10)
        self.assertEqual(workspace.unsent(outbox), [])
        self.assertEqual(sorted(p.name for p in (outbox / "held").iterdir()), ["00.csv", "10.csv", "11.csv"])
        post.assert_called_once()
        text = post.call_args.args[3]
        for name in ("00.csv", "10.csv", "11.csv"):
            self.assertIn(name, text)
        self.assertNotIn("次の返信", text)
        self.assertNotIn("09.csv", text)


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

    def test_thread_id_is_a_single_directory_name(self):
        for value in ("", ".", "..", "../other", "/absolute"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                workspace.outbox_dir(self.work, value)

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

    def test_held_directory_cannot_be_a_link(self):
        (self.outbox / "held").symlink_to(self.outside.parent)
        self.assertEqual(workspace.unsent(self.outbox), [])
        with self.assertRaises(ValueError):
            workspace.archive(self.report, sent=False)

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
