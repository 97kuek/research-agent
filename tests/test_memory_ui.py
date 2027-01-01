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

        def access(client, owner, channel, *others, require=None):
            if any((user, channel) in self.blocked for user in (owner, *others)):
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
        return json.loads(context.read(self.client, scope="personal", offset=offset))

    def test_personal_notes_follow_owner_and_preserve_channel_exceptions(self):
        note = self.personal("personal", text="短く話して", section="話し方", use="style", basis="stated")
        self.assertEqual((note["audience"], note["use"]), ("all", "style"))
        self.personal("personal", text="この研究では丁寧に", audience="here", use="style",
                      section="話し方", basis="stated", expires="2100-03-31")
        self.personal("personal", previous="短く話して", text="一文で答えて", basis="stated")
        items = self.settings()["items"]
        self.assertEqual([(i["text"], i["audience"]) for i in items],
                         [("一文で答えて", "all"), ("この研究では丁寧に", "here")])
        self.assertEqual(self.settings(channel="C2")["items"], [items[0]])
        self.assertFalse(self.settings(user="U9")["items"])
        self.assertEqual(items[1]["expires_on"], "2100-03-31")
        self.personal("personal", previous="この研究では丁寧に", expires="none")
        self.assertFalse(self.settings()["items"][1]["expires_on"])
        self.personal("personal", previous="一文で答えて", action="forget", basis="stated")
        self.assertFalse(self.settings(channel="C2")["items"])
        ui.memory.check(self.client, "U1", "C1", "folder-C1", self.refs)
        self.assertNotIn("一文で答えて", str(self.refs))
        self.assertFalse(self.client.method_calls)

    def test_ambiguous_or_stale_requests_leave_settings_unchanged(self):
        self.personal("personal", text="表で比較", basis="stated")
        self.personal("personal", text="表で比較", audience="here", basis="stated")
        original = self.store.personal("T1", "U1")
        self.assertEqual(len(original), 2)
        for options in [dict(previous="表で比較", action="forget"),
                        dict(previous="表で", text="文章で"),
                        dict(target="old-folder", text="ユウ"),
                        dict(refs={"team": "T2"}, text="ユウ"),
                        dict(text="ユウ", expires="2000-01-01"),
                        dict(text="文章で", refs={"team": "T1", "shared": [["id", 1]]})]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.personal("personal", basis="stated", **options)
        self.assertEqual(self.store.personal("T1", "U1"), original)
        self.personal("personal", previous="表で比較", action="forget", audience="here", basis="stated")
        with self.assertRaises(ValueError):
            self.personal("personal", previous="表で比較", action="forget", audience="here", basis="stated")
        remaining, = self.store.personal("T1", "U1")
        self.assertEqual(remaining["targets"], {})
        self.personal("personal", text="表で比較", section="返信", use="style", basis="stated")
        edit = dict(previous="表で比較", text="比較は表で", basis="stated", audience="all")
        with self.assertRaises(ValueError):
            self.personal("personal", **edit)
        self.personal("personal", **edit, section="返信", use="style")
        self.assertEqual({row["use"]: row["text"] for row in self.store.personal("T1", "U1")},
                         {"style": "比較は表で", "context": "表で比較"})
        self.personal("personal", previous="比較は表で", text="表で比較", basis="stated")
        forget = dict(previous="表で比較", action="forget", audience="all", basis="stated")
        with self.assertRaises(ValueError):
            self.personal("personal", **forget)
        self.personal("personal", **forget, use="style")
        with self.assertRaises(ValueError):
            self.personal("personal", **forget, use="style")
        self.assertEqual(self.store.personal("T1", "U1"), [remaining])

    def test_stated_correction_wins_over_inference_and_stale_updates(self):
        self.personal("personal", text="比較は表を好む", section="説明の好み", use="style", basis="inferred")
        context = ui.memory.Context("C1", "U1", "folder-C1", interactive=True, refs=self.refs)
        context.read(self.client, scope="personal")
        stale = deepcopy(self.refs)
        self.personal("personal", previous="比較は表を好む", text="表は実験の比較だけ", basis="stated")
        with self.assertRaises(ValueError):
            self.personal("personal", previous="表は実験の比較だけ", text="いつでも表", basis="inferred")
        with self.assertRaises(ValueError):
            self.personal("personal", previous="表は実験の比較だけ", action="forget", basis="stated", refs=stale)
        self.personal("personal", text="結論を先に", basis="inferred", refs=stale)
        with self.assertRaises(PermissionError):
            ui.memory.check(self.client, "U1", "C1", "folder-C1", stale)
        ui.memory.check(self.client, "U1", "C1", "folder-C1", self.refs)

    def test_confirming_an_inference_keeps_one_current_version(self):
        for basis in ("inferred", "stated", "inferred"):
            self.personal("personal", section="説明", use="style", basis=basis, text="先に結論を書く")
        item, = self.settings()["items"]
        self.assertEqual(item["basis"], "stated")
        with self.assertRaises(ValueError):
            self.personal("personal", previous=item["text"], action="forget", basis="inferred")
        with self.assertRaises(ValueError):
            self.personal("personal", basis="inferred", text="password: dummy")
        self.assertIn("認証情報", self.show("share", text="password: dummy")["text"])
        self.assertFalse(self.store.pending("T1"))
        self.client.chat_postEphemeral.assert_not_called()
        ui.memory.check(self.client, "U1", "C1", "folder-C1", self.refs)

    def test_read_settings_keeps_text_intact_across_pages_and_only_returns_public_fields(self):
        entries = [f"{i}. <@U9> " + "例" * 980 for i in range(13)]
        for text in entries:
            self.personal("personal", text=text, basis="stated")
        first = self.settings()
        last = self.settings(offset=first["next_offset"])
        self.assertNotIn("next_offset", last)
        items = first["items"] + last["items"]
        self.assertEqual([item["text"] for item in items], entries)
        for item in items:
            self.assertEqual(set(item), {"text", "section", "use", "updated_at", "expires_on", "audience", "basis"})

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
        self.client.reset_mock()
        self.show("share", previous=item["text"], text=item["text"], refs=read)
        self.assertFalse(self.store.pending("T1"))
        self.assertEqual(self.store.shared("T1", "C1", "folder-C1"), [item])
        self.client.chat_postEphemeral.assert_not_called()
        self.personal("personal", text="結論を先に", basis="stated")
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
        self.assertFalse(self.store.pending("T1"))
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
