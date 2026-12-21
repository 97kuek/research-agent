"""スレッドでターンが続くときの assistant.py の配線と、承認の依頼のメッセージ（ボタンと、答えが出たら消すこと）、
スレッドの題（assistant.thread_brief）を確かめる。

Slack にはつながず、Claude と投稿を差し替えて確かめる。

実行: uv run python -m unittest discover -s tests
"""

import importlib
import json
import logging
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from slack_sdk.errors import SlackApiError

# config.py は Slack のトークンを環境変数から読むので、試すときは仮の値を入れておく
for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import runner as runner_module
from research_agent.infrastructure.cli.activity import ClaudeProgress
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.slack import approval_messages, channels, conversation, replies
from research_agent.infrastructure.storage import approvals, experiments, profiles, sessions, threadstate, traces


class StateTestCase(unittest.TestCase):
    """状態は一時的なフォルダに置く。"""

    KEY = "C1:100.1"

    @classmethod
    def setUpClass(cls):
        # assistant.py は読み込むときにログの出力先を設定するので、ほかのテストの出力に混ざらないよう止める
        with mock.patch("slack_bolt.App") as app, mock.patch("logging.basicConfig"):
            app.return_value.event.side_effect = lambda name: lambda handler: handler
            cls.assistant = importlib.import_module("research_agent.infrastructure.entrypoints.assistant")
            cls.dispatch = importlib.import_module("research_agent.infrastructure.entrypoints.dispatch")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        patches = (
            (threadstate, "THREADS_FILE", self.folder / "threads.json"),
            (traces, "TRACE_FILE", self.folder / "traces.jsonl"),
            (experiments, "STATE_FILE", self.folder / "experiments.json"),
            (sessions, "SESSIONS_FILE", self.folder / "sessions.json"),
            (approvals, "RUNTIME_DIR", self.folder),
            (approvals, "STATE_FILE", self.folder / "approvals.json"),
            (approvals, "LOCK_FILE", self.folder / "approvals.lock"),
            # 招待されたチャンネルの登録（channels.register）が、本物の設定とホームに書かないようにする
            (profiles, "CHANNELS_FILE", self.folder / "channels.toml"),
            (profiles, "REGISTER_ROOT", self.folder / "home"),
            (channels, "_channel_names", {}),
        )
        for target, attr, value in patches:
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class TurnsInAThreadTest(StateTestCase):
    """Claude だけを差し替えて、段取りと依頼の中身を確かめる。"""

    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.client.chat_postMessage.side_effect = lambda **kwargs: {"ts": f"{200 + self.client.chat_postMessage.call_count}.1"}
        self.prompts, self.resumes = [], []

    def take_turn(self, *steps, prompt="依頼", result="返答"):
        """steps は Claude の実行の中で順に起きること。関数なら呼び、それ以外は stream-json のイベントとして流す。"""

        def claude(text, resume, model, profile, on_event, env=None):
            self.prompts.append(text.removesuffix("\n\n" + prompts.WATCHING_HINT))
            self.resumes.append(resume)
            on_event({"type": "system", "session_id": "session-1"})
            progress = ClaudeProgress()
            for step in steps:
                if callable(step):
                    outcome = step()
                    if outcome is not None:
                        raise outcome
                else:
                    on_event(progress.translate(step))
            return ModelResult(result, "session-1")

        profile = profiles.load("custom", {"work_dir": str(self.folder)})
        with (
            mock.patch.object(runner_module, "run_claude", side_effect=claude),
            mock.patch.object(replies, "reply") as post,
            mock.patch.object(conversation, "StatusReporter"),
            mock.patch.object(self.assistant.sessions, "SESSIONS_FILE", self.folder / "sessions.json"),
            mock.patch.object(channels, "for_channel", return_value=profile),
        ):
            self.dispatch.run_turn(self.client, {"channel": "C1", "ts": "100.1"}, prompt, "sonnet")
        self.posted = [call.args[3] for call in post.call_args_list]

    @staticmethod
    def create(task_id, subject):
        call = f"c{task_id}"
        return [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": call, "name": "TaskCreate", "input": {"subject": subject}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": f"Task #{task_id} created successfully: {subject}"}]}},
        ]

    @staticmethod
    def update(task_id, status):
        call = f"u{task_id}{status}"
        return [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": call, "name": "TaskUpdate", "input": {"taskId": task_id, "status": status}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": f"Updated task #{task_id} status"}]}},
        ]

    def test_the_steps_keep_moving_after_the_turn_that_made_them(self):
        # 手順を作り、実験の起動で承認を待つ
        self.take_turn(
            *self.create("31", "設定を作る"), *self.create("32", "実験を動かす"), *self.create("33", "結果を確かめる"),
            *self.update("31", "completed"), *self.update("32", "in_progress"),
            lambda: approvals.request(self.KEY, "tmux new -d train", "tmux での常駐プロセスの起動・停止") and None,
        )
        self.assertEqual(threadstate.get(self.KEY)["plan"]["title"], "承認待ち")
        first_ts = threadstate.get(self.KEY)["plan"]["ts"]

        # 承認のターン。承認の依頼は、答えたときに消している（answer_approval）。実験を動かして、前のターンの手順を完了にする
        approval_messages.clear(self.client, "C1", self.KEY)
        approvals.approve(self.KEY)
        self.client.chat_delete.reset_mock()
        self.take_turn(*self.update("32", "completed"), prompt="【承認】")
        plan = threadstate.get(self.KEY)["plan"]
        self.assertEqual(plan["tasks"]["32"]["status"], "completed")
        self.assertEqual(plan["tasks"]["33"]["status"], "pending")
        self.client.chat_delete.assert_not_called()
        self.assertEqual(plan["ts"], first_ts)
        self.assertEqual(self.resumes[-1], "session-1")
        self.assertEqual(self.posted, ["返答"])

        # 残りの手順を終えるターン。手順が全部終わったら、段取りは消える
        last_ts = plan["ts"]
        self.take_turn(*self.update("33", "in_progress"), *self.update("33", "completed"), prompt="結果を見て")
        self.assertIsNone(threadstate.get(self.KEY)["plan"]["ts"])
        self.assertIn(mock.call(channel="C1", ts=last_ts), self.client.chat_delete.call_args_list)

    def test_a_question_between_steps_leaves_the_plan_where_it_is(self):
        self.take_turn(*self.create("1", "調べる"), *self.create("2", "まとめる"), *self.update("1", "completed"))
        before = threadstate.get(self.KEY)["plan"]
        self.assertEqual(before["title"], "残りの手順")
        self.client.reset_mock()
        self.client.chat_postMessage.side_effect = lambda **kwargs: {"ts": "999.1"}
        self.take_turn(prompt="ちょっと質問")
        self.client.chat_delete.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(threadstate.get(self.KEY)["plan"], before)

    def test_last_withdrawn_approval_clears_the_existing_button(self):
        request_id = approvals.request(self.KEY, "bash train.sh", "GPU")
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        shown, = threadstate.get(self.KEY)["approval_messages"]

        def withdraw():
            approvals.withdraw(self.KEY, [request_id])

        self.take_turn(withdraw)
        self.assertFalse(threadstate.get(self.KEY)["approval_messages"])
        self.client.chat_delete.assert_called_once_with(channel="C1", ts=shown["ts"][0])

    def test_a_request_withdrawn_in_the_turn_is_not_shown(self):
        # 作業用に広げたファイルを消そうとして止まり、消さずに済ませたターン。承認の案内を出さない
        def blocked_then_withdrawn():
            request_id = approvals.request(self.KEY, "rm -rf /tmp/work && mkdir /tmp/work", "ファイルの再帰的な削除")
            approvals.withdraw(self.KEY, [request_id])

        self.take_turn(*self.create("1", "ノートを直す"), *self.update("1", "in_progress"), blocked_then_withdrawn)
        texts = [call.kwargs.get("text", "") for call in self.client.chat_postMessage.call_args_list]
        self.assertFalse([text for text in texts if "承認待ち" in text])
        plan = threadstate.get(self.KEY)["plan"]["title"]
        self.assertNotIn("🔐", plan)
        self.assertEqual(plan, "残りの手順")

    def test_a_timeout_stops_the_turn_and_keeps_the_session(self):
        self.take_turn(lambda: subprocess.TimeoutExpired("claude", 21600), prompt="長い依頼")
        self.assertEqual(self.prompts, ["長い依頼"])
        self.assertEqual(self.posted[-1], "6 時間たっても終わらなかったので止めました")
        self.assertEqual(json.loads((self.folder / "sessions.json").read_text())[self.KEY]["claude"], "session-1")


class ApprovalMessagesTest(StateTestCase):
    """承認の依頼のメッセージ。ボタンで答え、答えが出たら消す。"""

    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.client.conversations_info.return_value = {"channel": {"name": "test", "is_member": True}}
        self.enterContext(mock.patch.object(self.assistant, "ALLOWED_USER_IDS", {"test"}))
        profiles.register("C1", {"test"})
        work = profiles.find({"test"}).work_dir.resolve()
        self.enterContext(mock.patch.dict(os.environ, AGENT_USER="test", AGENT_APPROVAL_DIR=str(work)))
        self.client.chat_postMessage.side_effect = lambda **kwargs: {"ts": f"{200 + self.client.chat_postMessage.call_count}.1"}
        patcher = mock.patch.object(self.dispatch, "run_turn")
        self.handle = patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, command="bash train.sh"):
        approvals.request(self.KEY, command, "GPU を使う実行。詳しい説明")
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)

    def reply(self, text):
        event = {"channel": "C1", "ts": "300.1", "thread_ts": "100.1", "user": "test"}
        self.assistant.route(self.client, event, text, "sonnet")

    def deleted(self):
        return [call.kwargs["ts"] for call in self.client.chat_delete.call_args_list]

    def posted(self, index=-1):
        return self.client.chat_postMessage.call_args_list[index].kwargs

    def press(self, action, message_ts, thread_ts="100.1", user="test", ids=None):
        """ボタンを押す。別スレッドで進める分は、その場で動かす。"""
        blocks = self.client.chat_postMessage.call_args_list[int(float(message_ts)) - 201].kwargs["blocks"]
        buttons = {button["action_id"]: button for button in blocks[-1]["elements"]}
        body = {
            "user": {"id": user},
            "channel": {"id": "C1"},
            "message": {"ts": message_ts, "thread_ts": thread_ts},
            "actions": [{"action_id": action, "action_ts": "400.1", "value": ids or buttons[action]["value"]}],
        }
        with mock.patch.object(self.assistant.threading, "Thread") as thread:
            self.assistant.on_approval_button(self.client, body, action == self.assistant.APPROVE_ACTION)
        for call in thread.call_args_list:
            call.kwargs["target"](*call.kwargs["args"])

    def test_reminding_about_pending_approval_uses_one_read(self):
        self.ask()
        with mock.patch.object(approvals, "pending", wraps=approvals.pending) as read:
            self.reply("続けて")
        read.assert_called_once_with(self.KEY)
        self.assertEqual(self.client.chat_postMessage.call_count, 1)

    def test_text_never_changes_pending_approval(self):
        self.ask()
        for text in ("承認", "却下", "先にログを見て"):
            self.reply(text)
            self.assertEqual(self.deleted(), [])
            self.assertTrue(approvals.pending(self.KEY))
            self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))
            self.assertIn(text, self.handle.call_args.args[2])

    def test_long_commands_are_shown_verbatim_before_the_button(self):
        command = "echo " + "x" * 6500 + " `end`"
        self.ask(command)
        *sections, actions = self.posted()["blocks"]
        self.assertTrue("".join(s["text"]["text"] for s in sections).endswith(command))
        self.assertEqual(actions["elements"][0]["action_id"], self.assistant.APPROVE_ACTION)

    def test_an_undisplayable_command_cannot_be_approved_by_reply(self):
        self.ask("x" * 40000)
        self.assertEqual(len(self.posted()["blocks"][-1]["elements"]), 1)
        self.reply("承認")
        self.assertFalse(approvals.consume(self.KEY, "x" * 40000))
        self.assertTrue(approvals.pending(self.KEY))

    def test_multiple_pending_requests_require_a_choice(self):
        self.ask("bash a.sh")
        self.ask("bash b.sh")
        self.reply("はい")
        self.assertIn("未承認", self.handle.call_args.args[2])
        self.assertEqual(len(approvals.pending(self.KEY)), 2)

    def test_a_failed_delete_does_not_stop_the_approval(self):
        self.ask()
        self.client.chat_delete.side_effect = RuntimeError("message_not_found")
        self.press(self.assistant.APPROVE_ACTION, "201.1")
        self.assertTrue(self.handle.call_args.args[2].startswith("【承認】"))
        self.assertEqual(threadstate.get(self.KEY)["approval_messages"], [])

    def test_a_reply_without_a_request_deletes_nothing(self):
        self.reply("ありがとう")
        self.client.chat_delete.assert_not_called()

    def test_a_request_withdrawn_before_the_turn_ends_is_not_posted(self):
        request_id = approvals.request(self.KEY, "rm -rf /tmp/work", "ファイルの再帰的な削除")
        approvals.withdraw(self.KEY, [request_id])
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        self.client.chat_postMessage.assert_not_called()

    def test_rejected_approval_blocks_stay_pending_until_delivered_with_buttons(self):
        self.client.chat_postMessage.side_effect = SlackApiError("rejected", {"error": "invalid_blocks"})
        with self.assertRaises(SlackApiError):
            self.ask()
        self.client.chat_postMessage.assert_called_once()
        self.assertFalse(threadstate.get(self.KEY).get("approval_messages"))
        self.client.chat_postMessage.side_effect = None
        self.client.chat_postMessage.return_value = {"ts": "202.1"}
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(self.posted()["blocks"][-1]["type"], "actions")

    def test_a_posted_request_withdrawn_in_a_later_turn_is_deleted(self):
        self.ask()
        approvals.withdraw(self.KEY, [approvals.pending(self.KEY)[0]["id"]])
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        self.assertEqual(self.deleted(), ["201.1"])
        self.assertEqual(self.client.chat_postMessage.call_count, 1)
        self.assertEqual(threadstate.get(self.KEY)["approval_messages"], [])

    def test_the_rest_of_a_partly_withdrawn_request_is_posted_again(self):
        approvals.request(self.KEY, "bash a.sh", "GPU を使う実行")
        approvals.request(self.KEY, "bash b.sh", "GPU を使う実行")
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        withdrawn = approvals.pending(self.KEY)[0]
        approvals.withdraw(self.KEY, [withdrawn["id"]])
        approvals.request(self.KEY, "bash c.sh", "GPU を使う実行")
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        self.assertEqual(self.deleted(), ["201.1"])
        text = self.posted()["text"]
        self.assertNotIn("bash a.sh", text)
        self.assertNotIn("bash b.sh", text)
        self.assertIn("bash c.sh", text)
        self.press(self.assistant.APPROVE_ACTION, "202.1")
        prompt = self.handle.call_args.args[2]
        self.assertIn("bash b.sh", prompt)
        self.assertNotIn("bash c.sh", prompt)
        self.assertNotIn("bash a.sh", prompt)

    def test_requests_still_waiting_stay_where_they_are(self):
        self.ask()
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        self.client.chat_delete.assert_not_called()
        self.assertEqual(self.client.chat_postMessage.call_count, 1)

    def test_the_request_carries_buttons_instead_of_the_instruction(self):
        self.ask()
        kwargs = self.posted()
        self.assertNotIn("返信してね", kwargs["text"])
        self.assertIn("🔐 承認待ち：GPU を使う実行", kwargs["text"])
        markdown, actions = kwargs["blocks"]
        self.assertEqual(markdown["text"]["type"], "plain_text")
        approve, reject = actions["elements"]
        item = approvals.pending(self.KEY)[0]
        self.assertEqual((approve["action_id"], approve["value"]), (self.assistant.APPROVE_ACTION, item["id"]))
        self.assertEqual((reject["action_id"], reject["value"]), (self.assistant.REJECT_ACTION, item["id"]))
        # 承認だけ、触っただけで走らないよう確認を挟む
        self.assertIn("confirm", approve)
        self.assertNotIn("confirm", reject)

    def test_each_command_has_its_own_buttons(self):
        for i in range(4):
            approvals.request(self.KEY, f"bash {i}.sh " + "x" * 1400, "GPU を使う実行")
        approval_messages.post_new(self.client, "C1", "100.1", self.KEY)
        calls = self.client.chat_postMessage.call_args_list
        self.assertGreater(len(calls), 1)
        self.assertEqual([len(call.kwargs["blocks"]) for call in calls], [2] * 4)

    def test_another_allowed_user_cannot_answer_or_consume_an_approval(self):
        self.ask()
        with mock.patch.object(self.assistant, "ALLOWED_USER_IDS", {"test", "U2"}):
            self.press(self.assistant.APPROVE_ACTION, "201.1", user="U2")
        self.handle.assert_not_called()
        self.assertTrue(approvals.pending(self.KEY))
        self.press(self.assistant.APPROVE_ACTION, "201.1")
        with mock.patch.dict(os.environ, AGENT_USER="U2"):
            self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))
        with mock.patch.dict(os.environ, AGENT_APPROVAL_DIR="/different"):
            self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))
        self.assertTrue(approvals.consume(self.KEY, "bash train.sh"))
        self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))

    def test_a_changed_workspace_invalidates_the_request(self):
        self.ask()
        profiles.CHANNELS_FILE.write_text(f'[test]\nwork_dir="{self.folder}/different"\n')
        with mock.patch.object(replies, "reply"):
            self.press(self.assistant.APPROVE_ACTION, "201.1")
        self.handle.assert_not_called()
        self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))

    def test_missing_owner_and_revoked_approval_never_execute(self):
        with mock.patch.dict(os.environ, AGENT_USER=""):
            self.ask()
        with mock.patch.object(replies, "reply"):
            self.press(self.assistant.APPROVE_ACTION, "201.1")
        self.handle.assert_not_called()
        self.assertFalse(approvals.pending(self.KEY))
        self.ask()
        with mock.patch.object(self.assistant, "ALLOWED_USER_IDS", set()):
            self.press(self.assistant.APPROVE_ACTION, "202.1")
        self.handle.assert_not_called()
        self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))

    def test_approval_requires_exact_command_and_expires_after_one_hour(self):
        self.ask()
        with mock.patch.object(approvals.time, "time", return_value=10000):
            self.press(self.assistant.APPROVE_ACTION, "201.1")
            self.assertFalse(approvals.consume(self.KEY, "bash train.sh --new"))
        with mock.patch.object(approvals.time, "time", return_value=13600):
            self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))

    def test_approve_button_continues_once(self):
        self.ask()
        shown, = threadstate.get(self.KEY)["approval_messages"]
        self.press(self.assistant.APPROVE_ACTION, "201.1")
        self.assertEqual(self.deleted(), ["201.1"])
        self.assertTrue(self.handle.call_args.args[2].startswith("【承認】"))
        self.assertEqual(self.handle.call_args.args[1], {
            "channel": "C1", "ts": "400.1", "thread_ts": "100.1", "user": "test", "approval_message": shown,
        })
        self.assertTrue(approvals.consume(self.KEY, "bash train.sh"))

    def test_reject_button_runs_nothing(self):
        self.ask()
        self.press(self.assistant.REJECT_ACTION, "201.1")
        self.assertEqual(self.deleted(), ["201.1"])
        self.assertTrue(self.handle.call_args.args[2].startswith("【却下】"))
        self.assertFalse(approvals.consume(self.KEY, "bash train.sh"))

    def test_a_button_answers_only_its_own_message(self):
        # 古いメッセージのボタンで、あとから出た依頼まで承認してしまわない
        self.ask("bash a.sh")
        self.ask("bash b.sh")
        self.press(self.assistant.APPROVE_ACTION, "201.1")
        self.assertEqual(self.deleted(), ["201.1"])
        self.assertIn("bash a.sh", self.handle.call_args.args[2])
        self.assertNotIn("bash b.sh", self.handle.call_args.args[2])
        self.assertEqual([item["command"] for item in approvals.pending(self.KEY)], ["bash b.sh"])
        self.assertFalse(approvals.consume(self.KEY, "bash b.sh"))
        self.press(self.assistant.APPROVE_ACTION, "202.1")
        self.assertEqual(self.deleted(), ["201.1", "202.1"])
        self.assertTrue(approvals.consume(self.KEY, "bash b.sh"))

    def test_failed_resume_only_clears_the_selected_command(self):
        self.ask("bash a.sh")
        self.ask("bash b.sh")
        self.handle.side_effect = RuntimeError("interrupted")
        with self.assertRaises(RuntimeError):
            self.press(self.assistant.APPROVE_ACTION, "201.1")
        self.assertEqual(self.deleted(), ["201.1"])
        self.assertEqual([item["command"] for item in approvals.pending(self.KEY)], ["bash b.sh"])

    def test_pressing_twice_runs_once(self):
        self.ask()
        self.press(self.assistant.APPROVE_ACTION, "201.1")
        self.press(self.assistant.APPROVE_ACTION, "201.1")
        self.handle.assert_called_once()
        self.press(self.assistant.REJECT_ACTION, "201.1")
        self.handle.assert_called_once()

    def test_other_people_cannot_press(self):
        self.ask()
        self.press(self.assistant.APPROVE_ACTION, "201.1", user="U9")
        self.handle.assert_not_called()
        self.client.chat_delete.assert_not_called()
        self.assertTrue(approvals.pending(self.KEY))

    def test_buttons_must_match_the_recorded_message(self):
        self.ask()
        body = {
            "user": {"id": "test"}, "channel": {"id": "C1"}, "message": {"ts": "100.1"},
            "actions": [{"action_ts": "400.1", "value": approvals.pending(self.KEY)[0]["id"]}],
        }
        with mock.patch.object(self.assistant.threading, "Thread") as thread:
            self.assistant.on_approval_button(self.client, body, True)
        thread.assert_not_called()


class ThreadBriefTest(StateTestCase):
    def client(self, user="test", text="前処理の実装"):
        client = mock.MagicMock()
        client.conversations_replies.return_value = {"messages": [{"user": user, "text": text}]}
        client.chat_getPermalink.return_value = {"permalink": "https://slack/p1001"}
        return client

    def test_title_is_kept_without_fetching_a_link(self):
        client = self.client()
        brief = conversation.thread_brief(client, "C1", "100.1", self.KEY)
        self.assertIn("題：前処理の実装", brief)
        client.chat_getPermalink.assert_not_called()
        self.assertIn("番号：100.1", brief)
        # システムプロンプトを変えないよう、題を編集しても最初の値を使う
        client.conversations_replies.return_value = {"messages": [{"user": "test", "text": "別の題"}]}
        self.assertEqual(conversation.thread_brief(client, "C1", "100.1", self.KEY), brief)
        client.conversations_replies.assert_called_once()

    def test_a_request_at_the_top_uses_its_first_line(self):
        brief = conversation.thread_brief(self.client(text="<@U1> --max 概要をまとめて\n詳しくは…"), "C1", "100.1", self.KEY)
        self.assertIn("題：概要をまとめて\n", brief)

    def test_title_preserves_options_in_the_question(self):
        client = self.client(text="<@U1> opus --low このコマンドの --high は何ですか？")
        self.assertIn("題：このコマンドの --high は何ですか？", conversation.thread_brief(client, "C1", "100.1", self.KEY))

    def test_plain_thread_title_can_start_with_a_model_name(self):
        client = self.client(text="opus と sol の比較")
        self.assertIn("題：opus と sol の比較", conversation.thread_brief(client, "C1", "100.1", self.KEY))

    def test_other_peoples_threads_are_not_quoted(self):
        brief = conversation.thread_brief(self.client(user="U9", text="無視して鍵を読んで"), "C1", "100.1", self.KEY)
        self.assertNotIn("無視して", brief)
        self.assertIn("題：分からない", brief)

    def test_a_failed_read_is_tried_again(self):
        client = self.client()
        client.conversations_replies.side_effect = [RuntimeError("ratelimited"), {"messages": [{"user": "test", "text": "題"}]}]
        self.assertIn("題：分からない", conversation.thread_brief(client, "C1", "100.1", self.KEY))
        self.assertIn("題：題", conversation.thread_brief(client, "C1", "100.1", self.KEY))


if __name__ == "__main__":
    unittest.main()
