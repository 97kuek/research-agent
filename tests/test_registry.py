"""Slack や実環境の研究フォルダを使わずに登録と再招待を確かめる。"""

import json
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from bot_case import config
from src import profiles, registry


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / "research"
        self.bot = self.home / "bot"
        self.enterContext(patch.multiple(config, ROOT_DIR=self.bot, RUNTIME_DIR=self.bot / "runtime",
                                         RESEARCH_ROOT=self.root))
        self.state = config.RUNTIME_DIR / "research-folders.json"

    def test_private_folder_and_fixed_templates_are_persisted_by_channel_id(self):
        self.assertIsNone(registry.lookup("C1"))
        self.assertFalse(self.root.exists())
        name = "1-言語処理_比較"
        path = registry.create("C1", name)
        self.assertEqual(path, self.root / name)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        files = {p.name: p.read_text() for p in path.iterdir()}
        self.assertEqual(set(files), {"AGENTS.md", "CLAUDE.md"})
        self.assertNotIn(name, str(files))
        self.assertEqual(files["CLAUDE.md"].strip(), "@AGENTS.md")
        for part in ("問い", "方針", "## 合意した教訓"):
            self.assertIn(part, files["AGENTS.md"])
        self.assertIn("C1", json.loads(self.state.read_text()))
        (path / "AGENTS.md").write_text("合意した方針")
        self.assertEqual(registry.create("C1", "新しい名前"), path)
        self.assertEqual((path / "AGENTS.md").read_text(), "合意した方針")
        self.assertEqual(registry.lookup("C1"), path)
        self.assertFalse((self.root / "新しい名前").exists())

    def test_existing_directories_files_and_links_are_not_adopted(self):
        self.root.mkdir()
        existing = self.root / "existing"
        existing.mkdir()
        (existing / "AGENTS.md").write_text("手動設定")
        (self.root / "file").touch()
        (self.root / "link").symlink_to(existing)
        (self.root / "missing").symlink_to(self.home / "missing")
        for name in ("existing", "file", "link", "missing"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                registry.create("C1", name)
        self.assertEqual([p.name for p in existing.iterdir()], ["AGENTS.md"])
        self.assertEqual((existing / "AGENTS.md").read_text(), "手動設定")
        self.assertIsNone(registry.lookup("C1"))

    def test_rejects_aliases_nested_workspaces_and_bot_checkout(self):
        path = self.root / "job"
        alias = self.home / "alias"
        alias.symlink_to(path)
        for reserved in (path, alias, self.root, path / "nested"):
            with self.subTest(reserved=reserved), self.assertRaises(ValueError):
                registry.create("C1", "job", reserved=[reserved])
        loop = self.home / "loop"
        loop.symlink_to(loop)
        for root in (self.bot / "research", alias / "inside", loop):
            with patch.object(config, "RESEARCH_ROOT", root), self.assertRaises(ValueError):
                registry.create("C1", "job")
        self.assertFalse(path.exists())
        self.assertFalse((self.bot / "research").exists())

    def test_invalid_or_redirected_registry_cannot_be_overwritten(self):
        config.RUNTIME_DIR.mkdir(parents=True)
        self.state.write_text('{"C1": null}')
        with self.assertRaises(ValueError):
            registry.create("C2", "second")
        self.state.unlink()
        self.state.symlink_to(self.home / "elsewhere")
        with self.assertRaises(ValueError):
            registry.lookup("C1")
        with self.assertRaises(ValueError):
            registry.create("C2", "second")
        self.assertFalse(self.root.exists())

    def test_missing_or_replaced_folder_blocks_lookup_and_recreation(self):
        original = registry.create("C1", "study")
        moved = original.rename(self.home / "moved")
        for kind in ("deleted", "link", "replacement"):
            if kind == "link":
                original.symlink_to(moved)
            if kind == "replacement":
                original.unlink()
                original.mkdir()
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError):
                    registry.lookup("C1")
                with self.assertRaises(ValueError):
                    registry.create("C1", "renamed")
                with self.assertRaises(ValueError):
                    registry.create("C2", "study")
        self.assertFalse((self.root / "renamed").exists())
        self.assertFalse(list(original.iterdir()))

    def test_concurrent_retries_and_other_invites_preserve_every_mapping(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            paths = list(pool.map(lambda i: registry.create(f"C{i}", f"lab-{i}"), list(range(5)) * 4))
        self.assertEqual(paths, [self.root / f"lab-{i}" for i in range(5)] * 4)
        for i in range(5):
            self.assertEqual(registry.lookup(f"C{i}"), paths[i])
        with self.assertRaises(ValueError):
            registry.create("C5", "lab-0")
        self.assertIsNone(registry.lookup("C5"))


class ChannelMappingTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shared = root / "channels.toml"
        shared.write_text('example = "research"')
        self.enterContext(patch.object(profiles, "CHANNELS_FILE", shared))
        self.local = root / "channels.local.toml"

    def test_private_mapping_replaces_examples_for_mentions_and_jobs(self):
        self.assertEqual(profiles.from_info({"name": "example", "is_ext_shared": False}).name, "research")
        self.local.write_text(
            'one = { profile = "research", work_dir = "/work/one" }\n'
            'two = { profile = "research", work_dir = "/work/two" }\n'
        )
        self.assertEqual(profiles.from_info({"name": "example", "is_ext_shared": False}).name, profiles.DEFAULT_PROFILE)
        client = Mock()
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
        client = Mock()
        client.conversations_info.return_value = {"channel": {"id": "C1", "is_member": True, "name_normalized": "example", "is_ext_shared": False}}
        self.assertTrue(profiles.for_channel(client, "C1").guard)
        client.conversations_info.side_effect = TimeoutError("private")
        with self.assertLogs(profiles.log) as logs:
            self.assertIsNone(profiles.for_channel(client, "C1"))
        self.assertNotIn("private", str(logs.output))
        with self.assertRaises(TimeoutError):
            profiles.current(client, "C1")
