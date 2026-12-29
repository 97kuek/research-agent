"""管理者の修正依頼と差分確認。状態は一時領域、Slack・CLI・Git はスタブで検証する。"""

from unittest import mock

from test_turns import BotTestCase
from src import config, controls, feedback, sessions, threadstate


class FeedbackSlackTest(BotTestCase):
    KEY = "C9:200.1"

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(config, ADMIN_CHANNEL_ID="C9", ADMIN_USER_IDS={"U9", "U8"}))
        self.enterContext(mock.patch.object(self.bot, "ALLOWED_USER_IDS", {"U1", "U9"}))
        self.enterContext(mock.patch.object(sessions, "SESSIONS_FILE", self.folder / "sessions.json"))
        self.enterContext(mock.patch.multiple(
            feedback, STATE_FILE=self.folder / "pending.json", WORKTREE=self.folder / "worktree",
            REPOSITORY=self.folder / "local.git", ROOT_DIR=self.folder,
            GITHUB_TOKEN="", GITHUB_REPO="", _git=mock.Mock(side_effect=AssertionError("git")),
            _api=mock.Mock(side_effect=AssertionError("GitHub")),
        ))
        self.client = mock.Mock()
        self.client.conversations_info.side_effect = lambda channel: {
            "channel": {"id": channel, "is_member": True, "is_private": False, "is_ext_shared": False}}
        self.client.chat_postMessage.side_effect = lambda **kw: {"ok": True, "ts": f"200.{self.client.chat_postMessage.call_count}"}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.org/card"}
        self.handle = self.enterContext(mock.patch.object(self.bot, "handle_request"))
        self.report = self.enterContext(mock.patch.object(self.bot, "report"))
        self.start = self.enterContext(mock.patch.object(feedback, "start", side_effect=self.begin))
        self.save = self.enterContext(mock.patch.object(feedback, "approve", return_value={
            "repo": "local.git", "branch": "feedback/test", "commit": "abc",
        }))
        self.diff = "diff --git a/README.md b/README.md\n+表示例 <@U1> ```"
        self.snapshot = self.enterContext(mock.patch.object(feedback, "_snapshot", return_value=("tree", self.diff, [])))

    def begin(self, thread=KEY, permalink="", *, remote=False):
        feedback._save({"pending": {"thread": thread, "branch": "feedback/test", "remote": remote,
                                    "destination": "team/bot" if remote else "", "permalink": permalink}})

    def click(self, action, *, user="U9", channel="C9", ts=None, thread="200.1"):
        proposal = action["action_id"].startswith("improvement_")
        message = {"ts": ts or "200.1"}
        if not proposal:
            message["thread_ts"] = thread
        handler = self.bot.on_improvement if proposal else self.bot.on_feedback
        ack = mock.Mock()
        handler(ack, {"user": {"id": user}, "channel": {"id": channel}, "message": message,
                      "actions": [action]}, self.client)
        ack.assert_called_once()

    def propose_code(self):
        controls.improvements().propose(self.client, channel="C1", thread="123.4", owner="U1", kind="code",
                                        reason="進捗表示に時間がかかる。", instruction="進捗表示の頻度を調整する。")
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["channel"], "C9")
        self.assertNotIn("thread_ts", posted)
        action, reject = posted["blocks"][-1]["elements"]
        self.assertEqual((action["action_id"], reject["action_id"]), ("improvement_code", "improvement_reject"))
        return action

    def show(self, *, error=False):
        self.bot.post_proposal(self.client, "C9", "200.1", error)

    def card(self):
        return threadstate.get(self.KEY).get("feedback_card")

    def reply(self, text):
        event = {"channel": "C9", "ts": "300.1", "thread_ts": "200.1", "user": "U9"}
        self.bot.route(self.client, event, text, "astra")

    def test_admin_mentions_go_to_the_model_even_with_the_old_fb_prefix(self):
        with mock.patch.object(self.bot, "seen_events", set()):
            for i, text in enumerate(("fb 進捗表示を直して", "進捗表示を直して")):
                event = {"channel": "C9", "ts": f"300.{i}", "user": "U9", "text": f"<@BOT> {text}"}
                self.bot.on_mention(event, self.client)
                self.handle.assert_called_once()
                self.assertEqual(self.handle.call_args.args[2], text)
                self.assertFalse(self.handle.call_args.kwargs.get("feedback_mode"))
                self.handle.reset_mock()
        self.start.assert_not_called()
        self.save.assert_not_called()

    def test_code_proposal_starts_only_on_the_original_admin_card_once(self):
        action = self.propose_code()
        for fake in ({"user": "U1"}, {"user": "U8"}, {"channel": "C1"}, {"ts": "200.2"}):
            self.click(action, **fake)
        self.click({**action, "value": "forged"})
        self.start.assert_not_called()
        self.click(action)
        self.click(action)
        self.start.assert_called_once_with(self.KEY, "https://example.org/card")
        self.handle.assert_called_once()
        _, event, prompt, *_ = self.handle.call_args.args
        self.assertEqual((event["user"], event["channel"], event["thread_ts"]), ("U9", "C9", "200.1"))
        self.assertTrue(self.handle.call_args.kwargs["feedback_mode"])
        self.assertIn("進捗表示の頻度を調整する。", prompt)
        self.assertIn("進捗表示に時間がかかる。", prompt)
        for private in ("123.4", "U1", "https://"):
            self.assertNotIn(private, prompt)
        self.assertTrue(sessions.is_registered(self.KEY))
        self.assertFalse(controls.improvements().instructions("C1"))
        self.save.assert_not_called()

    def test_failed_card_refresh_does_not_lose_or_duplicate_the_request(self):
        action = self.propose_code()
        self.client.chat_update.side_effect = [TimeoutError(), None]
        self.click(action)
        self.click(action)
        self.start.assert_called_once()
        self.handle.assert_called_once()
        self.save.assert_not_called()

    def test_only_the_current_button_can_save_the_displayed_change_once(self):
        self.begin()
        self.show()
        diff, controls_post = self.client.chat_postMessage.call_args_list
        block = diff.kwargs["blocks"][0]["text"]
        self.assertEqual((block["type"], block["text"]), ("plain_text", self.diff))
        action = controls_post.kwargs["blocks"][-1]["elements"][0]
        self.assertEqual(action["text"]["text"], "ブランチに保存")
        self.assertTrue(feedback.pending()["review"]["shown"])
        ts = self.card()["ts"]
        for user in ("U1", "U8"):
            self.click(action, ts=ts, user=user)
        self.click(action, ts=ts, channel="C1")
        self.click(action, ts=ts, thread="199.1")
        self.click(action, ts="190.1")
        self.click({**action, "value": "old-token"}, ts=ts)
        for text in ("ok", "承認"):
            self.reply(text)
        self.handle.assert_not_called()
        self.save.assert_not_called()
        self.click(action, ts=ts)
        self.click(action, ts=ts)
        self.save.assert_called_once()
        self.assertIsNone(self.card())
        self.assertIn("local.git", self.client.chat_postMessage.call_args.kwargs["text"])
        self.report.assert_not_called()

    def test_edit_invalidates_the_old_button_even_if_the_diff_stays_the_same(self):
        self.begin()
        self.show()
        old = self.card()
        action = self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"][0]
        self.reply("文面をもう少し短くして")
        self.assertTrue(self.handle.call_args.kwargs["feedback_mode"])
        self.assertIsNone(self.card())
        self.assertNotIn("review", feedback.pending())
        self.click(action, ts=old["ts"])
        self.show()
        new = self.card()
        self.assertNotEqual(old["token"], new["token"])
        reject = self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"][1]
        self.click(action, ts=old["ts"])
        self.click(action, ts=new["ts"])
        self.click(reject, ts=new["ts"])
        self.assertIsNone(feedback.pending())
        self.assertIsNone(self.card())
        self.save.assert_not_called()

    def test_no_button_for_unconfirmed_inline_diff(self):
        for failed in (TimeoutError(), {}, {"ok": False, "ts": "202.1"}, {"ts": "202.1", "channel": "C1"}):
            with self.subTest(response=failed):
                self.begin()
                self.client.chat_postMessage.side_effect = [failed, {"ok": True, "ts": "203.1"}]
                self.show()
                self.assertFalse(feedback.pending()["review"]["shown"])
                self.assertIsNone(self.card())
                self.assertIn("失敗", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_an_unconfirmed_button_post_does_not_authorize_a_click(self):
        self.begin()
        self.client.chat_postMessage.side_effect = [
            {"ts": "201.1"}, {"ok": False, "ts": "202.1"}, {"ts": "203.1"},
        ]
        self.show()
        self.assertIsNone(self.card())
        action = self.client.chat_postMessage.call_args_list[1].kwargs["blocks"][-1]["elements"][0]
        self.click(action, ts="202.1")
        self.save.assert_not_called()

    def test_even_a_matching_token_must_still_refer_to_the_same_branch_and_diff(self):
        self.begin()
        self.show()
        ts = self.card()["ts"]
        action = self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"][0]
        pending = feedback.pending()
        for change in ({"branch": "feedback/another"}, {"review": {"shown": True, "digest": "different"}}):
            feedback._save({"pending": {**pending, **change}})
            self.click(action, ts=ts)
        self.save.assert_not_called()

    def test_long_diff_is_uploaded_in_full_before_offering_a_pr(self):
        self.begin(remote=True)
        diff = self.diff + "行\n" * self.bot.DIFF_MAX_LEN
        self.snapshot.return_value = ("tree", diff, [])
        self.client.files_upload_v2.return_value = {"ok": True, "files": [{"id": "F1"}]}
        self.show()
        self.assertEqual(self.client.method_calls[0][0], "files_upload_v2")
        upload = self.client.files_upload_v2.call_args.kwargs
        self.assertEqual((upload["channel"], upload["thread_ts"], upload["content"]), ("C9", "200.1", diff))
        self.assertEqual(upload["filename"], "changes.patch")
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("team/bot", posted["text"])
        action = posted["blocks"][-1]["elements"][0]
        self.assertEqual(action["text"]["text"], "PR を作成")
        self.save.assert_not_called()
        self.save.return_value = {"url": "https://example.org/pr/7", "number": 7}
        self.click(action, ts=self.card()["ts"])
        self.save.assert_called_once()
        self.report.assert_called_once()
        self.assertIn("https://example.org/pr/7", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_missing_or_failed_upload_never_enables_approval(self):
        self.snapshot.return_value = ("tree", "x" * (self.bot.DIFF_MAX_LEN + 1), [])
        for failure in (TimeoutError(), {"ok": False}, {"ok": True, "files": []}):
            with self.subTest(response=failure):
                self.begin()
                self.client.files_upload_v2.side_effect = [failure]
                self.show()
                self.assertIsNone(self.card())
                self.assertFalse(feedback.pending()["review"]["shown"])

    def test_interrupted_or_invalid_edit_cannot_be_saved(self):
        self.begin()
        self.show(error=True)
        self.assertIsNone(self.card())
        self.assertFalse(feedback.pending()["review"]["shown"])
        self.snapshot.return_value = ("tree", self.diff, ["src/invalid.py"])
        self.show()
        self.assertIsNone(self.card())
        self.assertNotIn("review", feedback.pending())
        self.save.assert_not_called()
