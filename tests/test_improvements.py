"""改善案の管理者レビュー。外部接続は使わず Slack のカードと SQLite を照合する。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from src.improvements import Improvements

RULE = "比較するときは条件の違いを先に書く。"


class ImprovementTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "improvements.sqlite"
        self.admins = {"U1", "U2"}
        self.manager = Improvements(self.path, "C9", self.admins)
        self.client = Mock()
        self.info = {c: {"id": c, "is_member": True, "is_private": False, "is_ext_shared": False}
                     for c in ("C3", "C4", "C8", "C9")}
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

    def test_no_proposal_crosses_private_or_external_channel_boundaries(self):
        for channel, change, kind in (("C3", {"is_private": True}, "instruction"),
                                      ("C3", {"is_ext_shared": True}, "code"),
                                      ("C9", {"is_ext_shared": True}, "instruction"),
                                      ("C9", {"is_ext_shared": None}, "code")):
            with self.subTest(channel=channel, change=change), patch.dict(self.info[channel], change):
                self.propose(kind=kind)
        self.client.chat_postMessage.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_reject_invalid_text_and_disabled_review_without_posting(self):
        for text in ("https://team.slack.com/archives/x", "@here", "rm -rf ./sample"):
            self.propose(instruction=text)
        self.propose(instruction="接続先を確認する ntn_" + "a" * 32)
        self.propose(kind="code", reason="例のキー ghp_" + "x" * 35)
        self.propose(reason="U42 からの指摘")
        self.propose(reason="77.8 で発生")
        self.admins.clear()
        self.propose()
        self.client.conversations_info.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_bind_to_current_admin_channel_user_message_and_opaque_id(self):
        self.propose()
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["channel"], "C9")
        self.assertIn(RULE, str(posted))
        self.assertNotIn("U42", str(posted))
        self.assertNotIn("77.8", str(posted))
        with patch.dict(self.info["C9"], is_ext_shared=True):
            self.click("source")
        self.admins.remove("U1")
        self.click("source")
        self.click("all", channel="C3", user="U2")
        self.click("source", ts="2", user="U2")
        self.click("source", value="invalid", user="U2")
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

    def test_racing_duplicates_and_overlapping_scopes(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.propose(), range(4)))
        self.client.chat_postMessage.assert_called_once()
        self.propose("C4")
        self.click("all")
        self.click("all", index=2)
        for channel in self.info:
            self.assertEqual(self.manager.instructions(channel), RULE)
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
