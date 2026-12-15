"""モデル一覧の更新、ファイルでの固定、進行中・復旧中のターンのモデルを確かめる。"""

import json
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from support import KEY, AssistantTestCase, die

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import discovery, runner
from research_agent.infrastructure.settings.models import MODEL_FILE, ModelCatalog
from research_agent.infrastructure.storage import sessions


class CatalogTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "models.toml"
        self.path.write_bytes(MODEL_FILE.read_bytes())
        self.catalog = ModelCatalog(self.path)

    def test_shared_template_and_display_order(self):
        entries = tomllib.loads(self.path.read_text())
        self.assertEqual(list(entries), ["sonnet", "opus", "luna", "terra", "sol", "astra"])
        for spec in entries.values():
            self.assertEqual(list(spec), ["backend", "id", "label"])

    def test_pinning_does_not_change_the_alias(self):
        self.path.write_text(self.path.read_text().replace("[sol]", "[sol]\npinned = true"))
        self.catalog.update_available({"gpt-7-sol": "Sol 7", "gpt-7-astra": "Astra 7"})
        self.assertEqual(self.catalog.current()["sol"].id, "gpt-6.2-sol")
        self.assertEqual(self.catalog.current()["astra"].id, "gpt-7-astra")

    def test_all_configured_families_use_the_highest_visible_numeric_version(self):
        before = self.catalog.current()
        entries = [
            {"slug": f"gpt-{version}-{name}", "visibility": "list"}
            for version in ("6.10", "6.3") for name in ("astra", "luna", "sol", "terra")
        ]
        entries.extend([{"slug": "gpt-7-astra", "visibility": "hide"},
                        {"slug": "gpt-8-astra-preview", "visibility": "list"}])
        self.catalog.update_available(discovery.visible_models(json.dumps({"models": entries}).encode()))
        after = self.catalog.current()
        for name in ("astra", "luna", "sol", "terra"):
            self.assertEqual(after[name].id, f"gpt-6.10-{name}")
        self.assertEqual(before["astra"].id, "gpt-6.2-astra")
        self.assertEqual(after["opus"].id, "opus")

    def test_a_new_family_needs_only_configuration_and_can_be_pinned(self):
        self.path.write_text(self.path.read_text() + '\n[trial]\nbackend="codex"\nid="gpt-7-example"\nlabel="Trial"\nfamily="example"\n')
        self.catalog.update_available({"gpt-7.2-example": "Example 7.2"})
        self.assertEqual(self.catalog.current()["trial"].id, "gpt-7.2-example")
        self.path.write_text(self.path.read_text().replace('family="example"', ''))
        self.assertEqual(self.catalog.current()["trial"].id, "gpt-7-example")

    def test_invalid_update_preserves_the_last_valid_configuration(self):
        active = self.catalog.current()
        self.path.write_text("broken = [")
        with self.assertLogs("research_agent.infrastructure.settings.models", "WARNING"):
            self.assertIs(self.catalog.current(), active)
        with self.assertRaises(ValueError):
            ModelCatalog(self.path).current()

    def test_empty_or_malformed_catalog_does_not_replace_the_previous_result(self):
        self.catalog.update_available({"gpt-7-sol": "Sol 7"})
        with (mock.patch.object(discovery, "catalog", self.catalog),
              mock.patch.object(discovery.subprocess, "run", return_value=mock.Mock(stdout=b'{"models": []}')),
              self.assertRaises(ValueError)):
            discovery.refresh()
        self.assertEqual(self.catalog.current()["sol"].id, "gpt-7-sol")


class TurnModelTest(AssistantTestCase):
    def test_update_during_a_turn_applies_to_the_next_request_and_keeps_the_session(self):
        catalog = ModelCatalog(MODEL_FILE)
        calls = []

        def execute(prompt, session, alias, profile, on_event, env):
            calls.append((session, profile.target.id))
            catalog.update_available({"gpt-6.3-astra": "Astra 6.3"})
            return ModelResult("返答", "same-session")

        with mock.patch.object(self.dispatch, "catalog", catalog), mock.patch.object(runner, "run_codex", execute):
            self.request(model="astra")
            self.request(model="astra", ts="201.1")
        self.assertEqual(calls, [(None, "gpt-6.2-astra"), ("same-session", "gpt-6.3-astra")])

    def test_restart_uses_the_saved_target_after_the_alias_was_updated(self):
        catalog = ModelCatalog(MODEL_FILE)
        with mock.patch.object(self.dispatch, "catalog", catalog), mock.patch.object(runner, "run_codex", side_effect=lambda *args: die()):
            self.killed_in(lambda: self.request(model="astra"))
        catalog.update_available({"gpt-7-astra": "Astra 7"})
        with mock.patch.object(self.dispatch, "catalog", catalog), mock.patch.object(runner, "run_codex", return_value=ModelResult("返答", "session")) as execute:
            self.start_assistant()
        self.assertEqual(execute.call_args.args[3].target.id, "gpt-6.2-astra")
        self.assertEqual(sessions.get(KEY, "astra"), "session")
