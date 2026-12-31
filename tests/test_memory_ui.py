"""本人への返信と、共有時だけ管理者に届く承認ボタンを Slack 接続なしで確かめる。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bot_case import config
from src import memory_ui as ui
from src.memory_store import Store


class MemoryUITest(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())), bytes(32))
        self.client = Mock(spec=["chat_postEphemeral"])
        self.blocked = set()

        def access(client, owner, channel):
            if (owner, channel) in self.blocked:
                raise ValueError
            return self.store, "T1", "folder-" + channel

        self.enterContext(patch.multiple(ui.memory, access=access, enabled=lambda: True,
                                         admins=lambda: {"U9"}, admin_channel=lambda: "C9"))
        self.enterContext(patch.dict(ui._buttons, clear=True))
        self.enterContext(patch.object(config, "SCHEDULE_TIMEZONE", "Asia/Tokyo"))

    def show(self, kind, user="U1", channel="C1", **options):
        ui.show(self.client, user, channel, kind=kind, **options)
        return next(c.kwargs for c in reversed(self.client.chat_postEphemeral.call_args_list)
                    if c.kwargs["user"] == user)

    def button(self, action="approve"):
        card = next(c.kwargs for c in reversed(self.client.chat_postEphemeral.call_args_list)
                    if c.kwargs["user"] == "U9" and c.kwargs["channel"] == "C9")
        buttons = {b["action_id"]: b for block in card["blocks"] for b in block.get("elements", [])}
        self.assertEqual(set(buttons), {"memory_approve", "memory_reject"})
        return buttons["memory_" + action]

    def click(self, button, user="U9", channel="C9"):
        ui.on_action(Mock(), {"user": {"id": user}, "channel": {"id": channel}, "team": {"id": "T1"},
                              "actions": [button]}, self.client)

    def test_only_owner_sees_personal_settings_and_updates_them_in_conversation(self):
        card = self.show("nickname", text="アオさん", thread="1.2", ts="1.2", audience="here")
        self.assertIsNone(card["thread_ts"])
        self.show("nickname", text="ユウさん", expires="2100-03-31")
        self.show("preference", text="比較は表", audience="all", expires="2100-03-31")
        self.show("preference", previous="比較は表", text="比較は箇条書き")
        card = self.show("personal", thread="1.2", ts="1.3")
        self.assertEqual(card["thread_ts"], "1.2")
        self.assertNotIn("アオさん", card["text"])
        self.assertIn("ユウさん", card["text"])
        self.assertIn("比較は箇条書き", card["text"])
        self.assertNotIn("比較は表", card["text"])
        self.assertEqual(card["text"].count("2100-03-31"), 2)
        self.assertNotIn("比較は箇条書き", self.show("personal", user="U9")["text"])
        other = self.show("personal", channel="C2")["text"]
        self.assertNotIn("ユウさん", other)
        self.assertIn("全研究", other)
        self.show("preference", previous="比較は箇条書き", audience="here", expires="none")
        self.assertNotIn("比較は箇条書き", self.show("personal", channel="C2")["text"])
        self.assertEqual(self.store.own("T1", "U1")[-1]["expires"], 0)
        self.show("preference", previous="比較は箇条書き", action="forget")
        self.show("nickname", action="forget")
        self.assertEqual(self.store.own("T1", "U1"), [])
        self.assertNotIn("button", str(self.client.chat_postEphemeral.call_args_list))

    def test_ambiguous_or_stale_requests_leave_settings_unchanged(self):
        self.show("preference", text="表で比較", audience="all")
        self.show("preference", text="表で比較")
        original = self.store.own("T1", "U1")
        self.assertEqual(len(original), 2)
        self.assertIn("？", self.show("preference", previous="表で比較", action="forget")["text"])
        self.show("preference", previous="表で", text="文章で")
        self.show("nickname", target="old-folder", text="ユウ")
        self.show("nickname", text="ユウ", expires="2000-01-01")
        self.assertEqual(self.store.own("T1", "U1"), original)
        self.show("preference", previous="表で比較", action="forget", audience="here")
        self.show("preference", previous="表で比較", action="forget", audience="here")
        remaining, = self.store.own("T1", "U1")
        self.assertEqual(remaining["targets"], {})

    def test_overview_repeats_scope_and_keeps_long_preferences_intact(self):
        entries = [f"{i}. <@U9> " + "例" * 980 for i in range(4)]
        for text in entries:
            self.show("preference", text=text, audience="all")
        self.client.chat_postEphemeral.reset_mock()
        self.show("overview")
        pages = [call.kwargs for call in self.client.chat_postEphemeral.call_args_list]
        self.assertGreater(len(pages), 1)
        for page in pages:
            self.assertLessEqual(len(page["text"]), 3000)
            self.assertIn("全研究", page["text"])
            self.assertNotIn("button", str(page["blocks"]))
            for block in page["blocks"]:
                if "<@U9>" in str(block):
                    self.assertEqual(block["text"]["type"], "plain_text")
        for text in entries:
            self.assertEqual(sum(text in page["text"] for page in pages), 1)

    def test_shared_destinations_and_source_are_checked_again_before_approval(self):
        card = self.show("share", text="予約は佐藤さん", channels="C2,C3")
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
        self.assertNotIn("予約は佐藤さん", str(self.show("personal")))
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
