"""Slack のチャンネルから研究フォルダを選ぶ。"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bot_case  # noqa: F401  本番設定を読み込む前に仮の設定を使う
from src import profiles


class ChannelMappingTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shared = root / "channels.toml"
        shared.write_text('example = "research"')
        self.enterContext(mock.patch.object(profiles, "CHANNELS_FILE", shared))
        self.local = root / "channels.local.toml"

    def test_private_mapping_replaces_examples_for_mentions_and_jobs(self):
        self.assertEqual(profiles.from_info({"name": "example", "is_ext_shared": False}).name, "research")
        self.local.write_text(
            'one = { profile = "research", work_dir = "/work/one" }\n'
            'two = { profile = "research", work_dir = "/work/two" }\n'
        )
        self.assertEqual(profiles.from_info({"name": "example", "is_ext_shared": False}).name, profiles.DEFAULT_PROFILE)
        client = mock.Mock()
        # チャンネル ID は改名後も同じ。会話と実験が毎回同じ作業場を選ぶ。
        for name in ("one", "two"):
            info = {"id": "C1", "is_member": True, "name": name, "is_ext_shared": False}
            client.conversations_info.return_value = {"channel": info}
            profile = profiles.for_channel(client, "C1")
            self.assertEqual(profile, profiles.current(client, "C1"))
            self.assertTrue(profile.guard)
            self.assertEqual(profile.work_dir, Path("/work") / name)
            info["is_ext_shared"] = True
            self.assertIsNone(profiles.current(client, "C1"))

    def test_lookup_failure_never_falls_back_to_the_cached_or_default_workspace(self):
        client = mock.Mock()
        client.conversations_info.return_value = {"channel": {"id": "C1", "is_member": True, "name_normalized": "example", "is_ext_shared": False}}
        self.assertTrue(profiles.for_channel(client, "C1").guard)
        client.conversations_info.side_effect = TimeoutError("private")
        with self.assertLogs(profiles.log) as logs:
            self.assertIsNone(profiles.for_channel(client, "C1"))
        self.assertNotIn("private", str(logs.output))
        with self.assertRaises(TimeoutError):
            profiles.current(client, "C1")
