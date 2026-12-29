"""改善案の管理者レビュー。外部接続は使わず Slack のカードと SQLite を照合する。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from src.improvements import Improvements, validate_improvement

RULE = "比較するときは条件の違いを先に書く。"


class ImprovementTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "runtime", "improvements.sqlite")
        self.admins = {"U1", "U2"}
        self.manager = Improvements(self.path, "C9", self.admins)
        self.client = Mock()
        self.info = {c: {"id": c, "is_member": True, "is_private": False, "is_ext_shared": False}
                     for c in ("C3", "C4", "C7", "C9")}
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.info[channel]}
        self.client.chat_postMessage.side_effect = lambda **_: {"ts": str(self.client.chat_postMessage.call_count)}

    def propose(self, channel="C3", instruction=RULE, reason="比較の前提が分かりづらい。", kind="instruction"):
        return self.manager.propose(self.client, channel=channel, thread="77.8", owner="U42",
                                    reason=reason, instruction=instruction, kind=kind)

    def click(self, choice, *, index=1, user="U1", channel="C9", ts=None, value=None):
        card = self.client.chat_postMessage.call_args_list[index - 1].kwargs
        value = value or card["blocks"][1]["elements"][0]["value"]
        self.manager.respond(self.client, {
            "user": {"id": user}, "channel": {"id": channel}, "message": {"ts": ts or str(index)},
            "actions": [{"action_id": f"improvement_{choice}", "value": value}],
        })

    def test_only_sanitized_text_and_source_id_reach_admin_channel(self):
        self.assertEqual(self.propose(), "")
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(card["channel"], "C9")
        self.assertNotIn("thread_ts", card)
        self.assertNotIn("77.8", str(card))
        self.assertNotIn("U42", str(card))
        section, actions = card["blocks"]
        self.assertEqual(section["text"]["type"], "plain_text")
        for value in (RULE, "比較の前提が分かりづらい。", "C3"):
            self.assertIn(value, section["text"]["text"])
        self.assertEqual([b["action_id"] for b in actions["elements"]],
                         ["improvement_source", "improvement_all", "improvement_reject"])
        self.assertRegex(actions["elements"][0]["value"], r"^[0-9a-f]{32}$")
        self.assertEqual(self.manager.instructions("C3"), "")

    def test_both_kinds_check_access_before_reserving_or_posting(self):
        for channel, change in (("C3", {"is_private": True}), ("C3", {"is_ext_shared": True}),
                                ("C9", {"is_ext_shared": True}), ("C3", {"is_member": False}),
                                ("C9", {"is_archived": True}), ("C3", {"is_private": None}),
                                ("C9", {"is_ext_shared": None}), ("C3", {"id": "C4"})):
            with self.subTest(channel=channel, change=change), patch.dict(self.info[channel], change):
                for kind in ("instruction", "code"):
                    self.assertIn("共有できません", self.propose(kind=kind))
        self.client.chat_postMessage.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_unknown_visibility_does_not_leak_errors_or_block_retry(self):
        with patch.object(self.client, "conversations_info", side_effect=TimeoutError("secret")):
            with self.assertLogs("src.improvements", "WARNING") as logs:
                notice = self.propose()
        self.assertIn("確認できず", notice)
        self.assertNotIn("secret", str(logs.output) + notice)
        self.client.chat_postMessage.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.propose(), "")

    def test_private_admin_accepts_private_and_public_sources(self):
        self.info["C9"]["is_private"] = True
        self.info["C3"]["is_private"] = True
        for channel in ("C3", "C4"):
            self.assertEqual(self.propose(channel), "")

    def test_same_channel_is_checked_once_and_cannot_be_external(self):
        self.info["C9"]["is_ext_shared"] = True
        self.assertIn("共有できません", self.propose("C9"))
        self.client.chat_postMessage.assert_not_called()
        self.client.conversations_info.assert_called_once_with(channel="C9")

    def test_reject_invalid_text_and_disabled_review_without_posting(self):
        for text in (None, " ", "a" * 241, "a\nb", "a\u202eb", "https://team.slack.com/archives/x",
                     "<@U42>", "@here", "rm -rf ./sample", "`echo ok`", "print(1)", "a && b"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    validate_improvement("理由", text)
                self.propose(instruction=text)
        self.propose(reason="a" * 161)
        self.propose(reason="U42 からの指摘")
        self.propose(reason="77.8 で発生")
        self.propose(channel="<#C9>")
        self.propose(channel="D1")
        self.propose(kind="unknown")
        self.admins.clear()
        self.propose()
        self.client.conversations_info.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_bind_to_current_admin_channel_user_message_and_opaque_id(self):
        self.propose()
        self.propose(instruction="見出しは短くする。")
        self.admins.remove("U1")
        self.click("source")
        self.click("all", channel="C3", user="U2")
        self.click("source", ts="2", user="U2")
        self.click("source", value="invalid", user="U2")
        self.click("other", user="U2")
        self.manager = Improvements(self.path, "C8", self.admins)
        self.click("all", channel="C8", user="U2")
        self.client.chat_update.assert_not_called()
        self.manager = Improvements(self.path, "C9", self.admins)
        self.assertEqual(self.manager.instructions("C3"), "")
        self.click("source", user="U2")
        self.assertEqual(self.manager.instructions("C3"), RULE)
        self.assertEqual(self.manager.instructions("C4"), "")

    def test_durable_review_undo_and_replay(self):
        self.propose()
        self.click("source")
        update = self.client.chat_update.call_args.kwargs
        self.assertEqual((update["channel"], update["ts"]), ("C9", "1"))
        self.assertEqual(update["blocks"][-1]["elements"][0]["action_id"], "improvement_undo")
        self.manager = Improvements(self.path, "C9", self.admins)
        self.click("all", user="U2")
        self.click("reject", user="U2")
        self.assertEqual(self.manager.instructions("C4"), "")
        self.assertEqual(self.manager.instructions("C3"), RULE)
        self.click("undo", user="U2")
        self.click("source")
        self.assertEqual(self.manager.instructions("C3"), "")
        self.assertEqual(len(self.client.chat_update.call_args.kwargs["blocks"]), 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT reviewer, undone_by FROM improvements").fetchall(), [("U1", "U2")])

    def test_applied_card_shows_scope_exact_instruction_and_only_undo_on_original_post(self):
        for index, (choice, heading) in enumerate((
            ("source", "*✅ 提案元だけに適用済み*　<#C3>"),
            ("all", "*✅ 全チャンネルに適用済み*"),
        ), start=1):
            with self.subTest(choice=choice):
                instruction = f"比較表の * は注記に使う。例 {index}"
                self.propose(instruction=instruction)
                original = self.client.chat_postMessage.call_args.kwargs
                self.click(choice, index=index)
                update = self.client.chat_update.call_args.kwargs
                self.assertEqual((update["channel"], update["ts"]), ("C9", str(index)))
                self.assertEqual(self.client.chat_postMessage.call_count, index)
                header, body, controls = update["blocks"]
                self.assertEqual(header["text"], {"type": "mrkdwn", "text": heading, "verbatim": True})
                self.assertEqual(body["text"]["type"], "plain_text")
                self.assertEqual(body["text"]["text"], instruction)
                undo, = controls["elements"]
                self.assertEqual(undo["action_id"], "improvement_undo")
                self.assertEqual(undo["text"]["text"], "適用を取り消す")
                self.assertEqual(undo["value"], original["blocks"][-1]["elements"][0]["value"])

    def test_shared_and_channel_specific_rules_including_admin(self):
        self.propose(channel="C9")
        self.click("all")
        self.propose(instruction="表を添付する。")
        self.click("source", index=2)
        self.assertEqual(self.manager.instructions("C3"), RULE + "\n表を添付する。")
        self.assertEqual(self.manager.instructions("C9"), RULE)
        self.assertIn("適用済み", self.propose(channel="C7"))
        self.assertEqual(self.client.chat_postMessage.call_count, 2)

    def test_rejected_proposal_can_be_resubmitted_but_not_replayed(self):
        self.propose()
        self.click("reject")
        self.click("all")
        self.assertEqual(self.manager.instructions("C3"), "")
        self.propose()
        self.click("all", index=2)
        self.assertEqual(self.manager.instructions("C3"), RULE)

    def test_racing_duplicates_and_overlapping_scopes(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.propose(), range(4)))
        self.client.chat_postMessage.assert_called_once()
        self.propose("C4")
        self.click("all")
        self.click("all", index=2)
        self.assertEqual(self.manager.instructions("C4"), RULE)
        self.click("undo")
        self.assertEqual(self.manager.instructions("C4"), "")

    def test_first_admin_decision_is_final_even_when_buttons_race(self):
        self.propose()
        with ThreadPoolExecutor(max_workers=2) as pool:
            accept = pool.submit(self.click, "source", user="U1")
            reject = pool.submit(self.click, "reject", user="U2")
            accept.result()
            reject.result()
        with closing(sqlite3.connect(self.path)) as db:
            state, reviewer = db.execute("SELECT state, reviewer FROM improvements").fetchone()
        self.assertIn((state, reviewer), [("source", "U1"), ("reject", "U2")])
        self.assertEqual(self.manager.instructions("C3"), RULE if state == "source" else "")
        self.assertEqual(self.client.chat_update.call_args_list[0], self.client.chat_update.call_args_list[1])

    def test_capacity_keeps_approved_text_and_pending_choice(self):
        with patch("src.improvements.SCOPE_LIMIT", len(RULE)):
            self.propose()
            self.click("source")
            self.propose(instruction="短く書く。")
            self.click("source", index=2)
            self.assertIn("上限", str(self.client.chat_update.call_args))
            self.assertEqual(self.manager.instructions("C3"), RULE)
            self.click("undo")
            self.click("source", index=2)
            self.assertEqual(self.manager.instructions("C3"), "短く書く。")

    def test_failed_post_allows_retry_and_failed_update_does_not_repeat_review(self):
        self.client.chat_postMessage.side_effect = [RuntimeError(), {"ts": "2"}]
        with self.assertLogs("src.improvements", "WARNING"):
            self.assertIn("送れません", self.propose())
        self.propose()
        self.client.chat_update.side_effect = [RuntimeError(), None]
        with self.assertRaises(RuntimeError):
            self.click("source", index=2)
        self.click("all", index=2)
        self.assertEqual(self.manager.instructions("C3"), RULE)
        self.assertEqual(self.manager.instructions("C9"), "")
        self.assertIn("提案元だけに適用済み", self.client.chat_update.call_args.kwargs["text"])
