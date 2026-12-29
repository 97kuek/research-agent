"""確認案の表示、研究者本人の選択と管理者の承認を分けて検証する。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bot_case import config
from src import controls, profiles, research_memory, review_card, threadstate


class ReviewCardTest(unittest.TestCase):
    key = "_research_review:C1"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = root / "work"
        self.work.mkdir()
        self.agents = self.work / "AGENTS.md"
        self.agents.write_text("既存の原則")
        self.enterContext(patch.object(threadstate, "THREADS_FILE", root / "threads.json"))
        self.enterContext(patch.multiple(config, ALLOWED_USER_IDS={"U1", "U2"}, ADMIN_CHANNEL_ID="C9",
                                         ADMIN_USER_IDS={"U2"}, RUNTIME_DIR=root))
        self.enterContext(patch.object(profiles, "entries", return_value=[
            ("lab", {"profile": "research", "work_dir": self.work})]))
        self.info = {c: dict(id=c, name=n, is_member=True, is_private=False, is_ext_shared=False)
                     for c, n in (("C1", "lab"), ("C9", "admin"))}
        self.client = Mock()
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.info[channel]}
        self.client.chat_postMessage.return_value = {"channel": "C9", "ts": "4.2"}
        self.scope = controls.scope(profiles.from_info(self.info["C1"]))
        self.pending = dict(owner="U1", token="candidate", scope=self.scope, admin="C9",
                            question="探索を続けますか？", lesson="評価条件をそろえる。", reason="公平に比べるため。",
                            fingerprint=research_memory.fingerprint(research_memory.documents(self.work)))
        threadstate.update(self.key, pending=self.pending)

    def show(self, owner="U1"):
        review_card.show(self.client, "C1", "1.1", owner, self.scope)

    def press(self, choice, owner="U1", token="candidate"):
        body = {"channel": {"id": "C1"}, "user": {"id": owner},
                "actions": [{"action_id": "research_review_" + choice, "value": token}]}
        review_card.respond(self.client, body)

    def test_only_owner_can_request_an_anonymized_proposal_once(self):
        self.show("U2")
        self.client.chat_postEphemeral.assert_not_called()
        self.show()
        self.show()
        self.client.chat_postEphemeral.assert_called_once()
        self.assertEqual(self.client.chat_postEphemeral.call_args.kwargs["user"], "U1")
        self.press("share", owner="U2")
        self.press("share", token="previous")
        self.client.chat_postMessage.assert_not_called()
        self.press("share")
        self.press("share")
        self.client.chat_postMessage.assert_called_once()
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(card["channel"], "C9")
        self.assertIn(self.pending["lesson"], str(card))
        self.assertNotIn(self.pending["question"], str(card))
        self.assertNotIn("U1", str(card))
        self.assertEqual(controls.improvements().instructions("C1"), "")
        self.assertEqual(self.agents.read_text(), "既存の原則")

    def test_private_research_keeps_local_choice_when_access_changes(self):
        self.show()
        self.info["C1"]["is_private"] = True
        self.press("share")
        self.client.chat_postMessage.assert_not_called()
        self.press("keep")
        self.press("keep")
        self.assertEqual(self.agents.read_text().count(self.pending["lesson"]), 1)
        self.assertIn("既存の原則", self.agents.read_text())
        self.assertNotIn("pending", threadstate.get(self.key))

    def test_question_only_retries_failed_display_and_never_edits_the_workspace(self):
        threadstate.update(self.key, pending=self.pending | dict(lesson=""))
        self.client.chat_postEphemeral.side_effect = [ConnectionRefusedError(), {"ok": True}]
        with self.assertLogs(review_card.log, "WARNING"):
            self.show()
        self.show()
        self.show()
        self.assertEqual(self.client.chat_postEphemeral.call_count, 2)
        self.assertEqual([b["type"] for b in self.client.chat_postEphemeral.call_args.kwargs["blocks"]], ["section"])
        self.press("keep")
        self.assertEqual(self.agents.read_text(), "既存の原則")

    def test_revision_while_waiting_invalidates_both_choices(self):
        self.show()
        self.agents.write_text("改訂した原則")
        self.press("share")
        self.press("keep")
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(self.agents.read_text(), "改訂した原則")

    def test_uncertain_delivery_preserves_the_original_buttons_without_reposting(self):
        self.client.chat_postEphemeral.side_effect = TimeoutError()
        with self.assertLogs(review_card.log, "WARNING"):
            self.show()
        self.show()
        self.client.chat_postEphemeral.assert_called_once()
        self.press("skip")
        self.press("keep")
        self.assertNotIn("pending", threadstate.get(self.key))
        self.assertEqual(self.agents.read_text(), "既存の原則")
