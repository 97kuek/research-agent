"""改善案の管理者レビュー。外部接続は使わず Slack のカードと SQLite を照合する。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError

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
        value = value or card["blocks"][-1]["elements"][0]["value"]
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
        for text in ("https://team.slack.com/archives/x", "@", "@here", "a@1例.jp", "a@example.org", "rm -rf ./sample"):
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
        self.assertIn("<@U42>", posted["blocks"][0]["text"]["text"])
        self.assertNotIn("U42", str(posted["blocks"][1:]))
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

    def test_timeout_binds_only_to_the_unique_matching_card_posted_by_this_bot(self):
        self.client.chat_postMessage.side_effect = TimeoutError
        self.client.auth_test.return_value = {"bot_id": "B1"}

        def history(channel, limit):
            posted = deepcopy(self.client.chat_postMessage.call_args.kwargs)
            posted.update(bot_id="B1", ts="100.1")
            posted["blocks"][0]["block_id"] = "generated"
            posted["blocks"][-1]["elements"][0]["text"]["emoji"] = True
            changed = deepcopy(posted)
            changed["blocks"][1]["text"]["text"] = "別の内容"
            different_owner = deepcopy(posted)
            different_owner["blocks"][0]["text"]["text"] = "<@U24>さんから改善要望が届きました ↓"
            wrong = deepcopy(posted)
            wrong["blocks"][-1]["elements"][0]["value"] = "other"
            return {"messages": [changed, different_owner, wrong, posted | {"bot_id": "B2"}, posted | {"channel": "C1"},
                                 posted | {"thread_ts": "99.1"}, posted]}

        self.client.conversations_history.side_effect = history
        with self.assertLogs("src.improvements", "WARNING"):
            self.assertIn("送りました", self.propose())
        self.client.conversations_history.assert_called_once_with(channel="C9", limit=15)
        self.client.chat_postMessage.assert_called_once()
        self.click("all", ts="100.2")
        self.click("all", ts="100.1", user="U3")
        self.assertFalse(self.manager.active("C3"))
        self.click("source", ts="100.1")
        self.assertEqual(self.manager.instructions("C3"), RULE)
        self.assertFalse(self.manager.active("C4"))

        # 同じカードが複数見つかった場合は、ボタンから登録先を決めず本人だけに知らせる。
        def ambiguous(**kwargs):
            posted = history(**kwargs)["messages"][-1]
            return {"messages": [posted | {"ts": ts} for ts in ("101.1", "101.2")]}

        self.client.conversations_history.side_effect = ambiguous
        with self.assertLogs("src.improvements", "WARNING"):
            self.assertIn("確認できません", self.propose(instruction="別の提案"))
        self.click("all", index=2, ts="101.1")
        self.assertFalse(self.manager.active("C4"))
        self.assertEqual(self.client.chat_postEphemeral.call_args.kwargs["user"], "U1")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)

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

    def test_only_confirmed_deletion_frees_a_pending_card(self):
        self.propose()
        history = self.client.conversations_replies
        history.side_effect = [TimeoutError(), {"messages": []}, {"messages": [{"ts": "1"}]},
                               SlackApiError("deleted", {"error": "thread_not_found"})]
        for _ in range(3):
            self.assertIn("確認待ち", self.propose())
        self.propose()
        history.assert_called_with(channel="C9", ts="1", limit=1)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.click("all", index=1)
        self.assertFalse(self.manager.active("C3"))
        self.click("source", index=2)
        self.assertEqual(self.manager.instructions("C3"), RULE)

        self.propose(kind="code")
        history.side_effect = None
        history.return_value = {"messages": [{"ts": "3", "subtype": "tombstone"}]}
        self.assertEqual(self.manager.pending_for("C3", client=self.client), [])
        self.assertEqual(self.manager.instructions("C3"), RULE)
        self.propose(kind="code")
        self.assertEqual(self.client.chat_postMessage.call_count, 4)

        def make_source_private(**kwargs):
            self.info["C3"]["is_private"] = True
            raise SlackApiError("deleted", {"error": "message_not_found"})

        history.side_effect = make_source_private
        self.assertIn("共有範囲", self.propose(kind="code"))
        self.assertEqual(self.client.chat_postMessage.call_count, 4)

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

    def test_local_edit_is_bound_to_one_revision_and_scope(self):
        self.propose()
        self.click("source")
        original = self.manager.active("C3")
        target, = original
        self.assertEqual(original[target], {"scope": "source", "instruction": RULE})
        reason = "結果を先に読みたい。"
        new = "比較の結果を先に書き、続けて条件の差を書く。"

        def submit(channel="C3", action="edit", instruction=new):
            return self.manager.submit(self.client, channel=channel, kind="instruction", target_id=target,
                                       action=action, reason=reason, instruction=instruction)[0]

        self.assertEqual(self.manager.active("C4"), {})
        self.assertEqual(submit("C4"), "access_changed")
        self.assertEqual(submit(action="delete"), "failed")
        self.assertEqual(submit(), "sent")
        *body, buttons = self.client.chat_postMessage.call_args.kwargs["blocks"]
        lines = [b["text"]["text"] for b in body if b["type"] == "section" and b["text"]["type"] == "plain_text"]
        self.assertEqual(lines, ["これまで\n" + RULE, "これから\n" + new, "理由\n" + reason])
        self.assertIn("<#C3>", str(body))
        self.assertEqual([b["action_id"] for b in buttons["elements"]], ["improvement_source", "improvement_reject"])
        self.assertEqual(submit(action="delete", instruction=""), "sent")
        self.click("source", index=2, user="U42")
        self.click("all", index=2)
        self.assertEqual(self.manager.active("C3"), original)
        self.click("source", index=2)
        self.click("source", index=2)
        self.click("undo", index=1)
        self.assertEqual(self.manager.instructions("C3"), new)
        self.assertEqual(self.manager.active("C4"), {})
        self.click("undo", index=2)
        self.click("source", index=3)
        self.assertIn("無効", str(self.client.chat_update.call_args))
        self.assertEqual(self.manager.active("C3"), original)
        self.click("undo", index=1)
        self.assertEqual(self.manager.active("C3"), {})

    def test_global_delete_and_undo_survive_restart_without_exposing_original_source(self):
        self.info["C3"]["is_private"] = self.info["C9"]["is_private"] = True
        self.propose(reason="非公開の理由")
        self.click("all")
        original = self.manager.active("C4")
        target, = original
        self.assertEqual(original[target], {"scope": "all", "instruction": RULE})
        for channel, status in (("C4", "sent"), ("C3", "duplicate")):
            result, _ = self.manager.submit(self.client, channel=channel, kind="instruction", action="delete",
                                            instruction="", target_id=target, reason="見直しにより不要。")
            self.assertEqual(result, status)
        card = str(self.client.chat_postMessage.call_args.kwargs["blocks"])
        for field in (RULE, "削除を承認", "全チャンネル", "見直しにより不要。", "improvement_all"):
            self.assertIn(field, card)
        for field in ("C3", "非公開の理由", "improvement_source"):
            self.assertNotIn(field, card)
        self.click("source", index=2)
        self.assertEqual(self.manager.active("C4"), original)
        self.click("all", index=2)
        self.manager = Improvements(self.path, "C9", self.admins)
        self.assertEqual(self.manager.active("C3"), {})
        self.assertEqual(self.manager.active("C4"), {})
        self.click("undo", index=2)
        self.click("all", index=2)
        self.assertEqual(self.manager.active("C3"), original)
        self.assertEqual(self.manager.active("C4"), original)
