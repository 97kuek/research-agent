"""本人の設定をまとめて変更し、未承認の共有案は依頼者と管理者だけが読めることを確認する。"""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from bot_case import config
from src import memory_ui as ui
from src.memory_store import Store


class MemoryUITest(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.client = Mock(spec=["chat_postMessage", "chat_postEphemeral"])
        self.refs = {"modified": True}
        self.blocked = set()

        def access(client, owner, channel):
            if (owner, channel) in self.blocked:
                raise ValueError
            return self.store, "T1", "folder-" + channel

        self.enterContext(patch.multiple(ui.memory, access=access, enabled=lambda: True,
                                         admins=lambda: {"U9"}, admin_channel=lambda: "C9"))
        self.enterContext(patch.dict(ui._buttons, clear=True))
        self.enterContext(patch.object(config, "SCHEDULE_TIMEZONE", "Asia/Tokyo"))

    def personal(self, kind, *, target="folder-C1", refs=None, **options):
        return ui.personal(self.client, "U1", "C1", kind=kind, target=target,
                           refs=self.refs if refs is None else refs, **options)

    def show(self, kind, user="U1", channel="C1", **options):
        ui.show(self.client, user, channel, kind=kind, **options)
        return self.client.method_calls[-1].kwargs

    def button(self, action="approve"):
        card = next(c.kwargs for c in reversed(self.client.chat_postEphemeral.call_args_list)
                    if c.kwargs["user"] == "U9" and c.kwargs["channel"] == "C9")
        buttons = {b["action_id"]: b for block in card["blocks"] for b in block.get("elements", [])}
        self.assertEqual(set(buttons), {"memory_approve", "memory_reject"})
        return buttons["memory_" + action]

    def click(self, button, user="U9", channel="C9"):
        ui.on_action(Mock(), {"user": {"id": user}, "channel": {"id": channel}, "team": {"id": "T1"},
                              "actions": [button]}, self.client)

    def settings(self, user="U1", channel="C1", offset=0):
        context = ui.memory.Context(channel, user, "folder-" + channel, interactive=True)
        return json.loads(context.read(self.client, scope="settings", offset=offset))

    def test_two_personal_settings_return_facts_without_sending_slack_messages(self):
        nickname = self.personal("nickname", text="アオちゃん", audience="here")
        preference = self.personal("preference", text="親しげに話す")
        self.assertEqual(nickname, dict(kind="nickname", action="save", text="アオちゃん",
                                        audience="here", expires_on=None))
        self.assertEqual(preference, dict(kind="preference", action="save", text="親しげに話す",
                                          audience="here", expires_on=None))
        ui.memory.check(self.client, "U1", "C1", "folder-C1", self.refs)
        self.assertFalse(self.client.method_calls)
        self.assertNotIn("アオちゃん", str(self.refs))
        self.assertNotIn("親しげに話す", str(self.refs))

    def test_only_the_current_owners_active_settings_can_be_read_and_updated(self):
        self.personal("nickname", text="アオさん")
        self.personal("nickname", text="ユウさん", expires="2100-03-31")
        self.personal("preference", text="比較は表", audience="all", expires="2100-03-31")
        self.personal("preference", previous="比較は表", text="比較は箇条書き")
        items = self.settings()["items"]
        self.assertEqual([(x["text"], x["audience"]) for x in items], [("ユウさん", "here"), ("比較は箇条書き", "all")])
        self.assertEqual([x["expires_on"] for x in items], ["2100-03-31"] * 2)
        self.assertFalse(self.settings(user="U9")["items"])
        self.assertEqual(self.settings(channel="C2")["items"], [items[1]])
        self.personal("preference", previous="比較は箇条書き", audience="here", expires="none")
        self.assertFalse(self.settings(channel="C2")["items"])
        self.assertEqual(self.store.own("T1", "U1")[-1]["expires"], 0)
        ui.memory.check(self.client, "U1", "C1", "folder-C1", self.refs)
        deleted = self.personal("preference", previous="比較は箇条書き", action="forget")
        self.assertEqual(deleted, dict(kind="preference", action="forget", audience="here", expires_on=None))
        self.personal("nickname", action="forget")
        self.assertEqual(self.store.own("T1", "U1"), [])
        ui.memory.check(self.client, "U1", "C1", "folder-C1", self.refs)
        self.assertFalse(self.client.method_calls)

    def test_ambiguous_or_stale_requests_leave_settings_unchanged(self):
        self.personal("preference", text="表で比較", audience="all")
        self.personal("preference", text="表で比較")
        original = self.store.own("T1", "U1")
        self.assertEqual(len(original), 2)
        for kind, options in [
                ("preference", dict(previous="表で比較", action="forget")),
                ("preference", dict(previous="表で", text="文章で")),
                ("nickname", dict(target="old-folder", text="ユウ")),
                ("nickname", dict(refs={"team": "T2"}, text="ユウ")),
                ("nickname", dict(text="ユウ", expires="2000-01-01")),
                ("nickname", dict(text="ユウ", audience="all")),
                ("preference", dict(text="文章で", channels="C1")),
                ("preference", dict(text="文章で", refs={"team": "T1", "shared": [["id", 1]]})),
                ("share", dict(text="共有する文"))]:
            with self.subTest(kind=kind, options=options), self.assertRaisesRegex(ValueError, ".+"):
                self.personal(kind, **options)
        self.assertEqual(self.store.own("T1", "U1"), original)
        self.personal("preference", previous="表で比較", action="forget", audience="here")
        with self.assertRaises(ValueError):
            self.personal("preference", previous="表で比較", action="forget", audience="here")
        remaining, = self.store.own("T1", "U1")
        self.assertEqual(remaining["targets"], {})

    def test_only_versions_written_in_this_turn_are_refreshed_for_delivery(self):
        self.personal("nickname", text="アオさん")
        self.personal("preference", text="表で比較")
        context = ui.memory.Context("C1", "U1", "folder-C1", interactive=True, refs=self.refs)
        context.read(self.client, scope="settings")
        stale = deepcopy(self.refs)
        self.personal("nickname", text="ユウさん")
        self.personal("preference", previous="表で比較", expires="2100-03-31")
        with self.assertRaisesRegex(ValueError, "呼び名が変わりました"):
            self.personal("nickname", text="ケイさん", refs=stale)
        with self.assertRaisesRegex(ValueError, "返信の好みが変わりました"):
            self.personal("preference", previous="表で比較", action="forget", refs=stale)
        self.personal("preference", text="結論を先に", refs=stale)
        with self.assertRaises(PermissionError):
            ui.memory.check(self.client, "U1", "C1", "folder-C1", stale)
        ui.memory.check(self.client, "U1", "C1", "folder-C1", self.refs)

    def test_read_settings_keeps_text_intact_across_pages_and_only_returns_public_fields(self):
        entries = [f"{i}. <@U9> " + "例" * 980 for i in range(13)]
        for text in entries:
            self.personal("preference", text=text, audience="all")
        first = self.settings()
        last = self.settings(offset=first["next_offset"])
        self.assertNotIn("next_offset", last)
        items = first["items"] + last["items"]
        self.assertEqual([item["text"] for item in items], entries)
        for item in items:
            self.assertEqual(set(item), {"text", "kind", "confirmed_at", "expires_on", "audience"})

    def test_shared_destinations_and_source_are_checked_again_before_approval(self):
        card = self.show("share", text="予約は佐藤さん", channels="C2,C3", thread="1.2", ts="1.2")
        self.client.chat_postMessage.assert_called_once_with(channel="C1", thread_ts="1.2", text=card["text"])
        self.assertNotIn("予約は佐藤さん", str(card))
        private = self.show("pending", thread="1.2", ts="1.2")
        self.assertIsNone(private["thread_ts"])
        self.assertEqual(private["user"], "U1")
        self.assertIn("予約は佐藤さん", str(private))
        self.client.chat_postMessage.assert_called_once()
        self.assertIn("承認", card["text"])
        self.assertNotIn("button", str(card))
        self.assertNotIn("予約は佐藤さん", str(self.button()))
        self.assertEqual(ui.pending_count(self.client, "U1", "C9"), 0)
        self.assertEqual(ui.pending_count(self.client, "U9", "C1"), 0)
        self.assertEqual(ui.pending_count(self.client, "U9", "C9"), 1)
        self.blocked.add(("U9", "C1"))
        self.assertEqual(ui.pending_count(self.client, "U9", "C9"), 0)
        with self.assertLogs(ui.log, level="WARNING"):
            self.click(self.button())
        self.assertFalse(self.store.shared("T1", "C2", "folder-C2"))
        self.blocked.clear()
        self.assertNotIn("予約は佐藤さん", str(self.show("pending", user="U2")))
        self.show("pending", user="U9", channel="C9")
        self.click(self.button())
        self.assertEqual(ui.pending_count(self.client, "U9", "C9"), 0)
        self.assertNotIn("予約は佐藤さん", str(self.settings()))
        self.show("share", channel="C2", previous="予約は佐藤さん", text="予約は田中さん")
        card = str(self.show("pending", user="U9", channel="C9"))
        self.assertLess(card.index("佐藤さん"), card.index("田中さん"))
        self.assertEqual(self.store.pending("T1")[0]["targets"], {"C2": "folder-C2", "C3": "folder-C3"})
        self.click(self.button("reject"))
        self.assertEqual(self.store.shared("T1", "C3", "folder-C3")[0]["text"], "予約は佐藤さん")
        self.show("share", channel="C2", user="U2", previous="予約は佐藤さん", action="forget")
        self.assertTrue(self.store.shared("T1", "C3", "folder-C3"))
        self.show("share", channel="C2", previous="予約は佐藤さん", channels="C2")
        self.assertFalse(self.store.shared("T1", "C3", "folder-C3"))
        self.assertTrue(self.store.shared("T1", "C2", "folder-C2"))
        self.show("share", previous="予約は佐藤さん", action="forget")
        self.assertFalse(self.store.shared("T1", "C2", "folder-C2"))

    def test_shared_edits_cannot_republish_personal_settings_or_expand_a_read_item(self):
        self.show("share", text="予約担当")
        self.click(self.button())
        item, = self.store.shared("T1", "C1", "folder-C1")
        read = {"team": "T1", "shared": [[item["id"], item["version"]]]}
        self.personal("preference", text="結論を先に")
        self.client.reset_mock()
        for refs, options in [
                (self.refs, dict(text="結論を先に")),
                (read, dict(text="新しい共有文")),
                (read, dict(previous="予約担当", channels="C1,C2")),
                ({"team": "T1", "shared": [[item["id"], item["version"] - 1]]},
                 dict(previous="予約担当", action="forget"))]:
            with self.subTest(options=options):
                message = self.show("share", thread="1.2", ts="3.4", refs=refs, **options)
                self.assertEqual(message["thread_ts"], "1.2")
                self.assertNotIn("結論を先に", str(message))
                self.assertFalse(self.store.pending("T1"))
                self.assertEqual(self.store.shared("T1", "C1", "folder-C1"), [item])
        self.client.chat_postEphemeral.assert_not_called()

    def test_admin_has_to_approve_own_share_and_only_the_latest_version(self):
        self.blocked.add(("U9", "C2"))
        with self.assertRaises(ValueError):
            self.show("share", user="U9", text="予約担当", channels="C1,C2")
        self.assertFalse(self.store.own("T1", "U9"))
        self.blocked.clear()
        self.show("share", user="U9", channel="C9", text="予約担当", channels="C1,C2", expires="2100-03-31")
        self.assertEqual(self.client.chat_postEphemeral.call_count, 1)
        old = self.button()
        self.show("share", user="U9", channel="C9", previous="予約担当", text="担当は田中さん")
        latest = self.button()
        with self.assertLogs(ui.log, level="WARNING"):
            self.click(old)
        self.click(latest, channel="C1")
        self.click(latest, user="U1")
        self.assertFalse(self.store.shared("T1", "C1", "folder-C1"))
        self.click(latest)
        self.click(latest)
        active, = self.store.shared("T1", "C2", "folder-C2")
        self.assertEqual(active["approver"], "U9")
        self.assertEqual(active["text"], "担当は田中さん")
        self.assertIn("2100-03-31", ui._until(active))
        self.assertFalse(self.store.pending("T1"))

    def test_admin_changes_to_another_owners_share_also_require_approval(self):
        self.show("share", text="提出は金曜")
        self.click(self.button())
        self.show("share", user="U9", previous="提出は金曜", text="提出は木曜", channels="C1,C2")
        self.assertFalse(self.store.shared("T1", "C2", "folder-C2"))
        self.assertEqual(self.store.shared("T1", "C1", "folder-C1")[0]["text"], "提出は金曜")
        self.click(self.button())
        self.assertEqual(self.store.shared("T1", "C2", "folder-C2")[0]["text"], "提出は木曜")
        self.show("share", previous="提出は木曜", action="forget", channels="C2")
        self.assertFalse(self.store.shared("T1", "C2", "folder-C2"))
        self.assertEqual(self.store.shared("T1", "C1", "folder-C1")[0]["owner"], "U1")
        self.show("share", previous="提出は木曜", channels="C1,C2")
        self.show("pending", previous="提出は木曜", action="forget")
        self.assertFalse(self.store.pending("T1"))
        self.assertTrue(self.store.shared("T1", "C1", "folder-C1"))
