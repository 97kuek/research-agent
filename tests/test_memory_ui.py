"""Slack に接続せず、本人だけの画面と管理者の確認を通して保存先を調べる。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from slack_sdk.models.views import View

from bot_case import config
from src import memory_ui as ui
from src.memory_store import Store


class MemoryUITest(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())), bytes(32))
        self.client = Mock(spec=["chat_postEphemeral", "views_open", "views_update"])
        self.client.views_open.return_value = {"view": {"id": "V1"}}
        self.client.chat_postEphemeral.return_value = {"ok": True}
        self.blocked = set()

        def access(client, owner, channel):
            if (owner, channel) in self.blocked:
                raise ValueError
            return self.store, "T1", "folder-" + channel

        self.enterContext(patch.multiple(ui.memory, access=access, admins=lambda: {"U9"}, admin_channel=lambda: "C9"))
        self.enterContext(patch.dict(ui._buttons, clear=True))
        self.enterContext(patch.object(config, "SCHEDULE_TIMEZONE", "Asia/Tokyo"))

    def card(self, user="U1"):
        return next(c.kwargs for c in reversed(self.client.chat_postEphemeral.call_args_list)
                    if c.kwargs["user"] == user)

    def button(self, action, user="U1"):
        return next(b for block in self.card(user)["blocks"] for b in block.get("elements", [])
                    if b["action_id"] == "memory_" + action)

    def click(self, button, user="U1", channel="C1"):
        ui.on_action(Mock(), {"user": {"id": user}, "channel": {"id": channel}, "team": {"id": "T1"},
                              "trigger_id": "trigger", "actions": [button]}, self.client)

    def modal(self, action, user="U1", channel="C1"):
        self.click(self.button(action, user), user, channel)
        modal = self.client.views_update.call_args.kwargs["view"]
        View(**modal).to_dict()
        return modal

    def submit(self, modal, text, user="U1", **fields):
        values = {"text": {"text": {"value": text}}, **{key: {key: value} for key, value in fields.items()}}
        ui.on_submit(Mock(), {"user": {"id": user}, "team": {"id": "T1"},
                              "view": {**modal, "state": {"values": values}}}, self.client)

    def test_private_search_shows_only_the_speakers_matching_notes_across_pages(self):
        self.store.save("T1", "U1", "note", "ゼミは水曜")
        self.store.save("T1", "U2", "note", "先輩は田中さん")
        for i in range(ui._PAGE + 1):
            self.store.save("T1", "U1", "note", f"先輩の発表 {i}")
        ui.show(self.client, "U1", "C1", query="先輩")
        self.assertEqual(str(self.card()).count("先輩の発表"), ui._PAGE)
        self.click(self.button("page"))
        self.assertEqual(str(self.card()).count("先輩の発表"), 1)
        self.assertNotIn("水曜", str(self.client.chat_postEphemeral.call_args_list))
        self.assertNotIn("田中", str(self.client.chat_postEphemeral.call_args_list))

    def test_modal_is_owner_only_and_old_buttons_cannot_delete_an_edited_note(self):
        ui.show(self.client, "U1", "C1", thread="1.2", ts="1.2")
        self.assertIsNone(self.card()["thread_ts"])
        modal = self.modal("note")
        secret = "私の先輩は佐藤さん <@U2>"
        self.submit(modal, secret, user="U9")
        self.assertEqual(self.store.own("T1", "U9"), [])
        self.submit(modal, secret)
        self.submit(modal, "再送")
        ui.show(self.client, "U1", "C1")
        old = self.button("forget")
        self.assertNotIn(secret, str(old))
        self.assertIn(secret, str(self.modal("markdown")))
        self.submit(self.modal("edit"), "変更後")
        with self.assertLogs(ui.log, level="WARNING"):
            self.click(old)
        self.assertEqual([i["text"] for i in self.store.own("T1", "U1")], ["変更後"])
        ui.show(self.client, "U9", "C1")
        self.assertNotIn("変更後", str(self.card("U9")))
        ui.show(self.client, "U1", "C1")
        self.click(self.button("forget"))
        self.assertEqual(self.store.own("T1", "U1"), [])

    def test_shared_destinations_and_source_are_checked_again_before_approval(self):
        ui.show(self.client, "U1", "C1", kind="share", text="機器の予約担当")
        self.submit(self.modal("edit"), "予約は佐藤さん", channels={"selected_conversations": ["C2", "C3"]})
        self.assertFalse(self.store.shared("T1", "C2", "folder-C2"))
        self.assertEqual(self.card("U9")["channel"], "C9")
        self.blocked.add(("U9", "C1"))
        with self.assertLogs(ui.log, level="WARNING"):
            self.click(self.button("approve", "U9"), "U9", "C9")
        self.assertFalse(self.store.shared("T1", "C2", "folder-C2"))
        self.blocked.clear()
        ui.show(self.client, "U9", "C9")
        self.click(self.button("approve", "U9"), "U9", "C9")
        ui.show(self.client, "U2", "C2")
        self.assertIn("予約は佐藤さん", str(self.card("U2")))
        self.assertNotIn("C3", str(self.card("U2")))
        self.assertNotIn("memory_forget", str(self.card("U2")))
        ui.show(self.client, "U1", "C2")
        self.submit(self.modal("edit", channel="C2"), "予約は田中さん", channels={"selected_conversations": ["C2"]})
        before = str(self.card("U9"))
        self.assertLess(before.index("佐藤さん"), before.index("田中さん"))
        self.click(self.button("reject", "U9"), "U9", "C9")
        self.assertTrue(self.store.shared("T1", "C3", "folder-C3"))
        ui.show(self.client, "U1", "C2")
        self.click(self.button("forget"), channel="C2")
        self.assertFalse(self.store.shared("T1", "C3", "folder-C3"))

    def test_admin_confirms_share_once_and_inaccessible_target_prevents_all_writes(self):
        channels = {"selected_conversations": ["C1", "C2"]}
        ui.show(self.client, "U9", "C1")
        modal = self.modal("shared", "U9")
        self.blocked.add(("U9", "C2"))
        with self.assertLogs(ui.log, level="WARNING"):
            self.submit(modal, "予約担当", "U9", channels=channels)
        self.assertFalse(self.store.own("T1", "U9"))
        self.blocked.clear()
        ui.show(self.client, "U9", "C1")
        self.submit(self.modal("shared", "U9"), "予約担当", "U9", channels=channels,
                    expires={"selected_date": "2100-03-31"})
        active, = self.store.shared("T1", "C2", "folder-C2")
        self.assertEqual(ui._date(active["expires"]), "2100-03-31")
        self.assertEqual(active["approver"], "U9")
        self.assertFalse(self.store.pending("T1"))

    def test_personal_suggestion_surfaces_once_and_preference_scope_requires_selection(self):
        self.store.save("T1", "U1", "preference", "比較は表", targets={"C1": "folder-C1"}, suggested=True)
        for actor in ["U2", "U1", "U1"]:
            ui.suggest(self.client, actor, "C1")
        self.assertEqual(self.client.chat_postEphemeral.call_count, 1)
        self.submit(self.modal("edit"), "比較は表", scope={"selected_option": {"value": "all"}})
        ui.show(self.client, "U1", "C2")
        self.assertIn("全研究", str(self.card()))
        ui.show(self.client, "U1", "C1", kind="nickname", text="ユウ")
        button = self.button("save")
        self.click(button, channel="C2")
        self.click(button)
        self.assertEqual(self.store.own("T1", "U1")[-1]["targets"], {"C1": "folder-C1"})
        ui.show(self.client, "U1", "C1", kind="nickname", text="ミナ")
        self.click(self.button("save"))
        self.assertEqual(self.store.own("T1", "U1")[-1]["text"], "ミナ")
