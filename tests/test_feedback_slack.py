"""管理者の修正依頼と差分確認。状態は一時領域、Slack・CLI・Git はスタブで検証する。"""

from unittest import mock

from bot_case import BotTestCase
from src import config, controls, deployment, feedback, profiles, proposal_tests, sessions, threadstate


class FeedbackSlackTest(BotTestCase):
    KEY = "C9:200.1"

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(config, ADMIN_CHANNEL_ID="C9", ADMIN_USER_IDS={"U9", "U8"}))
        self.enterContext(mock.patch.object(config, "ALLOWED_USER_IDS", {"U1", "U9"}))
        self.enterContext(mock.patch.multiple(
            feedback, STATE_FILE=self.folder / "pending.json", WORKTREE=self.folder / "worktree",
            REPOSITORY=self.folder / "local.git", ROOT_DIR=self.folder,
            GITHUB_TOKEN="", GITHUB_REPO="", _git=mock.Mock(side_effect=AssertionError("git")),
            _api=mock.Mock(side_effect=AssertionError("GitHub")),
        ))
        self.client = mock.Mock()
        self.client.auth_test.return_value = {"bot_id": "B9"}
        self.client.conversations_replies.return_value = {"messages": []}
        self.client.conversations_info.side_effect = lambda channel: {
            "channel": {"id": channel, "is_member": True, "is_private": False, "is_ext_shared": False}}
        self.client.chat_postMessage.side_effect = lambda **kw: {"ok": True, "ts": f"200.{self.client.chat_postMessage.call_count}"}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.org/card"}
        self.client.chat_update.side_effect = lambda **kw: {"ok": True, "channel": kw["channel"], "ts": kw["ts"]}
        self.handle_request = self.bot.handle_request
        self.handle = self.enterContext(mock.patch.object(self.bot, "handle_request"))
        self.start = self.enterContext(mock.patch.object(feedback, "start", side_effect=self.begin))
        self.save = self.enterContext(mock.patch.object(feedback, "approve", return_value={
            "branch": "feedback/test", "commit": "abc",
        }))
        self.diff = "diff --git a/README.md b/README.md\n+表示例 <@U1> ```"
        self.snapshot = self.enterContext(mock.patch.object(feedback, "_snapshot", return_value=("tree", self.diff, [])))

    def set_draft(self, draft):
        feedback.state_file.write(self.folder / "state-C9.json", {"pending": draft} if draft else {})

    def begin(self, thread=KEY, permalink="", *, remote=False):
        self.set_draft({"thread": thread, "branch": "feedback/test", "remote": remote,
                        "destination": "team/bot" if remote else "", "permalink": permalink})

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

    def test_edits_keep_the_original_session_and_new_proposals_use_the_new_admin_default(self):
        self.begin()
        event = {"channel": "C9", "ts": "200.1", "user": "U9"}
        profile = profiles.load("default", {"work_dir": str(self.folder)})
        threadstate.update(self.KEY, model="haiku", effort="low")
        with (mock.patch.object(config, "ADMIN_MODEL", "astra"),
              mock.patch.object(profiles, "current", return_value=profile),
              mock.patch.object(self.bot.slack_delivery, "post_reply"),
              mock.patch.multiple(self.bot, post_proposal=mock.Mock(),
                                  StatusReporter=mock.Mock(), run_claude=mock.Mock(side_effect=AssertionError)),
              mock.patch.object(self.bot, "run_codex", return_value=("差分", "session-1", False)) as run):
            self.handle_request(self.client, event, "修正して", None, feedback_mode=True)
            config.ADMIN_MODEL = "sol"
            self.handle_request(self.client, event, "手直しして", None, feedback_mode=True)
            self.begin()
            self.handle_request(self.client, event, "新しい案", None, feedback_mode=True)
            self.assertEqual([(c.args[1], c.args[2], c.args[3].effort) for c in run.call_args_list], [
                (None, config.MODELS["astra"]["id"], "medium"),
                ("session-1", config.MODELS["astra"]["id"], "medium"),
                (None, config.MODELS["sol"]["id"], "medium")])
            self.assertEqual(threadstate.get(self.KEY)["model"], "haiku")

    def test_code_proposal_starts_only_on_the_original_admin_card_once(self):
        controls.improvements().propose(self.client, channel="C1", thread="123.4", owner="U1", kind="code",
                                        reason="進捗表示に時間がかかる。", instruction="進捗表示の頻度を調整する。")
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["channel"], "C9")
        self.assertNotIn("thread_ts", posted)
        action = posted["blocks"][-1]["elements"][0]
        for fake in ({"user": "U1"}, {"user": "U8"}, {"channel": "C1"}, {"ts": "200.2"}):
            self.click(action, **fake)
        self.click({**action, "value": "forged"})
        self.start.assert_not_called()
        with mock.patch.object(sessions, "register", side_effect=OSError):
            self.click(action)
        self.assertFalse(feedback.pending())
        self.handle.assert_not_called()
        # 準備前に失敗したときだけ同じカードから再試行できる。
        self.start.side_effect = [{"thread": "C9:1.2", "permalink": "https://example.org/other"}, RuntimeError("private")]
        for busy in (True, False):
            self.click(action)
            self.handle.assert_not_called()
            self.client.chat_update.assert_not_called()
            notice = self.client.chat_postMessage.call_args.kwargs
            self.assertEqual((notice["channel"], notice["thread_ts"]), ("C9", "200.1"))
            self.assertIn("もう一度", notice["text"])
            self.assertEqual("https://example.org/other" in notice["text"], busy)
            self.assertNotIn("private", notice["text"])
        self.start.reset_mock()
        self.start.side_effect = self.begin
        self.client.chat_postMessage.reset_mock()
        self.click(action)
        self.click(action)
        self.start.assert_called_once_with(self.KEY, "https://example.org/card")
        self.client.chat_postMessage.assert_not_called()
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

    def show(self):
        self.bot.post_proposal(self.client, "C9", "200.1", False)

    def card(self):
        return threadstate.get(self.KEY).get("feedback_card")

    def test_only_the_current_button_can_save_the_displayed_change_once(self):
        self.begin()
        self.show()
        controls_post, = self.client.chat_postMessage.call_args_list
        block = controls_post.kwargs["blocks"][0]["text"]
        self.assertEqual((block["type"], block["text"]), ("plain_text", self.diff))
        self.assertNotIn(self.diff, controls_post.kwargs["text"])
        self.assertIn("修正案を破棄", str(controls_post.kwargs["blocks"][-1]))
        self.assertIn("保存先\nローカルの修正用リポジトリ\n\nブランチ\nfeedback/test", controls_post.kwargs["text"])
        action = controls_post.kwargs["blocks"][-1]["elements"][0]
        ts = self.card()["ts"]
        for change in ({"user": "U1"}, {"user": "U8"}, {"channel": "C1"}, {"thread": "199.1"}, {"ts": "190.1"}):
            with self.subTest(click=change):
                self.click(action, **{"ts": ts, **change})
                self.save.assert_not_called()
        self.click({**action, "value": "old-token"}, ts=ts)
        pending = feedback.pending()
        for change in ({"branch": "feedback/another"}, {"review": {"shown": True, "digest": "different"}}):
            with self.subTest(draft=change):
                self.set_draft({**pending, **change})
                self.click(action, ts=ts)
                self.save.assert_not_called()
        self.set_draft(pending)
        with mock.patch.object(self.client, "conversations_info", return_value={
            "channel": {"id": "C9", "is_member": True, "is_ext_shared": True}
        }):
            self.click(action, ts=ts)
        event = {"channel": "C9", "ts": "300.1", "thread_ts": "200.1", "user": "U9"}
        self.bot.route(self.client, event, "承認", "astra")
        self.handle.assert_not_called()
        self.save.assert_not_called()
        self.save.return_value["diff"] = self.diff
        self.click(action, ts=ts)
        self.click(action, ts=ts)
        self.save.assert_called_once()
        self.assertIsNone(self.card())
        self.client.chat_update.assert_called_once()
        updated = self.client.chat_update.call_args.kwargs
        self.assertEqual((updated["channel"], updated["ts"]), ("C9", ts))
        self.assertEqual(updated["blocks"][0]["text"]["text"], self.diff)
        self.assertNotIn("actions", [b["type"] for b in updated["blocks"]])
        self.assertIn("feedback/test", updated["text"])

    def test_question_keeps_the_card_and_edit_replaces_only_the_displayed_version(self):
        self.begin()
        self.show()
        original = self.card()
        action = self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"][0]
        event = {"channel": "C9", "ts": "300.1", "thread_ts": "200.1", "user": "U9"}
        self.bot.route(self.client, event, "影響範囲は？", "astra")
        self.assertEqual("影響範囲は？", self.handle.call_args.args[2])
        self.assertTrue(self.handle.call_args.kwargs["feedback_mode"])
        self.show()
        self.assertEqual(self.card(), original)
        self.assertTrue(feedback.pending()["review"]["shown"])
        self.client.chat_update.assert_not_called()

        self.bot.route(self.client, {**event, "ts": "300.2"}, "説明も直して", "astra")
        self.snapshot.return_value = ("new-tree", self.diff + "\n+追加の説明", [])
        self.show()
        self.client.chat_postMessage.assert_called_once()
        card, = self.client.chat_update.call_args_list
        self.assertIn("追加の説明", str(card.kwargs["blocks"]))
        self.assertEqual(card.kwargs["ts"], original["ts"])
        self.click(action, ts=original["ts"])
        self.click({**action, "action_id": "feedback_reject"}, ts=original["ts"])
        self.save.assert_not_called()
        self.assertTrue(feedback.pending())
        self.click(card.kwargs["blocks"][-1]["elements"][0], ts=original["ts"])
        self.save.assert_called_once()

    def test_unconfirmed_pr_can_be_closed_only_by_the_approver_with_the_new_button(self):
        def interrupted(*, owner):
            self.set_draft({**feedback.pending(), "commit": "abc", "approved_by": owner})
            raise TimeoutError()

        self.enterContext(mock.patch.object(config, "ALLOWED_USER_IDS", {"U8", "U9"}))
        feedback._git.side_effect = ["abc"]
        self.save.side_effect = interrupted
        self.begin(remote=True)
        self.show()
        ts = self.card()["ts"]
        approve, reject = self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"]
        self.click(approve, ts=ts)
        retry, close = self.client.chat_update.call_args.kwargs["blocks"][-1]["elements"]
        self.assertEqual((retry["action_id"], close["action_id"]), ("feedback_approve", "feedback_close"))
        self.assertIn("ブランチを残して", close["text"]["text"])
        self.click(reject, ts=ts)
        self.click({**reject, "action_id": "feedback_close"}, ts=ts)
        self.click(close, ts=ts, user="U8")
        self.assertEqual(feedback.pending()["commit"], "abc")
        with mock.patch.object(self.client, "chat_update", side_effect=TimeoutError()):
            self.click(close, ts=ts)
        self.assertIsNone(feedback.pending())
        self.click(close, ts=ts)
        self.assertIsNone(self.card())
        self.assertIn("feedback/test", self.client.chat_update.call_args.kwargs["text"])
        self.save.assert_called_once_with(owner="U9")
        feedback._api.assert_not_called()

    def test_public_deployment_approval_is_gated_and_confirmed_on_the_original_post(self):
        self.begin(remote=True)
        self.set_draft({**feedback.pending(), "deploy": "public"})
        with mock.patch.object(proposal_tests, "run", side_effect=proposal_tests.TestFailure("テスト失敗")):
            self.show()
        self.assertNotIn("feedback_approve", str(self.client.chat_postMessage.call_args.kwargs))
        with mock.patch.object(proposal_tests, "run"):
            self.show()
        ts = self.card()["ts"]
        approval = self.client.chat_update.call_args.kwargs["blocks"][-1]["elements"][0]
        self.assertIn("公開・マージ・本番反映", approval["text"]["text"])
        self.click(approval, user="U8", ts=ts)
        self.save.assert_not_called()
        plan = self.folder / "plan.json"

        def approve(*, owner, card_ts, confirm, progress):
            confirm()
            progress(7)
            self.set_draft(None)
            feedback.state_file.write(plan, dict(sha="sha", base="base", thread=self.KEY, card=card_ts,
                                                 repo="team/bot", number=7))
            return dict(status="deploying", number=7, url="https://github.com/team/bot/pull/7")

        self.save.side_effect = approve
        with mock.patch.object(deployment, "requested") as restart:
            self.click(approval, ts=ts)
            self.click(approval, ts=ts)
            restart.set.assert_called_once()
        self.save.assert_called_once()
        self.assertIn("マージ済み", self.client.chat_update.call_args.kwargs["text"])
        with mock.patch.multiple(deployment, PLAN=plan, _awaiting=True, _git=mock.Mock(return_value="sha")):
            deployment.connected(self.client)
            self.assertFalse(plan.exists())
            self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], ts)
            self.assertIn("本番に反映", self.client.chat_update.call_args.kwargs["text"])
            # この worker で次の更新が承認された直後に再接続しても、結果を先に通知しない。
            with mock.patch.object(deployment, "_announce") as announce:
                deployment.connected(self.client)
                announce.assert_not_called()

    def test_retry_after_slack_outage_only_displays_the_finished_pr(self):
        self.begin(remote=True)
        self.show()
        ts = self.card()["ts"]
        action = self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"][0]
        self.save.return_value = {"url": "https://example.org/pr/7", "number": 7, "diff": self.diff, "status": "closed"}
        with mock.patch.object(self.client, "chat_update", side_effect=TimeoutError()) as failed:
            self.click(action, ts=ts)
        self.assertIn("結果の表示だけ", self.client.chat_postMessage.call_args.kwargs["text"])
        self.set_draft(None)
        self.click(action, ts=ts)
        self.click(action, ts=ts)
        self.save.assert_called_once()
        self.client.chat_update.assert_called_once_with(**failed.call_args.kwargs)
        self.assertIn("https://example.org/pr/7", failed.call_args.kwargs["text"])
        self.assertIn("未マージで終了", failed.call_args.kwargs["text"])
        self.assertIsNone(self.card())

    def test_unsupported_changes_display_safe_guidance_without_approval_or_retry(self):
        self.begin()
        self.snapshot.side_effect = feedback.UnsupportedChange("template.html は既存ファイルの編集だけが対象です。")
        self.show()
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("template.html", card["text"])
        self.assertEqual([b["action_id"] for b in card["blocks"][-1]["elements"]], ["feedback_reject"])

    def test_failed_inspection_can_only_be_discarded_by_a_current_button(self):
        self.begin()
        self.show()
        original = self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"]
        event = {"channel": "C9", "ts": "300.1", "thread_ts": "200.1", "user": "U9"}
        self.bot.route(self.client, event, "やめて", "astra")
        self.assertTrue(self.handle.call_args.kwargs["feedback_mode"])
        self.assertTrue(feedback.pending())
        self.snapshot.side_effect = RuntimeError("非公開の検査結果")
        self.show()
        card = self.client.chat_update.call_args.kwargs
        self.assertNotIn("非公開", str(card))
        retry, discard = card["blocks"][-1]["elements"]
        self.assertEqual((retry["action_id"], discard["action_id"]), ("feedback_retry", "feedback_reject"))
        for old in original:
            self.click(old, ts=card["ts"])
        self.click({**discard, "action_id": "feedback_approve"}, ts=card["ts"])
        self.assertTrue(feedback.pending())
        self.save.assert_not_called()
        self.click(discard, ts=card["ts"])
        self.assertIsNone(feedback.pending())
        self.assertIsNone(self.card())

    def test_two_definite_rejections_do_not_block_the_next_proposal(self):
        self.begin()
        self.client.chat_postMessage.side_effect = [
            ConnectionRefusedError(), ConnectionRefusedError(), {"ts": "201.1"}, {"ts": "202.1"}]
        self.show()
        self.assertNotIn("receipt", self.card())
        self.assertNotIn("token", self.card())
        self.show()
        self.client.conversations_replies.assert_not_called()
        self.assertEqual(self.card()["ts"], "202.1")
        self.assertTrue(feedback.pending()["review"]["shown"])
        self.click(self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"][0], ts="202.1")
        self.save.assert_called_once()

    def test_lost_receipt_reuses_only_the_verified_inline_diff(self):
        self.begin()
        self.client.chat_postMessage.side_effect = TimeoutError()

        def history(**kwargs):
            posted = self.client.chat_postMessage.call_args.kwargs
            return {"messages": [dict(posted, ts="203.1", bot_id="B9")]}

        self.client.conversations_replies.side_effect = history
        self.show()
        self.client.chat_postMessage.assert_called_once()
        self.assertTrue(feedback.pending()["review"]["shown"])
        self.click(self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"][0], ts="203.1")
        self.save.assert_called_once()

    def test_unconfirmed_inline_diff_waits_for_redisplay_and_new_approval(self):
        self.begin()
        self.client.chat_postMessage.side_effect = [TimeoutError(), {"ok": True, "ts": "203.1"}]
        self.show()
        self.assertFalse(feedback.pending()["review"]["shown"])
        first, recovery = self.client.chat_postMessage.call_args_list
        self.assertNotIn("feedback_", str(recovery.kwargs))
        self.assertNotIn("token", self.card())
        self.client.conversations_replies.return_value = {"messages": [dict(first.kwargs, ts="202.1", bot_id="B9")]}
        self.bot.post_proposal(self.client, "C9", "200.1", False, refresh=True)
        self.click(first.kwargs["blocks"][-1]["elements"][0], ts="202.1")
        self.save.assert_not_called()
        self.assertTrue(feedback.pending()["review"]["shown"])
        current = self.client.chat_update.call_args.kwargs
        self.assertEqual(current["ts"], "202.1")
        self.click(current["blocks"][-1]["elements"][0], ts="202.1")
        self.save.assert_called_once()

    def test_card_without_the_reviewed_diff_requires_redisplay(self):
        self.begin()
        self.client.chat_postMessage.side_effect = [TimeoutError(), {"ts": "203.1"}, {"ts": "204.1"}]

        def altered(**kwargs):
            posted = self.client.chat_postMessage.call_args.kwargs
            return {"messages": [dict(posted, ts="202.1", bot_id="B9", blocks=posted["blocks"][1:])]}

        with mock.patch.object(self.client, "conversations_replies", side_effect=altered):
            self.show()
        self.assertNotIn("token", self.card() or {})
        self.assertFalse(feedback.pending()["review"]["shown"])
        self.assertIn("差分を再表示", self.client.chat_postMessage.call_args.kwargs["text"])
        event = {"channel": "C9", "ts": "300.1", "thread_ts": "200.1", "user": "U9"}
        self.bot.route(self.client, event, "差分を再表示", "astra")
        self.handle.assert_not_called()
        self.assertTrue(feedback.pending()["review"]["shown"])
        self.click(self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"][1], ts="204.1")
        self.assertIsNone(feedback.pending())

    def test_interrupted_edit_never_becomes_approvable_just_by_redisplaying(self):
        self.begin()
        self.show()
        previous = self.client.chat_postMessage.call_args.kwargs["blocks"][-1]["elements"]
        ts = self.card()["ts"]
        self.snapshot.return_value = ("partial", self.diff + "\n+変更の途中", [])
        with mock.patch.object(self.client, "chat_update", side_effect=TimeoutError()):
            self.bot.post_proposal(self.client, "C9", "200.1", True)
        for button in previous:
            self.click(button, ts=ts)
        self.save.assert_not_called()
        self.assertTrue(feedback.pending())
        event = {"channel": "C9", "ts": "300.1", "thread_ts": "200.1", "user": "U9"}
        self.bot.route(self.client, event, "差分を再表示", "astra")
        latest = self.client.chat_update.call_args.kwargs
        discard, = latest["blocks"][-1]["elements"]
        self.assertEqual(discard["action_id"], "feedback_reject")
        self.click(discard, ts=ts)
        self.assertIsNone(feedback.pending())

    def test_long_diff_is_uploaded_in_full_before_offering_a_pr(self):
        self.begin(remote=True)
        diff = self.diff + "行\n" * config.DIFF_MAX_LEN
        self.snapshot.return_value = ("tree", diff, [])
        self.client.files_upload_v2.return_value = {"ok": True, "files": [{"id": "F1"}]}
        self.show()
        calls = [call[0] for call in self.client.method_calls]
        self.assertLess(calls.index("files_upload_v2"), calls.index("chat_postMessage"))
        upload = self.client.files_upload_v2.call_args.kwargs
        self.assertEqual((upload["channel"], upload["thread_ts"], upload["content"]), ("C9", "200.1", diff))
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("team/bot", posted["text"])
        self.assertIn(upload["filename"], posted["text"])
        self.assertNotIn(diff, str(posted))
        action = posted["blocks"][-1]["elements"][0]
        self.save.assert_not_called()
        self.save.return_value = {"url": "https://example.org/pr/7", "number": 7, "status": "open"}
        ts = self.card()["ts"]
        self.click(action, ts=ts)
        self.save.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_update.assert_called_once()
        updated = self.client.chat_update.call_args.kwargs
        self.assertEqual((updated["channel"], updated["ts"], updated["blocks"]), ("C9", ts, []))
        self.assertIn("https://example.org/pr/7", updated["text"])
        self.assertIn("確認待ち", updated["text"])

    def test_missing_or_failed_upload_never_enables_approval(self):
        self.snapshot.return_value = ("tree", "x" * (config.DIFF_MAX_LEN + 1), [])
        for failure in (TimeoutError(), {"ok": True, "files": []}):
            with self.subTest(response=failure):
                self.begin()
                self.client.files_upload_v2.side_effect = [failure]
                self.show()
                self.assertIsNone(self.card()["digest"])
                self.assertNotIn("feedback_approve", str(self.client.method_calls))
                self.assertFalse(feedback.pending()["review"]["shown"])
