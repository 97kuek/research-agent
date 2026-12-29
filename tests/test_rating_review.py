"""一時 DB にクリックを記録し、実際の予定と承認を通す。会話、CLI と Slack は架空。"""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError

with (patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      patch("dotenv.load_dotenv"), patch("dotenv.dotenv_values", return_value={})):
    from src import claude, codex, config, controls, profiles, ratings, scheduler, threadstate

IDEA = dict(kind="instruction", basis="explicit", reason="条件をそろえると差を読み取れた。",
            instruction="比較表では条件と単位をそろえる。")
MIDNIGHT = 1_800_025_200  # UTC の15時は日本の0時


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(threadstate, "THREADS_FILE", self.root / "threads.json"))
        self.enterContext(patch.multiple(config, ALLOWED_USER_IDS={"U1", "U2"}, ADMIN_USER_IDS={"U1"},
                                         ADMIN_CHANNEL_ID="C9"))
        self.store = controls.store()
        self.store.sync_rating_review(owner="U1", channel="C9", timezone="Asia/Tokyo", now=MIDNIGHT - 1)
        self.due = self.store.list("U1", "C9", "rating-review")[0]["next_at"]
        self.client = Mock()
        self.client.auth_test.return_value = {"bot_id": "B1", "user_id": "UB"}
        self.info = {c: {"id": c, "name": c, "is_member": True, "is_private": False, "is_ext_shared": False}
                     for c in ("C1", "C9")}
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.info[channel]}
        self.client.conversations_replies.side_effect = self.messages
        self.client.chat_postMessage.side_effect = lambda **kw: {"ts": "5.1", "channel": kw["channel"]}
        self.enterContext(patch.object(profiles, "entries", return_value=[
            ("C1", {"profile": "research", "model": "astra"}), ("C9", {"profile": "research", "model": "opus"}),
        ]))
        self.turn = Mock(return_value=(json.dumps(IDEA), "unused", False))

    @staticmethod
    def messages(channel, ts, **kw):
        return {"messages": [
            {"user": "U1", "ts": ts, "text": "架空の結果を比較するための依頼です"},
            {"bot_id": "B1", "thread_ts": ts, "ts": "2.1", "text": "非公開の回答" + channel},
            {"user": "U1", "thread_ts": ts, "ts": "3.1", "text": "単位をそろえてほしい"},
        ]}

    def press(self, channel="C1", *, value="down", user="U1", at="10.1"):
        ratings.register(channel, "1.1", "2.1")
        ratings.record({
            "type": "block_actions", "user": {"id": user}, "channel": {"id": channel},
            "container": {"channel_id": channel, "message_ts": "2.1"},
            "message": {"bot_id": "B1", "ts": "2.1", "thread_ts": "1.1"},
            "actions": [{"action_id": "rate_reply", "value": value, "action_ts": at}],
        }, "B1", config.ALLOWED_USER_IDS)

    def night(self, day=0):
        run = self.store.claim(self.due + day * 86400)
        scheduler.execute(self.client, self.store, run, self.turn)
        self.assertIsNone(self.store.take_ready(self.due + day * 86400))
        with closing(sqlite3.connect(self.store.path)) as db:
            status, result = db.execute("SELECT status,result FROM runs WHERE run_id=?", (run["run_id"],)).fetchone()
            self.assertIsNone(result)
            return status

    def test_before_after_and_choice_feed_one_approval_without_a_second_post(self):
        self.press()
        self.press(value="up", user="U2")
        self.assertEqual(self.night(), "sent")
        self.assertEqual(self.night(1), "skipped")
        self.turn.assert_called_once()
        _, channel, _, body, resume, model, profile, _, _, continues = self.turn.call_args.args
        self.assertEqual((channel, resume, model, profile.name, continues), ("C1", None, "astra", "rating-review", 0))
        self.assertFalse(profile.work_dir.exists())
        self.assertIsNone(profile.request_dir)
        self.assertIn("架空の結果", body)
        self.assertIn("非公開の回答C1", body)
        self.assertIn("単位をそろえてほしい", body)
        self.assertNotIn("U1", body)
        self.assertCountEqual([v["評価"] for v in json.loads(body)], ["👍", "👎"])
        self.client.chat_postMessage.assert_called_once()
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(card["channel"], "C9")
        for word in ("本人の説明", "👍1 👎1", IDEA["instruction"]):
            self.assertIn(word, str(card))
        self.assertNotIn("U1", str(card))
        for word in ("架空の結果", "非公開の回答", "単位をそろえてほしい"):
            self.assertNotIn(word, str(card))
            for path in self.root.iterdir():
                self.assertNotIn(word.encode(), path.read_bytes())
        usage = json.loads((self.root / "usage.jsonl").read_text())
        self.assertTrue(usage["review"] and usage["success"])
        self.assertNotIn("codex_usage", threadstate.THREADS_FILE.read_text())
        manager = controls.improvements()
        self.assertEqual(manager.instructions("C1"), "")
        button = card["blocks"][1]["elements"][0]
        body = {"channel": {"id": "C9"}, "message": {"ts": "5.1"}, "actions": [button]}
        manager.respond(self.client, body | {"user": {"id": "U2"}})
        self.assertEqual(manager.instructions("C1"), "")
        manager.respond(self.client, body | {"user": {"id": "U1"}})
        self.assertEqual(manager.instructions("C1"), IDEA["instruction"])

    def test_nightly_analysis_and_usage_share_the_approved_effort(self):
        self.press()
        with patch.object(controls.model_updates, "defaults_for", return_value=("astra", "high")):
            self.assertEqual(self.night(), "sent")
        profile = self.turn.call_args.args[6]
        usage = json.loads((self.root / "usage.jsonl").read_text())
        self.assertEqual((profile.effort, usage["effort"]), ("high", "high"))

    def test_unrated_withdrawn_revoked_and_late_ratings_are_silent(self):
        self.press()
        self.press(at="10.2")
        self.press(user="U2")
        config.ALLOWED_USER_IDS.remove("U2")
        self.press("C9", at=f"{int(self.due)}.000001")
        self.assertEqual(self.night(), "skipped")
        self.assertFalse(self.client.mock_calls)
        self.turn.assert_not_called()
        self.turn.return_value = ('{"kind":"skip"}', None, False)
        self.assertEqual(self.night(1), "skipped")
        self.assertEqual(self.night(2), "skipped")
        self.turn.assert_called_once()
        self.client.chat_postMessage.assert_not_called()

    def test_review_does_not_mix_channels_and_routes_code_to_existing_review(self):
        self.press()
        self.press("C9", value="up")
        self.turn.side_effect = [('{"kind":"skip"}', None, False),
                                 (json.dumps(IDEA | dict(kind="code", basis="inferred")), None, False)]
        self.assertEqual(self.night(), "sent")
        first, second = self.turn.call_args_list
        self.assertEqual((first.args[5], second.args[5]), ("astra", "opus"))
        self.assertNotIn("非公開の回答C9", first.args[3])
        self.assertNotIn("非公開の回答C1", second.args[3])
        self.client.chat_postMessage.assert_called_once()
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("モデルの推測", str(card))
        self.assertEqual(card["blocks"][1]["elements"][0]["action_id"], "improvement_code")

    def test_withdrawal_during_analysis_prevents_delivery_and_keeps_other_votes(self):
        self.press(user="U2")
        self.press()

        def withdraw(*args):
            self.press(at="10.2")
            return json.dumps(IDEA), None, False

        self.turn.side_effect = withdraw
        self.assertEqual(self.night(), "skipped")
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual([v.user_id for v in ratings.pending()], ["U2"])

    def test_access_checked_before_analysis_and_again_before_posting(self):
        self.press()
        self.info["C1"]["is_private"] = True
        self.assertEqual(self.night(), "access_changed")
        self.info["C1"]["is_private"] = False
        self.info["C9"]["is_ext_shared"] = True
        self.assertEqual(self.night(1), "access_changed")
        self.info["C9"]["is_ext_shared"] = False
        self.turn.assert_not_called()
        self.client.conversations_replies.assert_not_called()

        def revoke(*args):
            self.info["C9"]["is_member"] = False
            return json.dumps(IDEA), None, False

        self.turn.side_effect = revoke
        self.assertEqual(self.night(2), "access_changed")
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(len(ratings.pending()), 1)

    def test_source_changes_during_analysis_leave_votes_for_next_review(self):
        self.press()
        for day, change in enumerate(({"is_private": True}, {"is_ext_shared": True}, {"name": "other"})):
            def change_source(*args):
                self.info["C1"].update(change)
                return json.dumps(IDEA), None, False

            with self.subTest(change=change), patch.dict(self.info["C1"]):
                self.turn.side_effect = change_source
                self.assertEqual(self.night(day), "access_changed")
                self.assertEqual(len(ratings.pending()), 1)
                self.client.chat_postMessage.assert_not_called()
        self.turn.side_effect = None
        self.assertEqual(self.night(3), "sent")
        self.client.chat_postMessage.assert_called_once()

    def test_transient_and_invalid_results_retry_without_exposing_content(self):
        self.press()
        self.client.conversations_replies.side_effect = SlackApiError("secret", {"error": "ratelimited"})
        with self.assertLogs("src.rating_review", "WARNING") as logs:
            self.assertEqual(self.night(), "failed")
            self.client.conversations_replies.side_effect = self.messages
            for day, bad in enumerate(("secret", "https://example.test", "架空の結果を比較するための依頼です"), 1):
                text = bad if day == 1 else json.dumps(IDEA | dict(instruction=bad))
                self.turn.return_value = text, None, False
                self.assertEqual(self.night(day), "failed")
        self.assertNotIn("secret", str(logs.output))
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(len(ratings.pending()), 1)

    def test_confirmed_rate_limit_retries_but_unknown_delivery_is_not_repeated(self):
        self.press()
        self.client.chat_postMessage.side_effect = SlackApiError("limit", {"error": "ratelimited"})
        with self.assertLogs("src.improvements", "WARNING"):
            self.assertEqual(self.night(), "failed")
        self.assertEqual(len(ratings.pending()), 1)
        self.client.chat_postMessage.side_effect = TimeoutError()
        with self.assertLogs("src.improvements", "WARNING"):
            self.assertEqual(self.night(1), "unconfirmed")
        self.assertEqual(self.night(2), "skipped")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)

    def test_both_clis_run_without_research_tools_or_session_persistence(self):
        self.press()
        self.night()
        profile = self.turn.call_args.args[6]
        with patch.object(codex, "CODEX_BIN", "/bin/true"):
            cmd = codex.command("test", profile, None)
        for flag in ("--ephemeral", "shell_tool", "unified_exec", 'web_search="disabled"'):
            self.assertIn(flag, cmd)
        self.assertNotIn("mcp_servers", str(cmd))
        with patch.object(claude, "stream") as stream:
            claude.run_claude("text", None, "test", profile, Mock())
        cmd = stream.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn("--no-session-persistence", cmd)
