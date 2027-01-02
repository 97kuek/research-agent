"""確認案の表示、研究者本人の選択と管理者の承認を分けて検証する。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bot_case import config
from src import controls, memory, memory_store, pending_actions, profiles, research_memory, review_card, threadstate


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
        self.addCleanup(self.client.chat_postEphemeral.assert_not_called)
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.info[channel]}
        self.client.chat_postMessage.return_value = {"channel": "C1", "ts": "2.1"}
        self.scope = controls.scope(profiles.from_info(self.info["C1"]))
        self.pending = dict(owner="U1", token="candidate", scope=self.scope, admin="C9",
                            question="探索を続けますか？", lesson="評価条件をそろえる。", reason="公平に比べるため。",
                            fingerprint=research_memory.fingerprint(research_memory.documents(self.work)))
        threadstate.update(self.key, pending=self.pending)

    def show(self, owner="U1"):
        review_card.show(self.client, "C1", "1.1", owner, self.scope)

    def press(self, choice, owner="U1", token="candidate", reply=None, *, ts="2.1", thread="1.1"):
        body = {"channel": {"id": "C1"}, "user": {"id": owner},
                "message": {"ts": ts, "thread_ts": thread},
                "actions": [{"action_id": "research_review_" + choice, "value": token}]}
        review_card.respond(self.client, body, reply)

    def test_temporary_channel_check_failure_preserves_lesson_buttons(self):
        self.show()
        self.client.chat_postMessage.reset_mock()
        reply = Mock()
        with (patch.object(self.client, "conversations_info", side_effect=TimeoutError()),
              self.assertLogs("src", "WARNING")):
            self.press("keep", reply=reply)
        self.assertEqual(self.agents.read_text(), "既存の原則")
        reply.assert_not_called()
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((notice["channel"], notice["thread_ts"]), ("C1", "1.1"))
        self.press("keep", reply=reply)
        self.assertIn(self.pending["lesson"], self.agents.read_text())
        remaining = reply.call_args.kwargs
        self.assertEqual(remaining["response_type"], "in_channel")
        self.assertTrue(remaining["replace_original"])
        self.assertEqual(remaining["text"], self.pending["question"])
        self.assertNotIn(self.pending["lesson"], str(remaining))
        question = review_card.question_for(threadstate.get("C1:1.1"), "U2", "3.1")
        self.assertEqual(question["question"], self.pending["question"])
        self.assertNotIn("lesson", question)

    def test_only_owner_can_request_an_anonymized_proposal_once(self):
        threadstate.update(self.key, pending=self.pending | dict(action="add", before="", shareable=True))
        self.show("U2")
        self.client.chat_postMessage.assert_not_called()
        self.show()
        self.show()
        self.client.chat_postMessage.assert_called_once()
        shown = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((shown["channel"], shown["thread_ts"]), ("C1", "1.1"))
        self.assertFalse(shown["mrkdwn"])
        self.assertNotIn("user", shown)
        buttons, divider, question = shown["blocks"][-3:]
        self.assertEqual((buttons["type"], divider["type"]), ("actions", "divider"))
        self.assertIn("スレッドで回答）\n" + self.pending["question"], question["text"]["text"])
        self.assertIn("チャンネルID", shown["text"])
        self.client.chat_postMessage.reset_mock()
        self.client.chat_postMessage.return_value = {"channel": "C9", "ts": "4.2"}
        self.press("share", owner="U2")
        self.press("share", token="previous")
        self.press("share", ts="2.2")
        self.press("share", thread="1.2")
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
        for call in self.client.chat_postMessage.call_args_list:
            self.assertEqual((call.kwargs["channel"], call.kwargs["thread_ts"]), ("C1", "1.1"))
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
            card = self.client.chat_postMessage.call_args.kwargs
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
            agreed = current["AGENTS.md"].split("## その他")[0].strip().splitlines()
            self.assertEqual([line for line in agreed if line], ["## 合意した教訓"] + (["- " + after] if after else []))
            self.assertNotIn(proposal["question"], current["AGENTS.md"])
            self.assertTrue(current["AGENTS.md"].endswith("\r\n## その他\r\n- 手書き"))
            self.assertNotIn("\n", current["AGENTS.md"].replace("\r\n", ""))
        self.assertEqual([c.kwargs["channel"] for c in self.client.chat_postMessage.call_args_list], ["C1"] * 3)

    def test_edit_only_unambiguous_single_lines_in_the_agreed_section(self):
        original = ("~~~~markdown\n## 合意した教訓\n- 例\n~~~\n- 例の続き\n~~~~\n"
                    "## 合意した教訓\n- 変更前\n```\n- コード例\n```\n- 補足あり\n追記\n"
                    "- 親\n\n  - 子\n- 重複\n- 重複\n<!--\n- 下書き\n- 例文\n-->\n- 維持\n\n"
                    "別の原則\n---\n\n- 別の節\n### 注記\n- 変更前\n- 対象外\n"
                    f"## 夜間の棚卸し\n{research_memory.START}\n## 合意した教訓\n- 未評価\n{research_memory.END}")
        self.agents.write_text(original)
        docs = research_memory.documents(self.work)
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
        self.client.chat_postMessage.side_effect = [ConnectionRefusedError(), self.client.chat_postMessage.return_value]
        with self.assertLogs(review_card.log, "WARNING"):
            self.show()
        self.assertNotIn("review_question", threadstate.get("C1:1.1"))
        self.show()
        self.show()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        shown = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((shown["channel"], shown["thread_ts"]), ("C1", "1.1"))
        self.assertEqual([b["type"] for b in shown["blocks"]], ["section"])
        self.assertEqual(threadstate.get("C1:1.1")["review_question"]["ts"], "2.1")
        self.press("keep")
        self.assertEqual(self.agents.read_text(), "既存の原則")

        # 手書きの教訓に連絡先があれば、方針の相談だけをスレッドに残す。
        self.client.chat_postMessage.reset_mock(side_effect=True)
        threadstate.update(self.key, pending=self.pending | dict(action="edit", before="連絡先 lab@example.org"))
        self.show()
        self.client.chat_postMessage.assert_called_once()
        shown = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(shown["text"], self.pending["question"])
        self.assertNotIn("lab@example.org", str(shown))
        self.assertNotIn("pending", threadstate.get(self.key))

    def test_revision_while_waiting_invalidates_both_choices(self):
        self.show()
        self.client.chat_postMessage.reset_mock()
        self.agents.write_text("改訂した原則")
        self.press("share")
        self.press("keep")
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(self.agents.read_text(), "改訂した原則")

    def test_shared_memory_must_still_be_available_at_display_and_approval(self):
        store = memory_store.Store(config.RUNTIME_DIR / "memory")
        self.enterContext(patch.multiple(memory, _store=store, _team="T1"))
        request = store.save("T1", "U1", "shared", "機器ごとに比較", targets={"C1": self.scope})
        item = store.decide("T1", "U2", request["id"], request["version"], True)
        refs = {"team": "T1", "shared": [[item["id"], item["version"]]]}
        threadstate.update(self.key, pending=self.pending | dict(memory=refs, action="add", shareable=True))

        self.client.conversations_members.return_value = {"members": ["U2"]}
        self.show()
        self.client.chat_postMessage.assert_not_called()
        self.client.conversations_members.return_value = {"members": ["U1"]}
        self.show()
        self.assertEqual(threadstate.get(self.key)["pending"]["choices"], ["keep", "skip"])
        self.press("share")
        self.client.chat_postMessage.assert_called_once()

        def pending(owner):
            profile = profiles.from_info(self.info["C1"])
            return json.loads(pending_actions.read(self.client, "C1", owner, self.scope, profile,
                                                   scope_for=lambda _: self.scope))["items"]

        link = "https://lab.slack.com/archives/C1/p21"
        self.client.chat_getPermalink.return_value = {"permalink": link}
        self.assertEqual(pending("U2"), [])
        card, = pending("U1")
        self.assertEqual(card["url"], link)
        store.delete("T1", "U1", item["id"], item["version"], shared=True)
        self.assertEqual(pending("U1"), [])
        self.client.chat_getPermalink.assert_called_once_with(channel="C1", message_ts="2.1")
        reply = Mock()
        self.press("keep", reply=reply)
        self.assertIn("反映していません", reply.call_args.kwargs["text"])
        self.assertEqual(self.agents.read_text(), "既存の原則")

    def test_replacement_during_post_ends_the_old_choice_even_if_slack_is_unavailable(self):
        def replace(**kwargs):
            threadstate.update(self.key, pending=dict(self.pending, token="new"))
            return {"ts": "2.1"}

        self.client.chat_postMessage.side_effect = replace
        self.client.chat_update.side_effect = TimeoutError()
        with self.assertLogs(review_card.log, "WARNING"):
            self.show()
        self.client.chat_update.assert_called_once()
        reply = Mock()
        self.press("keep", reply=reply)
        self.assertIn("受付は終了", reply.call_args.kwargs["text"])
        self.assertEqual(threadstate.get(self.key)["pending"]["token"], "new")
        self.assertEqual(self.agents.read_text(), "既存の原則")

    def test_uncertain_delivery_preserves_the_original_buttons_without_reposting(self):
        self.client.chat_postMessage.side_effect = TimeoutError()
        with self.assertLogs(review_card.log, "WARNING"):
            self.show()
        self.show()
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn("review_question", threadstate.get("C1:1.1"))
        self.press("skip")
        self.press("keep")
        self.assertNotIn("pending", threadstate.get(self.key))
        self.assertEqual(self.agents.read_text(), "既存の原則")
