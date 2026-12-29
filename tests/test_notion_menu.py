"""架空の Slack と Notion を使い、実際の接続先の記録とツールの権限を照合する。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from dotenv import dotenv_values

with (patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      patch("dotenv.load_dotenv"), patch("dotenv.dotenv_values", return_value={})):
    from src import config, notion


MINUTES = {"id": "11111111-1111-4111-8111-111111111111", "title": "例の議事録"}
PAPERS = {"id": "22222222-2222-4222-8222-222222222222", "title": "例の論文"}
PAGE = "33333333-3333-4333-8333-333333333333"
PARENT = {"id": PAGE, "title": "例の研究メモ"}


class NotionMenuTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tokens = {"U1": "mock-first-secret", "U2": "mock-second-secret"}
        self.enterContext(patch.multiple(config, RUNTIME_DIR=root, NOTION_TOKENS=self.tokens,
                                         ALLOWED_USER_IDS={"U1", "U2", "U3"}))
        self.profile = SimpleNamespace(name="research", guard=True)
        self.enterContext(patch.object(notion.profiles, "from_info", return_value=self.profile))
        self.client = Mock(spec=["conversations_info", "chat_postEphemeral", "chat_postMessage"])
        self.info = {"is_member": True, "is_ext_shared": False}
        self.client.conversations_info.side_effect = lambda channel: {"channel": {"id": channel, **self.info}}
        self.addCleanup(self.client.chat_postMessage.assert_not_called)
        self.connection = self.enterContext(patch.object(notion, "Notion", autospec=True))
        self.api = self.connection.return_value
        self.api.sources.return_value = {"items": [MINUTES], "next_cursor": None, "truncated": False}
        self.api.parents.return_value = {"items": [PARENT], "next_cursor": None, "truncated": False}

    def menu(self, owner="U1", channel="C1"):
        response = notion.tool(self.client, owner, channel, "manage_notion", {})
        self.assertNotIn(MINUTES["title"], response)
        posted = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((posted["user"], posted["channel"]), (owner, channel))
        return self.options()

    def options(self):
        blocks = self.client.chat_postEphemeral.call_args.kwargs["blocks"]
        return {el["action_id"]: el for block in blocks for el in block.get("elements", [])}

    def check(self, button, *, owner="U1", channel="C1"):
        notion.check_connection(self.client, {"user": {"id": owner}, "channel": {"id": channel}, "actions": [button]})

    def bind(self, *, write=False, channel="C1"):
        auth = notion.account()
        return auth.bind("U1", channel, MINUTES["id"], MINUTES["title"], write, version=auth.version("U1")).key

    def discover(self, kind="database", query="議事録", *, owner="U1", channel="C1", cursor=None, scheduled=None):
        args = {"kind": kind, "query": query}
        if cursor is not None:
            args["cursor"] = cursor
        return json.loads(notion.tool(self.client, owner, channel, "find_notion_targets", args, scheduled=scheduled))

    def test_unconfigured_owner_gets_private_setup_instructions_only(self):
        self.assertEqual(set(self.menu("U3")), {"notion_check"})
        posted = self.client.chat_postEphemeral.call_args.kwargs
        for phrase in ("app.notion.com/developers/connections", "Configuration", "Show", "接続を追加",
                       "Slack に貼らない", "src.setup_notion U3", "接続を確認"):
            self.assertIn(phrase, str(posted["blocks"]))
        self.connection.assert_not_called()
        self.assertFalse(notion.databases("U3", "C1"))

    def test_check_reads_saved_key_without_restart_or_leaking_it_to_slack(self):
        file = config.RUNTIME_DIR / "synthetic.env"
        self.enterContext(patch.object(config, "dotenv_values", dotenv_values))
        self.enterContext(patch.object(config, "ENV_FILE", file))
        check = self.menu("U3")["notion_check"]
        file.write_text("NOTION_TOKEN_U3=synthetic-example\n")
        self.check(check, owner="U2")
        self.check(check, owner="U3", channel="C2")
        self.connection.assert_not_called()
        self.check(check, owner="U3")
        self.connection.assert_called_once_with("synthetic-example")
        self.assertFalse(self.options())
        self.assertFalse(notion.databases("U3", "C1"))
        key = self.discover(owner="U3")["items"][0]["database"]
        self.assertIn(key, notion.databases("U3", "C1"))
        file.write_text("NOTION_TOKEN_U3=synthetic-replacement\n")
        self.assertFalse(notion.databases("U3", "C1"))
        file.unlink()
        self.check(check, owner="U3")
        self.assertIn("notion_check", self.options())
        self.assertNotIn("synthetic-", str(self.client.chat_postEphemeral.call_args_list))

    def test_invalid_key_or_missing_content_has_a_private_retry(self):
        self.api.sources.side_effect = [notion.NotionUnauthorized("mock-first-secret"), {"items": []},
                                        {"items": [MINUTES]}]
        self.api.parents.return_value = {"items": []}
        check = self.menu()["notion_check"]
        self.assertIn("受け付けません", self.client.chat_postEphemeral.call_args.kwargs["text"])
        self.check(check)
        self.assertIn("接続を追加", str(self.client.chat_postEphemeral.call_args.kwargs))
        self.check(self.options()["notion_check"])
        self.assertFalse(self.options())
        self.assertIn("接続済み", self.client.chat_postEphemeral.call_args.kwargs["text"])
        self.assertNotIn("mock-first-secret", str(self.client.chat_postEphemeral.call_args_list))

    def test_check_only_reports_connection_without_listing_or_binding_targets(self):
        for visible in ([MINUTES], []):
            with self.subTest(visible=visible):
                self.api.sources.return_value = {"items": visible}
                self.assertFalse(self.menu())
                posted = self.client.chat_postEphemeral.call_args.kwargs
                self.assertIn("接続済み", posted["text"])
                for value in (*MINUTES.values(), *PARENT.values(), *self.tokens.values()):
                    self.assertNotIn(value, str(posted))
                self.assertFalse(notion.databases("U1", "C1"))
        self.api.parents.assert_called_once()

    def test_discovery_rechecks_membership_sharing_and_profile_before_contacting_notion(self):
        for change in (patch.dict(self.info, is_member=False), patch.dict(self.info, is_ext_shared=True),
                       patch.object(self.profile, "guard", False), patch.object(config, "ALLOWED_USER_IDS", {"U2"})):
            with change:
                with self.assertRaises(ValueError):
                    self.discover()
                with self.assertRaises(ValueError):
                    self.menu()
        self.connection.assert_not_called()
        self.assertFalse(notion.databases("U1", "C1"))

    def test_admin_channel_can_add_without_a_research_folder_or_a_selector(self):
        with (patch.object(config, "ADMIN_CHANNEL_ID", "C1"),
              patch.multiple(self.profile, name="default", guard=False)):
            with self.assertRaises(ValueError):
                self.discover(channel="C2")
            key = self.discover()["items"][0]["database"]
            self.api.create.return_value = {"created": True}
            args = {"database": key, "properties": {"題名": "合同ゼミ"}}
            notion.tool(self.client, "U1", "C1", "add_notion_page", args)
        self.api.create.assert_called_once_with(MINUTES["id"], properties=args["properties"])
        self.client.chat_postEphemeral.assert_not_called()

    def test_discovery_passes_search_and_cursor_without_posting_targets_to_slack(self):
        for kind, listing, target in (("database", self.api.sources, PAPERS), ("page", self.api.parents, PARENT)):
            with self.subTest(kind=kind):
                listing.side_effect = [{"items": [], "next_cursor": "test-cursor", "truncated": True},
                                       {"items": [target], "next_cursor": None, "truncated": False}]
                first = self.discover(kind, "例")
                self.assertEqual(first["items"], [])
                self.assertTrue(first["truncated"])
                second = self.discover(kind, "例", cursor=first["next_cursor"])
                self.assertEqual(listing.call_args_list, [call(None, query="例"), call("test-cursor", query="例")])
                item, = second["items"]
                self.assertEqual((item["title"], item["kind"]), (target["title"], kind))
                self.assertNotIn(target["id"], str(second))
                self.assertNotIn(self.tokens["U1"], str(second))
                binding, write = notion.grant("U1", "C1", "add:" + item["database"])
                self.assertTrue(write)
                self.assertEqual((binding.source_id, binding.kind), (target["id"], kind))
        self.client.chat_postEphemeral.assert_not_called()

    def test_discovery_from_another_channel_uses_a_separate_key_for_the_same_target(self):
        key = self.discover()["items"][0]["database"]
        self.assertEqual(key, self.discover()["items"][0]["database"])
        self.api.create.return_value = {"created": True}
        for owner, channel in (("U1", "C2"), ("U2", "C1")):
            with self.subTest(owner=owner, channel=channel):
                found = self.discover(owner=owner, channel=channel)["items"][0]["database"]
                self.assertNotEqual(found, key)
                self.connection.assert_called_with(self.tokens[owner])
                args = {"database": key, "properties": {"題名": "新規"}}
                with self.assertRaises(ValueError):
                    notion.tool(self.client, owner, channel, "add_notion_page", args)
                notion.tool(self.client, owner, channel, "add_notion_page", dict(args, database=found))
        self.assertEqual(self.api.create.call_count, 2)
        self.client.chat_postEphemeral.assert_not_called()

    def test_discovery_does_not_upgrade_an_existing_read_only_binding(self):
        key = self.bind()
        target, = self.discover()["items"]
        self.assertEqual(key, target["database"])
        self.assertFalse(target["write"])
        self.assertFalse(notion.grant("U1", "C1", "read:" + key)[0].write)
        with self.assertRaises(ValueError):
            notion.grant("U1", "C1", "add:" + key)
        with self.assertRaises(ValueError):
            notion.tool(self.client, "U1", "C1", "add_notion_page", {"database": key, "properties": {"題名": "例"}})
        self.api.create.assert_not_called()

    def test_rotating_the_connection_invalidates_discovered_keys(self):
        key = self.discover()["items"][0]["database"]
        self.tokens["U1"] = "mock-rotated-secret"
        with self.assertRaises(ValueError):
            notion.grant("U1", "C1", "add:" + key)
        self.assertNotEqual(self.discover()["items"][0]["database"], key)
        self.connection.assert_called_with(self.tokens["U1"])

    def test_connection_change_during_search_discards_the_old_results(self):
        def rotate(*args, **kwargs):
            self.tokens["U1"] = "mock-new-key"
            return {"items": [MINUTES]}

        self.api.sources.side_effect = rotate
        with self.assertRaisesRegex(ValueError, "接続が変わりました"):
            self.discover()
        self.assertFalse(notion.databases("U1", "C1"))

    def test_reconnecting_cannot_promote_a_read_only_destination(self):
        previous = self.bind()
        for replacement in ("mock-replacement", None, "mock-new-key"):
            if replacement is None:
                del self.tokens["U1"]
                self.assertIsNone(notion.connection("U1"))
                continue
            self.tokens["U1"] = replacement
            with self.assertRaises(ValueError):
                notion.grant("U1", "C1", "read:" + previous)
            target, = self.discover()["items"]
            self.assertNotEqual(previous, target["database"])
            self.assertFalse(target["write"])
            previous = target["database"]
            with self.assertRaises(ValueError):
                notion.grant("U1", "C1", "add:" + previous)
            self.assertTrue(self.discover(channel="C2")["items"][0]["write"])
            self.assertTrue(self.discover(owner="U2")["items"][0]["write"])

    def test_schedules_cannot_discover_new_targets(self):
        key = self.bind(write=True)
        for scope in ("read:" + key, "add:" + key):
            for kind in ("database", "page"):
                with self.assertRaises(ValueError):
                    self.discover(kind, scheduled=scope)
        self.api.sources.assert_not_called()
        self.api.parents.assert_not_called()

    def test_parent_discovery_enables_child_creation_only_and_can_be_revoked(self):
        key = self.discover("page", "研究メモ")["items"][0]["database"]
        self.api.create_child.return_value = {"created": True}
        args = {"database": key, "title": "子の例"}
        notion.tool(self.client, "U1", "C1", "add_notion_page", args)
        self.api.create_child.assert_called_once_with(PAGE, title="子の例")
        self.api.create.assert_not_called()
        with self.assertRaises(ValueError):
            notion.write_preview("U1", "C1", {"database": key, "page": PAGE, "properties": {"題名": "例"}})
        self.assertTrue(notion.account().unbind("U1", "C1", key))
        with self.assertRaises(ValueError):
            notion.tool(self.client, "U1", "C1", "add_notion_page", args)
        self.api.create_child.assert_called_once()

    def test_child_and_database_page_arguments_cannot_be_swapped(self):
        parent = self.discover("page", "研究メモ")["items"][0]["database"]
        database = self.discover()["items"][0]["database"]
        for args in ({"database": parent, "properties": {"題名": "例"}}, {"database": database, "title": "例"}):
            with self.assertRaises(ValueError):
                notion.tool(self.client, "U1", "C1", "add_notion_page", args)
        self.api.create.assert_not_called()
        self.api.create_child.assert_not_called()

    def test_read_only_source_rejects_writes_and_cross_scope_reads(self):
        key = self.bind()
        self.api.search.return_value = {"items": []}
        args = {"database": key, "query": "測定条件"}
        result = notion.tool(self.client, "U1", "C1", "search_notion", args, scheduled="read:" + key)
        self.assertEqual(json.loads(result), {"items": []})
        self.api.search.assert_called_once_with(MINUTES["id"], query="測定条件")
        for owner, channel in (("U2", "C1"), ("U1", "C2")):
            with self.assertRaises(ValueError):
                notion.tool(self.client, owner, channel, "read_notion", {"database": key, "page": PAGE})
        self.api.read.assert_not_called()
        with self.assertRaises(ValueError):
            notion.grant("U1", "C1", "add:" + key)
        with self.assertRaises(ValueError):
            notion.tool(self.client, "U1", "C1", "add_notion_page", {"database": key}, scheduled="add:" + key)
        self.api.create.assert_not_called()

    def test_scheduled_add_requires_the_exact_approved_scope(self):
        key = self.bind(write=True)
        args = {"database": key, "properties": {"題名": "例"}}
        for scope in ("read:" + key, "add:unrelated"):
            with self.assertRaises(ValueError):
                notion.tool(self.client, "U1", "C1", "add_notion_page", args, scheduled=scope)
        self.api.create.assert_not_called()
        self.api.create.return_value = {"created": True}
        notion.tool(self.client, "U1", "C1", "add_notion_page", args, scheduled="add:" + key)
        self.api.create.assert_called_once_with(MINUTES["id"], properties=args["properties"])
        with self.assertRaises(ValueError):
            notion.tool(self.client, "U1", "C1", "update_notion_page", args, scheduled="add:" + key)
        self.api.update.assert_not_called()
        self.assertNotEqual(self.bind(), key)
        with self.assertRaises(ValueError):
            notion.tool(self.client, "U1", "C1", "add_notion_page", args, scheduled="add:" + key)
        self.api.create.assert_called_once()

    def test_unbinding_invalidates_stale_grants_only_in_the_selected_channel(self):
        key = self.bind(write=True)
        other = self.bind(write=True, channel="C2")
        self.assertTrue(notion.account().unbind("U1", "C1", key))
        with self.assertRaises(ValueError):
            notion.grant("U1", "C1", "add:" + key)
        self.assertIn(other, notion.databases("U1", "C2"))
        self.tokens["U1"] = "mock-rotated-secret"
        self.assertFalse(notion.databases("U1", "C2"))

    def test_manual_write_rechecks_the_shared_channel_and_binding_after_preview(self):
        key = self.bind(write=True)
        args = {"database": key, "page": PAGE, "properties": {"題名": "例の更新"}}
        preview = notion.write_preview("U1", "C1", args)
        for item in (MINUTES["title"], PAGE.replace("-", ""), "例の更新"):
            self.assertIn(item, preview)
        with patch.dict(self.info, is_ext_shared=True), self.assertRaises(ValueError):
            notion.write(self.client, "U1", "C1", args)
        self.api.update.assert_not_called()
        self.api.update.return_value = {"url": "https://example.invalid/page"}
        self.assertIn(self.api.update.return_value["url"], notion.write(self.client, "U1", "C1", args))
        self.api.update.assert_called_once_with(MINUTES["id"], page=PAGE, properties=args["properties"])
        self.assertTrue(notion.account().unbind("U1", "C1", key))
        with self.assertRaises(ValueError):
            notion.write(self.client, "U1", "C1", args)
        self.api.update.assert_called_once()

    def test_manual_add_shows_a_duplicate_without_updating_the_existing_page(self):
        args = {"database": self.bind(write=True), "properties": {"題名": "例の記録"}, "unique_by": "題名"}
        self.api.create.assert_not_called()
        self.api.create.return_value = {"created": False, "url": "https://example.invalid/page"}
        answer = notion.tool(self.client, "U1", "C1", "add_notion_page", args)
        self.assertEqual(json.loads(answer), self.api.create.return_value)
        self.api.create.assert_called_once_with(MINUTES["id"], properties=args["properties"], unique_by="題名")
        self.api.update.assert_not_called()
