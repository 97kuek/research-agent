"""Slack や実環境の研究フォルダを使わずに登録と再招待を確かめる。"""

import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

with (patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      patch("dotenv.load_dotenv"), patch("dotenv.dotenv_values", return_value={})):
    from src import config, registry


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
        self.assertEqual(set(files), {"AGENTS.md", "CLAUDE.md", "RESEARCH.md", "EXPERIMENTS.md"})
        self.assertNotIn(name, str(files))
        self.assertEqual(files["CLAUDE.md"].strip(), "@AGENTS.md")
        self.assertIn("方針", files["RESEARCH.md"])
        self.assertIn("EXPERIMENTS.sqlite3", files["EXPERIMENTS.md"])
        self.assertIn("実験ノート", files["EXPERIMENTS.md"])
        self.assertIn("C1", json.loads(self.state.read_text()))
        (path / "RESEARCH.md").write_text("合意した方針")
        self.assertEqual(registry.create("C1", "新しい名前"), path)
        self.assertEqual((path / "RESEARCH.md").read_text(), "合意した方針")
        self.assertEqual(registry.lookup("C1"), path)
        self.assertFalse((self.root / "新しい名前").exists())

    def test_invalid_names_and_ids_never_create_a_folder(self):
        for name in ("", ".", "..", "a/../b", "/tmp/escape", "a/b", "a\\b", ".git", "x\n", "a\0b", "x" * 81, None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                registry.create("C1", name)
        with self.assertRaises(ValueError):
            registry.create("", "研究")
        self.assertFalse(self.root.exists())
        self.assertFalse(self.state.exists())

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

    def test_interrupted_registration_never_adopts_leftover_files(self):
        first = registry.create("C1", "first")
        with patch.object(registry.state_file, "write", side_effect=OSError), self.assertRaises(ValueError):
            registry.create("C2", "second")
        self.assertEqual(registry.lookup("C1"), first)
        self.assertIsNone(registry.lookup("C2"))
        with self.assertRaises(ValueError):
            registry.create("C2", "second")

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

    def test_changed_root_and_links_in_the_path_block_existing_records(self):
        registry.create("G1", "lab")
        with patch.object(config, "RESEARCH_ROOT", self.home / "other"), self.assertRaises(ValueError):
            registry.lookup("G1")
        moved = self.root.rename(self.home / "moved")
        self.root.symlink_to(moved)
        with self.assertRaises(ValueError):
            registry.lookup("G1")
        with self.assertRaises(ValueError):
            registry.create("C2", "second")
        self.assertFalse((moved / "second").exists())

    def test_concurrent_retries_and_other_invites_preserve_every_mapping(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            paths = list(pool.map(lambda i: registry.create(f"C{i}", f"lab-{i}"), list(range(5)) * 4))
        self.assertEqual(paths, [self.root / f"lab-{i}" for i in range(5)] * 4)
        for i in range(5):
            self.assertEqual(registry.lookup(f"C{i}"), paths[i])
        with self.assertRaises(ValueError):
            registry.create("C5", "lab-0")
        self.assertIsNone(registry.lookup("C5"))
