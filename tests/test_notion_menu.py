"""架空の Slack と Notion を使い、実際の接続先の記録とツールの権限を照合する。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from dotenv import dotenv_values
from slack_sdk.models.blocks import StaticSelectElement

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
        self.enterContext(patch.object(notion, "_options", {}))
        self.profile = SimpleNamespace(name="research", guard=True)
        self.enterContext(patch.object(notion.profiles, "from_info", return_value=self.profile))
        self.client = Mock(spec=["conversations_info", "chat_postEphemeral", "chat_postMessage"])
        self.info = {"is_member": True, "is_ext_shared": False}
        self.client.conversations_info.side_effect = lambda channel: {"channel": {"id": channel, **self.info}}
        self.addCleanup(self.client.chat_postMessage.assert_not_called)
        self.connection = self.enterContext(patch.object(notion, "Notion", autospec=True))
        self.api = self.connection.return_value
        self.api.sources.return_value = {"items": [MINUTES, PAPERS]}
        self.api.schema.side_effect = lambda source: {x["id"]: x for x in (MINUTES, PAPERS)}[source]
        self.api.parents.return_value = {"items": [PARENT]}
        self.api.parent.return_value = PARENT

    def menu(self, owner="U1", channel="C1"):
        response = notion.tool(self.client, owner, channel, "manage_notion", {})
        self.assertNotIn(MINUTES["title"], response)
        posted = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((posted["user"], posted["channel"]), (owner, channel))
        return self.options()

    def options(self):
        blocks = self.client.chat_postEphemeral.call_args.kwargs["blocks"]
        return {el["action_id"]: el for block in blocks for el in block.get("elements", [])}

    def choose(self, option, index=0, *, owner="U1", channel="C1", action=None):
        selected = {"action_id": action or option["action_id"]}
        if "options" in option:
            selected["selected_option"] = option["options"][index]
        else:
            selected["value"] = option["value"]
        notion.select_database(self.client, {"user": {"id": owner}, "channel": {"id": channel}, "actions": [selected]})

    def bind(self, *, write=False, channel="C1"):
        self.choose(self.menu(channel=channel)["notion_write" if write else "notion_read"], channel=channel)
        binding, = notion.account().bindings("U1", channel)
        self.assertEqual((binding.source_id, binding.write), (MINUTES["id"], write))
        return binding.key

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
        self.choose(check, owner="U2")
        self.choose(check, owner="U3", channel="C2")
        self.connection.assert_not_called()
        self.choose(check, owner="U3")
        self.connection.assert_called_once_with("synthetic-example")
        self.choose(self.options()["notion_read"], owner="U3")
        self.assertTrue(notion.databases("U3", "C1"))
        file.write_text("NOTION_TOKEN_U3=synthetic-replacement\n")
        self.assertFalse(notion.databases("U3", "C1"))
        file.unlink()
        self.choose(check, owner="U3")
        self.assertIn("notion_check", self.options())
        self.assertNotIn("synthetic-", str(self.client.chat_postEphemeral.call_args_list))

    def test_invalid_key_or_missing_content_has_a_private_retry(self):
        self.api.sources.side_effect = [notion.NotionUnauthorized("mock-first-secret"), {"items": []},
                                        {"items": [MINUTES]}]
        check = self.menu()["notion_check"]
        self.assertIn("受け付けません", self.client.chat_postEphemeral.call_args.kwargs["text"])
        self.choose(check)
        self.assertIn("接続を追加", str(self.client.chat_postEphemeral.call_args.kwargs))
        self.choose(self.options()["notion_more"])
        self.assertIn("notion_read", self.options())
        self.assertNotIn("mock-first-secret", str(self.client.chat_postEphemeral.call_args_list))

    def test_private_options_are_bound_to_owner_channel_operation_and_used_once(self):
        options = self.menu()
        selected = options["notion_read"]
        self.connection.assert_called_once_with(self.tokens["U1"])
        self.assertIn(MINUTES["title"], str(selected))
        for value in (*self.tokens.values(), MINUTES["id"], PAPERS["id"]):
            self.assertNotIn(value, str(self.client.chat_postEphemeral.call_args))
        for invalid in ({"owner": "U2"}, {"channel": "C2"}, {"action": "notion_write"}):
            self.choose(selected, **invalid)
        self.api.schema.assert_not_called()
        self.client.chat_postEphemeral.assert_called_once()
        self.choose(selected)
        self.choose(selected)
        self.api.schema.assert_called_once_with(MINUTES["id"])
        self.assertEqual(self.client.chat_postEphemeral.call_count, 2)
        self.assertEqual(list(notion.databases("U1", "C1").values()),
                         [{"name": MINUTES["title"], "write": False, "kind": "database"}])
        self.assertEqual(notion.databases("U1", "C2"), {})
        self.assertEqual(notion.databases("U2", "C1"), {})

    def test_selection_rechecks_access_even_after_opening_a_menu(self):
        for change in (patch.dict(self.info, is_member=False), patch.dict(self.info, is_ext_shared=True),
                       patch.object(self.profile, "guard", False), patch.object(config, "ALLOWED_USER_IDS", {"U2"})):
            menu = self.menu()
            with change, self.assertLogs(notion.log, "WARNING"):
                self.choose(menu["notion_write"])
                with self.assertRaises(ValueError):
                    self.menu()
        self.api.schema.assert_not_called()
        self.assertFalse(notion.databases("U1", "C1"))

    def test_pagination_invalidates_previous_choices_without_exposing_the_cursor(self):
        self.api.sources.side_effect = [{"items": [MINUTES], "next_cursor": "test-cursor"}, {"items": [PAPERS]}]
        first = self.menu()
        self.assertNotIn("test-cursor", str(first))
        self.choose(first["notion_more"])
        self.assertEqual(self.api.sources.call_args_list, [call(None), call("test-cursor")])
        second = self.options()
        self.assertNotIn("notion_more", second)
        self.choose(first["notion_read"])
        self.api.schema.assert_not_called()
        self.choose(second["notion_read"])
        self.api.schema.assert_called_once_with(PAPERS["id"])

    def test_expired_or_replaced_credentials_cannot_use_a_saved_choice(self):
        with patch.object(notion.time, "monotonic", return_value=100) as now:
            menu = self.menu()
            now.return_value += 600
            self.choose(menu["notion_read"])
        menu = self.menu()
        self.tokens["U1"] = "mock-rotated-secret"
        self.choose(menu["notion_write"])
        self.api.schema.assert_not_called()
        self.assertFalse(notion.databases("U1", "C1"))

    def test_switching_and_paging_keep_the_parent_cursor_and_permissions_private(self):
        self.api.parents.side_effect = [{"items": [], "next_cursor": "private-cursor"}, {"items": [PARENT]}]
        database = self.menu()
        self.assertEqual(database["notion_switch"]["text"]["text"], "親ページを選ぶ")
        self.choose(database["notion_switch"])
        first = self.options()
        self.assertNotIn("private-cursor", str(first))
        self.assertNotIn("notion_write", first)
        self.choose(first["notion_more"])
        self.assertEqual(self.api.parents.call_args_list, [call(None), call("private-cursor")])
        second = self.options()
        self.assertEqual(second["notion_switch"]["text"]["text"], "データベースを選ぶ")
        self.choose(database["notion_write"])
        self.api.schema.assert_not_called()
        self.choose(second["notion_read"])
        self.choose(second["notion_write"])
        self.api.parent.assert_called_once_with(PAGE)
        key, = notion.databases("U1", "C1")
        self.assertEqual(notion.databases("U1", "C1")[key], {"name": PARENT["title"], "write": False, "kind": "page"})
        with self.assertRaises(ValueError):
            notion.tool(self.client, "U1", "C1", "add_notion_page", {"database": key, "title": "例"})
        self.api.create_child.assert_not_called()
        self.choose(second["notion_switch"])
        self.assertIn(MINUTES["title"], str(self.options()["notion_read"]))
        self.assertTrue(all((c.kwargs["user"], c.kwargs["channel"]) == ("U1", "C1")
                            for c in self.client.chat_postEphemeral.call_args_list))

    def test_write_selection_confirms_standing_permission_and_stays_within_slack_limits(self):
        self.api.parents.return_value = {"items": [dict(PARENT, title="あ" * 120)]}
        for kind in ("database", "page"):
            with self.subTest(kind=kind):
                notion.menu(self.client, "U1", "C1", kind=kind)
                posted = self.client.chat_postEphemeral.call_args.kwargs
                self.assertIn("参加者", str(posted["blocks"]))
                options = self.options()
                self.assertNotIn("confirm", options["notion_read"])
                select = StaticSelectElement(**options["notion_write"]).to_dict()
                self.assertIn("毎回の確認なし", select["confirm"]["text"]["text"])
                self.assertIn("その都度確認" if kind == "database" else "直下だけ", select["confirm"]["text"]["text"])
                self.assertTrue(all(len(v["text"]["text"]) <= 75 for v in select["options"]))

    def test_parent_binding_enables_child_creation_only_and_can_be_removed(self):
        notion.menu(self.client, "U1", "C1", kind="page")
        self.choose(self.options()["notion_write"])
        key, = notion.databases("U1", "C1")
        self.api.create_child.return_value = {"created": True}
        args = {"database": key, "title": "子の例"}
        notion.tool(self.client, "U1", "C1", "add_notion_page", args)
        self.api.create_child.assert_called_once_with(PAGE, title="子の例")
        self.api.create.assert_not_called()
        notion.menu(self.client, "U1", "C1", kind="page")
        self.choose(self.options()["notion_remove"])
        with self.assertRaises(ValueError):
            notion.tool(self.client, "U1", "C1", "add_notion_page", args)
        self.api.create_child.assert_called_once()

    def test_parent_rechecks_id_and_name_before_granting_access(self):
        for changed in (dict(PARENT, id=MINUTES["id"]), dict(PARENT, title="変更後")):
            with self.subTest(changed=changed), self.assertLogs(notion.log, "WARNING"):
                self.api.parent.return_value = changed
                notion.menu(self.client, "U1", "C1", kind="page")
                self.choose(self.options()["notion_write"])
                self.assertFalse(notion.databases("U1", "C1"))

    def test_schema_failure_or_rename_does_not_bind_or_echo_raw_errors(self):
        self.api.schema.side_effect = [TimeoutError("raw-error"), dict(MINUTES, title="変更後")]
        with self.assertLogs(notion.log, "WARNING") as logs:
            for _ in range(2):
                self.choose(self.menu()["notion_write"])
                self.assertFalse(notion.databases("U1", "C1"))
        self.assertNotIn("raw-error", str(logs.output) + str(self.client.chat_postEphemeral.call_args_list))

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
        self.choose(self.menu()["notion_remove"])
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
        self.choose(self.menu()["notion_remove"])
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
