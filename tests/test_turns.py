"""Slack の承認、時間切れ後の再開、回答やファイルの配信を模擬する。"""

import json
import os
import subprocess
import unittest
from unittest import mock

from bot_case import BotTestCase
from src import approvals, profiles, threadstate


class TurnsInAThreadTest(BotTestCase):
    def test_public_error_has_a_next_step_without_provider_output(self):
        profile = profiles.load(profiles.DEFAULT_PROFILE, {"work_dir": str(self.folder)})
        with (mock.patch.object(self.bot, "ALLOWED_USER_IDS", {"test"}),
              mock.patch.object(self.bot, "run_claude", return_value=("CLI error: /private", None, True)),
              mock.patch.object(self.bot, "post_reply", return_value="300.1") as post,
              mock.patch.object(profiles, "for_channel", return_value=profile)):
            self.bot.handle_request(mock.MagicMock(), {"channel": "C1", "ts": "100.1", "user": "test"}, "調査", "sonnet")
        self.assertNotIn("private", post.call_args.args[3])
        self.assertIn("このスレッド", post.call_args.args[3])
        self.assertEqual(json.loads((self.folder / "usage.jsonl").read_text())["failure"], "cli")

    def test_a_timeout_continues_once_in_the_same_session(self):
        calls = []

        def claude(text, resume, model, profile, on_event, env=None):
            calls.append(resume)
            on_event({"type": "system", "session_id": "session-1"})
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("claude", 1800)
            return "返答", "session-1", False

        profile = profiles.load(profiles.DEFAULT_PROFILE, {"work_dir": str(self.folder)})
        with (
            mock.patch.object(self.bot, "ALLOWED_USER_IDS", {"test"}),
            mock.patch.object(self.bot, "run_claude", side_effect=claude),
            mock.patch.object(self.bot, "post_reply", return_value="300.1") as post,
            mock.patch.object(profiles, "for_channel", return_value=profile),
        ):
            self.bot.handle_request(mock.MagicMock(), {"channel": "C1", "ts": "100.1", "user": "test"}, "長い依頼", "sonnet")
        self.assertEqual(calls, [None, "session-1"])
        self.assertEqual(post.call_args.args[3], "返答")
        record = json.loads((self.folder / "usage.jsonl").read_text())
        self.assertEqual((record["attempts"], record["timeouts"], record["failure"]), (2, 1, None))


class ApprovalMessagesTest(BotTestCase):
    """承認・却下は本人が押したボタンの対象に限る。"""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(self.bot, "ALLOWED_USER_IDS", {"test", "peer"}))
        self.client = mock.MagicMock()
        self.client.chat_postMessage.side_effect = lambda **kwargs: {"ts": f"{200 + self.client.chat_postMessage.call_count}.1"}
        profile = profiles.load("default", {"work_dir": str(self.folder)})
        self.lookup = self.enterContext(mock.patch.object(profiles, "for_channel", return_value=profile))
        self.enterContext(mock.patch.object(self.bot, "post_reply", return_value="200.1"))
        self.runner = self.enterContext(mock.patch.object(self.bot, "run_claude", return_value=("回答", "C", False)))
        # ボタンを押す前の依頼と同じ作業場・権限で、ガードから承認を求める。
        self.bot.handle_request(self.client, {"channel": "C1", "ts": "100.1", "user": "test"}, "送信", "sonnet")
        self.enterContext(mock.patch.dict(os.environ, self.runner.call_args.args[-1]))
        self.runner.reset_mock()

    def ask(self, command="bash train.sh"):
        approvals.request(self.KEY, command, "GPU を使う実行。詳しい説明")
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)

    def reply(self, text, ts="300.1", user="test"):
        event = {"channel": "C1", "ts": ts, "thread_ts": "100.1", "user": user}
        with mock.patch.object(self.bot.feedback, "pending", return_value=None):
            self.bot.route(self.client, event, text, "sonnet")

    def deleted(self):
        return [call.kwargs["ts"] for call in self.client.chat_delete.call_args_list]

    def posted(self, index=-1):
        return self.client.chat_postMessage.call_args_list[index].kwargs

    def press(self, action, message_ts, thread_ts="100.1", user="test", ids=None, action_ts="400.1"):
        """ボタンを押す。別スレッドで進める分は、その場で動かす。"""
        if ids is None:
            blocks = self.client.chat_postMessage.call_args_list[int(float(message_ts)) - 201].kwargs["blocks"]
            buttons = {button["action_id"]: button for button in blocks[-1]["elements"]}
            ids = buttons[action]["value"]
        body = {
            "user": {"id": user},
            "channel": {"id": "C1"},
            "message": {"ts": message_ts, "thread_ts": thread_ts},
            "actions": [{"action_id": action, "action_ts": action_ts, "value": ids}],
        }
        with mock.patch.object(self.bot.threading, "Thread") as thread:
            self.bot.answer_approval_button(self.client, body, action == self.bot.APPROVE_ACTION)
        for call in thread.call_args_list:
            call.kwargs["target"](*call.kwargs["args"])

    def approve_and_run(self, message_ts, command, **kwargs):
        used = []

        def execute(*args, **options):
            with mock.patch.dict(os.environ, args[-1]):
                used.append([approvals.consume(self.KEY, command) for _ in range(2)])
            return "完了", "C", False

        with mock.patch.object(self.runner, "side_effect", execute):
            self.press(self.bot.APPROVE_ACTION, message_ts, **kwargs)
        self.assertEqual(used, [[True, False]])

    def test_a_text_reply_cannot_approve_a_push_and_the_button_stays_available(self):
        self.ask("git push origin topic")
        self.reply("承認")
        self.runner.assert_not_called()
        self.client.chat_delete.assert_not_called()
        self.assertFalse(approvals.consume(self.KEY, "git push origin topic"))
        self.assertEqual(len(approvals.pending(self.KEY)), 1)
        self.approve_and_run("201.1", "git push origin topic")
        self.assertEqual(self.deleted(), ["201.1"])
        self.assertTrue(self.runner.call_args.args[0].startswith("【承認】"))
        self.assertEqual(threadstate.get(self.KEY)["approval_messages"], [])

    def test_unused_permission_expires_when_the_approved_turn_ends(self):
        self.ask()
        self.press(self.bot.APPROVE_ACTION, "201.1")
        self.runner.assert_called_once()
        self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))

    def test_stale_group_button_cannot_approve_the_remaining_subset(self):
        first = approvals.request(self.KEY, "bash a.sh", "GPU を使う実行")
        second = approvals.request(self.KEY, "bash b.sh", "GPU を使う実行")
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)
        approvals.withdraw(self.KEY, [first])
        self.press(self.bot.APPROVE_ACTION, "201.1")
        self.runner.assert_not_called()
        self.assertFalse(approvals.consume(self.KEY, "bash b.sh"))
        self.assertEqual([item["id"] for item in approvals.pending(self.KEY)], [second])

    def test_one_long_command_is_shown_in_full_before_approval(self):
        command = "bash train.sh " + "x" * (2 * self.bot.SLACK_CHUNK) + " --last-argument"
        self.ask(command)
        calls = self.client.chat_postMessage.call_args_list
        self.assertGreater(len(calls), 2)
        self.assertIn(command, "".join(call.kwargs["text"] for call in calls))
        last_ts = threadstate.get(self.KEY)["approval_messages"][0]["ts"][-1]
        self.press(self.bot.APPROVE_ACTION, last_ts, action_ts="202.2")
        self.runner.assert_not_called()
        self.assertFalse(approvals.consume(self.KEY, command))
        self.approve_and_run(last_ts, command)

    def test_a_failed_post_can_be_retried_but_not_approved(self):
        command = "bash train.sh " + "x" * self.bot.SLACK_CHUNK
        self.client.chat_postMessage.side_effect = [{"ts": "201.1"}, RuntimeError("Slack"), RuntimeError("Slack")]
        with self.assertRaises(RuntimeError):
            self.ask(command)
        request_id = approvals.pending(self.KEY)[0]["id"]
        self.press(self.bot.APPROVE_ACTION, "201.1", ids=request_id)
        self.runner.assert_not_called()
        self.assertFalse(approvals.consume(self.KEY, command))
        self.client.chat_postMessage.side_effect = [{"ts": "205.1"}, {"ts": "206.1"}]
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)
        self.approve_and_run("206.1", command, ids=request_id)
        self.assertEqual(self.deleted(), ["205.1", "206.1"])

    def test_the_rest_of_a_partly_withdrawn_request_is_posted_again(self):
        approvals.request(self.KEY, "bash a.sh", "GPU を使う実行")
        approvals.request(self.KEY, "bash b.sh", "GPU を使う実行")
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)
        withdrawn = approvals.pending(self.KEY)[0]
        approvals.withdraw(self.KEY, [withdrawn["id"]])
        approvals.request(self.KEY, "bash c.sh", "GPU を使う実行")
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)
        self.assertEqual(self.deleted(), ["201.1"])
        text = self.posted()["text"]
        self.assertNotIn("bash a.sh", text)
        self.assertIn("bash b.sh", text)
        self.assertIn("bash c.sh", text)
        buttons = self.posted()["blocks"][-1]["elements"]
        self.assertEqual([b["text"]["text"] for b in buttons], ["全2件を承認", "全2件を却下"])
        self.press(self.bot.APPROVE_ACTION, "202.1")
        prompt = self.runner.call_args.args[0]
        self.assertIn("bash b.sh", prompt)
        self.assertIn("bash c.sh", prompt)
        self.assertNotIn("bash a.sh", prompt)

    def test_pending_card_is_shown_once_with_confirmation_only_on_approval(self):
        self.ask()
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)
        self.client.chat_delete.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        kwargs = self.posted()
        self.assertNotIn("返信してね", kwargs["text"])
        self.assertIn("🔐 承認待ち\nGPU を使う実行", kwargs["text"])
        markdown, actions = kwargs["blocks"]
        self.assertEqual(markdown["type"], "markdown")
        approve, reject = actions["elements"]
        item = approvals.pending(self.KEY)[0]
        self.assertEqual((approve["action_id"], approve["value"]), (self.bot.APPROVE_ACTION, item["id"]))
        self.assertEqual((reject["action_id"], reject["value"]), (self.bot.REJECT_ACTION, item["id"]))
        # 承認だけ、触っただけで走らないよう確認を挟む
        self.assertIn("confirm", approve)
        self.assertNotIn("confirm", reject)

    def test_rejection_survives_delivery_of_the_earlier_answer(self):
        scope = threadstate.get(self.KEY)["context"]["scope"]
        with threadstate.edit(self.KEY) as state:
            del state["context"]
        self.ask("git push origin topic")
        self.press(self.bot.REJECT_ACTION, "201.1")
        self.runner.assert_not_called()
        threadstate.remember(self.KEY, scope, "claude", "test", "送信", "確認待ち", [], ts="100.1")
        for provider in ("claude", "codex"):
            history, _ = threadstate.handoff(self.KEY, scope, provider, {"test"})
            self.assertIn("却下", history)
            self.assertIn("git push origin topic", history)
        self.assertEqual(threadstate.handoff(self.KEY, ["別の研究"], None, {"test"}), ("", []))

    def test_negative_reply_defers_to_model_and_reject_button_closes_only_its_card(self):
        self.ask()
        self.ask("git push origin topic")
        before = approvals.pending(self.KEY)
        self.reply("いいえ")
        self.assertEqual(self.runner.call_args.args[0].splitlines()[0], "いいえ")
        self.assertEqual(approvals.pending(self.KEY), before)
        self.client.chat_delete.assert_not_called()
        self.runner.reset_mock()
        self.press(self.bot.REJECT_ACTION, "201.1")
        self.assertEqual(self.deleted(), ["201.1"])
        self.runner.assert_not_called()
        self.reply("何を見送った？", ts="401.1")
        self.assertIn("却下", self.runner.call_args.args[0])
        self.assertIn("bash train.sh", self.runner.call_args.args[0])
        self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))
        self.assertEqual(approvals.pending(self.KEY), before[1:])
        self.approve_and_run("202.1", "git push origin topic")

    def test_approval_can_retry_failed_lookups_and_runs_only_once(self):
        command = "git push origin topic"
        self.ask(command)
        before = approvals.pending(self.KEY)
        # Slack の照会は、最初と添付を取得した後のどちらでも失敗しうる。
        for responses in ([None], [self.lookup.return_value, None]):
            self.lookup.side_effect = responses
            with mock.patch.object(self.bot.attachments, "prepare", return_value=("承認", [self.folder / "a"], True)):
                self.press(self.bot.APPROVE_ACTION, "201.1")
            self.runner.assert_not_called()
            self.assertIn("同じ承認ボタン", self.bot.post_reply.call_args.args[3])
            self.client.chat_delete.assert_not_called()
            self.assertEqual(approvals.pending(self.KEY), before)
            self.assertFalse(approvals.consume(self.KEY, command))
        self.lookup.side_effect = None
        self.approve_and_run("201.1", command)
        self.press(self.bot.APPROVE_ACTION, "201.1")
        self.press(self.bot.REJECT_ACTION, "201.1")
        self.runner.assert_called_once()
        self.assertEqual(self.deleted(), ["201.1"])
        self.assertFalse(approvals.pending(self.KEY))

    def test_only_requester_can_approve_or_reject(self):
        self.ask("git push")
        for user in ("U9", "peer"):
            for action in (self.bot.APPROVE_ACTION, self.bot.REJECT_ACTION):
                with self.subTest(user=user, action=action):
                    self.press(action, "201.1", user=user)
                    self.runner.assert_not_called()
                    self.assertTrue(approvals.pending(self.KEY))
        self.reply("承認", user="peer")
        self.runner.assert_not_called()
        self.client.chat_delete.assert_not_called()
        self.assertFalse(approvals.consume(self.KEY, "git push"))
        self.approve_and_run("201.1", "git push")

    def test_same_command_by_two_requesters_gets_independent_buttons(self):
        first = approvals.request(self.KEY, "git push", "push")
        with mock.patch.dict(os.environ, AGENT_OWNER="peer"):
            second = approvals.request(self.KEY, "git push", "push")
        self.assertNotEqual(first, second)
        self.bot.post_approval_requests(self.client, "C1", "100.1", self.KEY)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.reply("却下", user="peer")
        self.assertEqual(self.runner.call_args.args[0].splitlines()[0], "却下")
        self.client.chat_delete.assert_not_called()
        self.press(self.bot.REJECT_ACTION, "202.1", user="peer")
        self.assertEqual(self.deleted(), ["202.1"])
        self.assertEqual([item["id"] for item in approvals.pending(self.KEY)], [first])
        self.approve_and_run("201.1", "git push")


class DeliveryTest(BotTestCase):
    def test_only_a_rejected_block_is_sent_again_as_text(self):
        client = mock.Mock()
        for failure in [TimeoutError(), self.bot.SlackApiError("Slack", {"error": "ratelimited"})]:
            client.chat_postMessage.reset_mock()
            client.chat_postMessage.side_effect = failure
            with self.assertRaises(type(failure)):
                self.bot.post_reply(client, "C1", "100.1", "本文")
            self.assertEqual(client.chat_postMessage.call_count, 1)
        rejected = self.bot.SlackApiError("Slack", {"error": "invalid_blocks"})
        client.chat_postMessage.side_effect = [rejected, {"ts": "200.1"}]
        self.bot.post_reply(client, "C1", "100.1", "本文", footer="1s / usage")
        client.chat_postMessage.assert_called_with(channel="C1", thread_ts="100.1", text="本文\n\n1s / usage")
        self.assertFalse((self.folder / "ratings.sqlite3").exists())

    def test_only_confirmed_files_are_sent_and_uncertain_uploads_are_not_retried(self):
        client = mock.Mock()
        client.chat_postMessage.return_value = {"ts": "200.1"}
        client.files_upload_v2.side_effect = [{"ok": True}, {"ok": False}, TimeoutError()]
        for name in ["a", "b", "c", "d"]:
            (self.folder / name).write_text(name * (2 if name == "d" else 1))
        with mock.patch.object(self.bot, "MAX_ATTACHMENT_BYTES", 1):
            self.bot.upload_outbox(client, "C1", "100.1", self.folder)
            self.bot.upload_outbox(client, "C1", "100.1", self.folder)
        self.assertEqual(client.files_upload_v2.call_count, 3)
        self.assertEqual(sorted(p.name for p in (self.folder / "sent").iterdir()), ["a"])
        self.assertEqual(sorted(p.name for p in (self.folder / "held").iterdir()), ["b", "c", "d"])
        client.chat_postMessage.assert_called_once()
        self.assertIn("d は容量", client.chat_postMessage.call_args.kwargs["text"])


if __name__ == "__main__":
    unittest.main()
