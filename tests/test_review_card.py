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
        self.enterContext(patch.object(threadstate, "THREADS_FILE", root / "threads.sqlite3"))
        self.enterContext(patch.multiple(config, ALLOWED_USER_IDS={"U1", "U2"}, ADMIN_CHANNEL_ID="C9",
                                         ADMIN_USER_IDS={"U2"}, RUNTIME_DIR=root))
        self.enterContext(patch.object(profiles, "entries", return_value=[
            ("lab", {"profile": "research", "work_dir": self.work})]))
        self.info = {c: dict(id=c, name=n, is_member=True, is_private=False, is_ext_shared=False)
                     for c, n in (("C1", "lab"), ("C9", "admin"))}
        self.client = Mock()
        self.client.chat_postEphemeral.return_value = {"ok": True, "message_ts": "2.1"}
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.info[channel]}
        self.client.chat_postMessage.return_value = {"channel": "C9", "ts": "4.2"}
        self.scope = controls.scope(profiles.from_info(self.info["C1"]))
        self.pending = dict(owner="U1", token="candidate", scope=self.scope, admin="C9",
                            question="探索を続けますか？", lesson="評価条件をそろえる。", reason="公平に比べるため。",
                            fingerprint=research_memory.fingerprint(research_memory.documents(self.work)))
        threadstate.update(self.key, pending=self.pending)

    def show(self, owner="U1"):
        review_card.show(self.client, "C1", "1.1", owner, self.scope)

    def press(self, choice, owner="U1", token="candidate", reply=None):
        body = {"channel": {"id": "C1"}, "user": {"id": owner},
                "actions": [{"action_id": "research_review_" + choice, "value": token}]}
        review_card.respond(self.client, body, reply)

    def test_temporary_channel_check_failure_preserves_lesson_buttons(self):
        self.show()
        reply = Mock()
        with (patch.object(self.client, "conversations_info", side_effect=TimeoutError()),
              self.assertLogs("src", "WARNING")):
            self.press("keep", reply=reply)
        self.assertEqual(self.agents.read_text(), "既存の原則")
        self.assertFalse(any(c.kwargs.get("replace_original") for c in reply.call_args_list))
        self.press("keep", reply=reply)
        self.assertIn(self.pending["lesson"], self.agents.read_text())
        remaining = reply.call_args.kwargs
        self.assertEqual(remaining["response_type"], "ephemeral")
        self.assertTrue(remaining["replace_original"])
        self.assertEqual(remaining["text"], self.pending["question"])
        self.assertNotIn(self.pending["lesson"], str(remaining))
        question = review_card.question_for(threadstate.get("C1:1.1"), "U1", "3.1")
        self.assertEqual(question["question"], self.pending["question"])
        self.assertNotIn("lesson", question)

    def test_only_owner_can_request_an_anonymized_proposal_once(self):
        threadstate.update(self.key, pending=self.pending | dict(action="add", before="", shareable=True))
        self.show("U2")
        self.client.chat_postEphemeral.assert_not_called()
        self.show()
        self.show()
        self.client.chat_postEphemeral.assert_called_once()
        shown = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual(shown["user"], "U1")
        buttons, divider, question = shown["blocks"][-3:]
        self.assertEqual((buttons["type"], divider["type"]), ("actions", "divider"))
        self.assertIn("スレッドで回答）\n" + self.pending["question"], question["text"]["text"])
        self.assertIn("チャンネルID", shown["text"])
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
        threadstate.update(self.key, pending=self.pending | dict(question=""))
        self.show()
        self.assertIn("share", threadstate.get(self.key)["pending"]["choices"])  # 旧カード
        self.info["C1"]["is_private"] = True
        self.press("share")
        self.client.chat_postMessage.assert_not_called()
        reply = Mock()
        self.press("keep", reply=reply)
        reply.assert_called_once_with(delete_original=True)
        self.press("keep")
        self.assertEqual(self.agents.read_text().count(self.pending["lesson"]), 1)
        self.assertIn("既存の原則", self.agents.read_text())
        self.assertNotIn("pending", threadstate.get(self.key))

    def test_local_add_edit_and_delete_need_the_owner_and_show_the_exact_change(self):
        first = "標本数を書く。"
        second = "群ごとの標本数を書く。"
        self.agents.write_bytes("## 合意した教訓\r\n\r\n## その他\r\n- 手書き".encode())
        for action, before, after, label in (("add", "", first, "追加"), ("edit", first, second, "変更"),
                                             ("delete", second, "", "削除")):
            docs = research_memory.documents(self.work)
            proposal = self.pending | dict(action=action, before=before, lesson=after, token=action,
                                           shareable=action != "add", fingerprint=research_memory.fingerprint(docs))
            if action == "edit":
                proposal["subject"] = "報告方法"
            threadstate.update(self.key, pending=proposal)
            self.show()
            card = self.client.chat_postEphemeral.call_args.kwargs
            for text in (label, before, after, proposal["reason"]):
                self.assertIn(text, card["text"])
            if action == "edit":
                *change, buttons, divider, question = card["blocks"]
                self.assertEqual([b["text"]["text"] for b in change[1:]],
                                 ["これまで\n" + before, "これから\n" + after, "理由\n" + proposal["reason"]])
                self.assertEqual(buttons["elements"][0]["text"]["text"], "報告方法を変更")
                self.assertEqual(divider["type"], "divider")
                self.assertIn(proposal["question"], question["text"]["text"])
            self.assertEqual(threadstate.get(self.key)["pending"]["choices"], ["keep", "skip"])
            self.press("share", token=action)
            self.press("keep", owner="U2", token=action)
            self.press("skip", owner="U2", token=action)
            self.assertEqual(research_memory.documents(self.work), docs)
            self.press("keep", token=action)
            current = research_memory.documents(self.work)
            self.assertEqual(research_memory.lessons(current), {"L1": after} if after else {})
            self.assertNotIn(proposal["question"], current["AGENTS.md"])
            self.assertTrue(current["AGENTS.md"].endswith("\r\n## その他\r\n- 手書き"))
            self.assertNotIn("\n", current["AGENTS.md"].replace("\r\n", ""))
        self.client.chat_postMessage.assert_not_called()

    def test_edit_only_unambiguous_single_lines_in_the_agreed_section(self):
        original = ("~~~~markdown\n## 合意した教訓\n- 例\n~~~\n- 例の続き\n~~~~\n"
                    "## 合意した教訓\n- 変更前\n```\n- コード例\n```\n- 補足あり\n追記\n"
                    "- 親\n\n  - 子\n- 重複\n- 重複\n<!--\n- 下書き\n- 例文\n-->\n- 維持\n\n"
                    "別の原則\n---\n\n- 別の節\n### 注記\n- 変更前\n- 対象外\n"
                    f"## 夜間の棚卸し\n{research_memory.START}\n## 合意した教訓\n- 未評価\n{research_memory.END}")
        self.agents.write_text(original)
        docs = research_memory.documents(self.work)
        self.assertEqual(research_memory.lessons(docs), {"L1": "変更前", "L2": "維持"})
        expected = research_memory.fingerprint(docs)
        for before in ("例", "例の続き", "コード例", "補足あり", "親", "子", "重複", "下書き", "別の節", "対象外", "未評価", "変更"):
            with self.assertRaises(ValueError):
                research_memory.apply_lesson(self.work, expected, "delete", before, "")
        with self.assertRaises(ValueError):
            research_memory.apply_lesson(self.work, expected, "edit", "変更前", "変更後\n- 別の教訓")
        research_memory.apply_lesson(self.work, expected, "edit", "変更前", "変更後")
        with self.assertRaises(ValueError):
            research_memory.apply_lesson(self.work, expected, "delete", "維持", "")
        self.assertEqual(self.agents.read_text(), original.replace("変更前", "変更後", 1))

    def test_question_only_retries_failed_display_and_never_edits_the_workspace(self):
        threadstate.update(self.key, pending=self.pending | dict(lesson=""))
        self.client.chat_postEphemeral.side_effect = [ConnectionRefusedError(), {"ok": True, "message_ts": "2.1"}]
        with self.assertLogs(review_card.log, "WARNING"):
            self.show()
        self.assertNotIn("review_questions", threadstate.get("C1:1.1"))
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
        self.assertNotIn("review_questions", threadstate.get("C1:1.1"))
        self.press("skip")
        self.press("keep")
        self.assertNotIn("pending", threadstate.get(self.key))
        self.assertEqual(self.agents.read_text(), "既存の原則")
