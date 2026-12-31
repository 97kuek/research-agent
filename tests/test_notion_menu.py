"""架空の Slack と Notion を使い、実際の接続先の記録とツールの権限を照合する。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from dotenv import dotenv_values

from bot_case import config
from src import notion


MINUTES = {"id": "11111111-1111-4111-8111-111111111111", "title": "例の議事録"}


class NotionMenuTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tokens = {"U1": "mock-first-secret", "U2": "mock-second-secret"}
        self.enterContext(patch.multiple(config, RUNTIME_DIR=root, ENV_FILE=root / ".env",
                                         NOTION_TOKENS=self.tokens, ADMIN_CHANNEL_ID="C9",
                                         ALLOWED_USER_IDS={"U1", "U2", "U3"}))
        self.profile = notion.profiles.Profile("research", "", "{}", guard=True, experiments=False)
        self.enterContext(patch.object(notion.profiles, "from_info", return_value=self.profile))
        self.client = Mock(spec=["conversations_info", "chat_postEphemeral", "chat_postMessage"])
        self.info = {"is_member": True, "is_ext_shared": False}
        self.client.conversations_info.side_effect = lambda channel: {"channel": {"id": channel, **self.info}}
        self.addCleanup(self.client.chat_postMessage.assert_not_called)
        self.connection = self.enterContext(patch.object(notion, "Notion", autospec=True))
        self.api = self.connection.return_value
        self.api.sources.return_value = {"items": [MINUTES]}

    def legacy_read_only_key(self):
        # 旧版で「閲覧のみ」を選んだときの保存状態を再現する。
        key = self.target()["database"]
        with notion.account()._db(write=True) as db:
            db.execute("UPDATE bindings SET writable=0 WHERE key=?", (key,))
        return key

    def target(self, owner="U1", channel="C1"):
        result = notion.tool(self.client, owner, channel, "find_notion_targets", {"kind": "database", "query": "議事録"})
        item, = json.loads(result)["items"]
        return item

    def add(self, args, *, owner="U1", channel="C1", scheduled=None):
        return notion.tool(self.client, owner, channel, "add_notion_page", args, scheduled=scheduled)

    def test_change_preview_requires_all_values_to_be_readable_on_the_card(self):
        key = self.target()["database"]
        for properties in ({"列": "あ" * 1500, "別の列": "い" * 1500}, {"値": "abc\u202edef"},
                           {"期間": {"start": "2028-01-10", "end": "2028-01-13", "別の列": 1}}):
            with self.subTest(columns=list(properties)), self.assertRaises(ValueError):
                notion.write_preview("U1", "C1", {"database": key, "page": "2" * 32, "properties": properties})
        with self.assertRaises(ValueError):
            notion.tool(self.client, "U1", "C1", "update", {"database": key})
        self.api.update.assert_not_called()

    def test_check_reads_saved_key_without_restart_or_leaking_it_to_slack(self):
        file = config.RUNTIME_DIR / "synthetic.env"
        self.enterContext(patch.object(config, "dotenv_values", dotenv_values))
        self.enterContext(patch.object(config, "ENV_FILE", file))
        notion.tool(self.client, "U3", "C1", "manage_notion", {})
        posted = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((posted["user"], posted["channel"]), ("U3", "C1"))
        self.assertIn("src.setup_notion U3", posted["text"])
        self.assertIn("@Research Agent Notion につながってる？", posted["text"])
        self.assertEqual([block["type"] for block in posted["blocks"]], ["section"])
        file.write_text("NOTION_TOKEN_U3=synthetic-example\n")
        with self.assertRaises(notion.NotionError):
            notion.tool(self.client, "U4", "C1", "manage_notion", {})
        self.connection.assert_not_called()
        with patch.object(notion.Auth, "discover") as discover:
            notion.tool(self.client, "U3", "C1", "manage_notion", {})
        discover.assert_not_called()
        self.connection.assert_called_once_with("synthetic-example")
        posted = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((posted["user"], posted["channel"]), ("U3", "C1"))
        self.assertIn("接続済み", posted["text"])
        messages = str(self.client.chat_postEphemeral.call_args_list)
        self.assertNotIn("synthetic-", messages)
        self.assertNotIn(MINUTES["title"], messages)

    def test_retry_by_conversation_after_failed_connection_or_missing_share(self):
        self.api.sources.side_effect = [notion.NotionUnauthorized(), notion.NotionTemporaryError("一時的な障害"),
                                        {"items": []}]
        self.api.parents.return_value = {"items": []}
        for expected in ("src.setup_notion U1", "一時的な障害", "接続を追加"):
            with self.subTest(expected=expected):
                notion.tool(self.client, "U1", "C1", "manage_notion", {})
                posted = self.client.chat_postEphemeral.call_args.kwargs
                self.assertEqual((posted["user"], posted["channel"]), ("U1", "C1"))
                self.assertIn(expected, posted["text"])
                self.assertIn("@Research Agent Notion につながってる？", posted["text"])
                self.assertEqual([block["type"] for block in posted["blocks"]], ["section"])

    def test_discovery_rechecks_membership_sharing_and_profile_before_contacting_notion(self):
        for reason, change in (
            ("membership", patch.dict(self.info, is_member=False)),
            ("external", patch.dict(self.info, is_ext_shared=True)),
            ("unconfigured", patch.multiple(self.profile, name="default", guard=False)),
            ("guard", patch.object(self.profile, "guard", False)),
            ("owner", patch.object(config, "ALLOWED_USER_IDS", {"U2"})),
        ):
            with self.subTest(reason=reason), change, self.assertRaises(ValueError):
                self.target()
        self.connection.assert_not_called()

    def test_discovery_from_another_channel_uses_a_separate_key_for_the_same_target(self):
        key = self.target()["database"]
        self.assertEqual(key, self.target()["database"])
        self.assertFalse(self.target()["used_before"])
        self.api.create.return_value = {"created": True}
        for owner, channel in (("U1", "C2"), ("U2", "C1")):
            with self.subTest(owner=owner, channel=channel):
                found = self.target(owner=owner, channel=channel)["database"]
                self.assertNotEqual(found, key)
                self.connection.assert_called_with(self.tokens[owner])
                args = {"database": key, "properties": {"題名": "新規"}}
                with self.assertRaises(ValueError):
                    self.add(args, owner=owner, channel=channel)
                self.add(dict(args, database=found), owner=owner, channel=channel)
                self.assertTrue(self.target(owner=owner, channel=channel)["used_before"])
                self.assertFalse(self.target()["used_before"])
        self.assertEqual(self.api.create.call_count, 2)
        self.client.chat_postEphemeral.assert_not_called()

    def test_only_currently_shared_targets_can_show_previous_use(self):
        self.api.sources.return_value = {"items": []}
        empty = notion.tool(self.client, "U1", "C1", "find_notion_targets", {"kind": "database", "query": "会議"})
        self.assertIn("query", json.loads(empty)["hint"])
        self.api.sources.return_value = {"items": [MINUTES]}
        item = self.target()
        self.api.read.return_value = {"title": "議事録"}
        notion.tool(self.client, "U1", "C1", "read_notion", {"database": item["database"], "page": "page"})
        self.assertTrue(self.target()["used_before"])
        self.api.sources.return_value = {"items": []}
        self.assertEqual(json.loads(notion.tool(self.client, "U1", "C1", "find_notion_targets",
                                               {"kind": "database"}))["items"], [])
        self.api.sources.return_value = {"items": [MINUTES]}
        self.tokens["U1"] = "mock-new-key"
        self.assertFalse(self.target()["used_before"])

    def test_denied_before_write_is_reported_as_not_written(self):
        args = {"database": self.target()["database"], "properties": {"題名": "例"}}
        self.api.create.side_effect = lambda *a, **kw: self.api.before_write()
        current = Mock(side_effect=[True, False])
        with self.assertRaisesRegex(notion.NotionError, "書き込んでいません"):
            notion.tool(self.client, "U1", "C1", "add_notion_page", args, current=current)

    def test_discovery_preserves_read_only_access_for_manual_and_scheduled_adds(self):
        key = self.legacy_read_only_key()
        target = self.target()
        self.assertEqual(key, target["database"])
        self.assertFalse(target["write"])
        self.assertFalse(notion.grant("U1", "C1", "read:" + key)[0].write)
        with self.assertRaises(ValueError):
            notion.grant("U1", "C1", "add:" + key)
        for scheduled in (None, "add:" + key):
            with self.subTest(scheduled=scheduled), self.assertRaisesRegex(ValueError, "閲覧限定"):
                self.add({"database": key, "properties": {"題名": "例"}}, scheduled=scheduled)
        self.api.create.assert_not_called()

    def test_connection_change_during_search_discards_the_old_results(self):
        def rotate(*args, **kwargs):
            self.tokens["U1"] = "mock-new-key"
            return {"items": [MINUTES]}

        self.api.sources.side_effect = rotate
        with self.assertRaisesRegex(ValueError, "接続が変わりました"):
            self.target()

    def test_reconnecting_cannot_promote_a_read_only_destination(self):
        previous = self.legacy_read_only_key()
        self.tokens["U1"] = "mock-new-key"
        with self.assertRaises(ValueError):
            notion.grant("U1", "C1", "read:" + previous)
        target = self.target()
        self.assertFalse(target["write"])
        with self.assertRaises(ValueError):
            notion.grant("U1", "C1", "add:" + target["database"])
        self.assertTrue(self.target(channel="C2")["write"])
