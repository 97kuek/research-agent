"""研究スレッドのセッションを、安全に引き継げる区切りで更新する。"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import mock

from support import KEY, SESSION, AssistantTestCase

from research_agent.application import turn
from research_agent.application.ports import ModelResult, SessionNotFound
from research_agent.application.usage import Tokens
from research_agent.domain.sessions import renewal_due
from research_agent.infrastructure.cli import runner
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.slack import replies
from research_agent.infrastructure.storage import approvals, experiments, profiles, research, sessions, threadstate

WEEK_LATER = "604900.1"


class SessionTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.profile = profiles.load("research", {"work_dir": str(self.folder / "work")})
        self.profile.work_dir.mkdir()
        (self.profile.work_dir / "RESEARCH.md").write_text("現在の方針")
        self.enterContext(mock.patch.object(research, "RUNTIME_DIR", self.folder))
        self.client.conversations_replies.return_value = [{"messages": [
            {"ts": "100.1", "bot_id": "B1", "text": "前回の結果"},
            {"ts": "100.2", "user": "U2", "text": "別の人の投稿"},
            {"ts": WEEK_LATER, "bot_id": "B1", "text": "現在の投稿"},
        ]}]
        threadstate.update(KEY, brief={"title": "試験", "url": "url"})
        self.seed()

    def seed(self):
        sessions.SESSIONS_FILE.write_text(json.dumps({KEY: {"backend": "claude", "claude": "old", "seen": {"claude": "100.1"}}}))

    def test_report_reaches_the_original_session_once_after_posting(self):
        self.client.chat_postMessage.return_value = {"ts": "150.1"}
        self.client.conversations_replies.return_value[0]["messages"].insert(
            2, {"ts": "150.1", "bot_id": "B1", "text": "比較結果は42"}
        )
        with mock.patch.object(experiments, "delivery", return_value={}):
            replies.post(self.client, "C1", "100.1", "比較結果は42", report_key=KEY + ":101.1")
        self.assertEqual(sessions.load()[KEY]["seen"], {"claude": "100.1", "report": "150.1"})
        self.request("この差はなぜ？")
        self.request("詳しく", ts="201.1")
        first, second = self.runs()
        self.assertEqual(first["session"], "old")
        self.assertEqual(first["prompt"].count("比較結果は42"), 1)
        self.assertNotIn("前回の結果", first["prompt"])
        self.assertNotIn("比較結果は42", second["prompt"])
        self.client.conversations_replies.assert_called_once()

    def test_failed_post_does_not_record_a_report(self):
        self.client.chat_postMessage.side_effect = TimeoutError
        with mock.patch.object(experiments, "delivery", return_value={}), self.assertRaises(TimeoutError):
            replies.post(self.client, "C1", "100.1", "結果", report_key=KEY + ":101.1")
        self.assertEqual(sessions.load()[KEY]["seen"], {"claude": "100.1"})

    def test_first_post_supplies_the_title_and_continuation_skips_it(self):
        event = {"channel": "C1", "user": "U1", "ts": "900.1", "text": "<@BOT> 相談"}
        with mock.patch("research_agent.infrastructure.slack.conversation.ALLOWED_USER_IDS", {"U1"}):
            self.dispatch.run_turn(self.client, event, "相談", "opus")
            self.dispatch.run_turn(self.client, {**event, "ts": "900.2", "thread_ts": "900.1"}, "続けて", "opus")
        first, second = self.runs()
        self.assertIn("題：相談", first["prompt"])
        self.assertNotIn("題：", second["prompt"])
        self.assertIn(prompts.WATCHING_HINT, second["system"])
        self.assertIn(prompts.EXPERIMENT_COMMANDS_HINT, second["system"])
        self.assertNotIn(prompts.EXPERIMENT_COMMANDS_HINT, second["prompt"])
        self.client.conversations_replies.assert_not_called()
        self.client.chat_getPermalink.assert_not_called()

    def test_turn_start_and_end_each_read_state_once(self):
        with mock.patch.object(threadstate, "_load", wraps=threadstate._load) as read:
            with threadstate.record_turn(KEY, "202.1", user="U1"):
                self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_count, 2)
        self.assertEqual(threadstate.get(KEY)["turns"], {})

    def test_week_old_legacy_session_hands_off_only_previous_messages_and_notes(self):
        self.assertFalse(renewal_due(sessions.load()[KEY], "claude", "604900.0999"))
        self.request(ts=WEEK_LATER)
        run = self.runs()[0]
        self.assertIsNone(run["session"])
        for text in ("前回の結果", "現在の方針", "元の依頼", "題：試験"):
            self.assertIn(text, run["prompt"])
        for text in ("別の人の投稿", "現在の投稿"):
            self.assertNotIn(text, run["prompt"])
        self.assertEqual(sessions.get(KEY), SESSION)
        self.assertNotIn("replies", sessions.load()[KEY])

    def test_long_active_session_stays_with_the_cli(self):
        sessions.save(KEY, "other", "sol")
        for i in range(25):
            sessions.mark_seen(KEY, "opus", str(101 + i))
        self.assertFalse(renewal_due(sessions.load()[KEY], "claude", "200"))
        self.request()
        self.assertEqual(self.runs()[0]["session"], "old")
        self.assertEqual(sessions.get(KEY, "sol"), "other")

    def test_continuation_reads_session_once_and_rechecks_at_save(self):
        with mock.patch.object(research, "prompt_context", wraps=research.prompt_context) as encode:
            self.request()
            encode.assert_called_once()
        with mock.patch.object(sessions, "load", wraps=sessions.load) as read:
            self.request(ts="201.1")
            self.assertEqual(read.call_count, 2)
        self.assertNotIn("replies", sessions.load()[KEY])

    def test_waiting_turn_uses_session_and_attachments_saved_by_the_turn_ahead(self):
        ready = Event()
        path = self.folder / "pending.txt"
        path.touch()
        cli = self.enterContext(mock.patch.object(runner, "run_claude", wraps=self.fake_claude))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with turn.thread_lock(KEY):
                self.enterContext(mock.patch.object(sessions, "for_turn", side_effect=lambda *args, read=sessions.for_turn: ready.set() or read(*args)))
                waiting = pool.submit(self.request)
                self.assertTrue(ready.wait(timeout=5))
                sessions.save(KEY, "latest")
                threadstate.update(KEY, attachment_paths=[str(path)])
            waiting.result(timeout=5)
        self.assertEqual(self.runs()[0]["session"], "latest")
        self.assertIn(path, cli.call_args.args[3].attachment_access)

    def test_unchanged_backend_is_not_rewritten(self):
        with mock.patch.object(sessions, "_write", wraps=sessions._write) as write:
            self.assertEqual(sessions.select_model(KEY, "sonnet"), "sonnet")
            write.assert_not_called()
            sessions.select_model(KEY, "sol")
            write.assert_called_once()

    def test_only_changed_notes_are_sent_and_deletions_are_explicit(self):
        rules = self.profile.work_dir / "AGENTS.md"
        rules.write_text("引き継ぐ原則")
        self.request()
        self.request()
        rules.write_text("修正済みの原則")
        self.request()
        rules.write_text("")
        self.request()
        initial, same, changed, removed = [r["prompt"] for r in self.runs()]
        first, second, third, _ = [r["context"] for r in self._read("traces.jsonl")]
        self.assertEqual(first["notes_sent_chars"], first["notes_full_chars"])
        self.assertEqual(second["session"], "continued")
        self.assertEqual(second["notes_sent_chars"], 0)
        self.assertGreater(third["notes_sent_chars"], 0)
        self.assertLess(third["notes_sent_chars"], third["notes_full_chars"])
        self.assertIn("引き継ぐ原則", initial)
        self.assertNotIn("引き継ぐ原則", same)
        self.assertNotIn("現在の方針", same)
        self.assertIn("修正済みの原則", changed)
        self.assertNotIn("現在の方針", changed)
        self.assertIn('"rules": ""', removed)
        self.assertNotIn("現在の方針", sessions.SESSIONS_FILE.read_text())

    def test_generated_workspace_uses_native_rules_at_start_and_sends_later_changes(self):
        research.initialize(self.profile.work_dir)
        path = self.profile.work_dir / "AGENTS.md"
        path.write_text("起動時に読む原則")
        with mock.patch.object(runner, "run_codex", return_value=ModelResult("回答", "new")) as cli:
            self.request(model="sol")
            self.assertNotIn("起動時に読む原則", cli.call_args.args[0])
            path.write_text("新しい原則")
            self.request(model="sol", ts="201.1")
            self.assertIn("新しい原則", cli.call_args.args[0])

    def test_continuation_uses_the_existing_cli_session_without_slack_history(self):
        self.request()
        self.client.conversations_replies.assert_not_called()

    def test_partial_history_never_replaces_full_history_for_recovery(self):
        from research_agent.infrastructure.slack import messages

        read = self.client.conversations_replies
        read.side_effect = [[{"messages": [{"ts": "102.1"}]}], [{"messages": [{"ts": "100.1"}, {"ts": "102.1"}]}]]
        with messages.turn_history():
            messages.read_thread_messages(self.client, "C1", "100.1", "101.1", "103.1")
            all_posts = messages.read_thread_messages(self.client, "C1", "100.1", None, "103.1")
            self.assertEqual(len(all_posts), 2)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(read.call_args_list[0].kwargs["oldest"], "101.1")
            self.assertIsNone(read.call_args_list[1].kwargs["oldest"])

    def test_switch_reuses_each_backends_notes_and_recovery_restores_them(self):
        self.request()
        with mock.patch.object(runner, "run_codex", return_value=ModelResult("回答", "codex")) as codex:
            self.request(model="sol")
            self.request(model="astra")
            self.assertIn("現在の方針", codex.call_args_list[0].args[0])
            self.assertNotIn("現在の方針", codex.call_args_list[1].args[0])
        self.request()
        self.assertNotIn("現在の方針", self.runs()[-1]["prompt"])
        self.request(resumed=True)
        self.assertIn("現在の方針", self.runs()[-1]["prompt"])
        with mock.patch.object(runner, "run_claude", side_effect=[SessionNotFound(), ModelResult("回答", "new")]) as cli:
            self.request()
            self.assertNotIn("現在の方針", cli.call_args_list[0].args[0])
            self.assertIn("現在の方針", cli.call_args_list[1].args[0])
            self.assertIn("前回の結果", cli.call_args_list[1].args[0])

    def test_first_switch_sends_history_once_and_preserves_attachments(self):
        from research_agent.infrastructure.slack import attachments, handoff
        self.client.conversations_replies.return_value = [{"messages": [
            {"ts": "100.2", "user": "U1", "text": "以前の条件"},
            {"ts": "100.3", "user": "U1", "text": "この表を使う", "files": [{"id": "F1", "name": "a.csv"}]},
            {"ts": "100.4", "user": "U2", "text": "権限のない投稿"},
            {"ts": "100.5", "bot_id": "B1", "text": "以前の返信"},
        ]}]
        with (mock.patch.object(attachments, "ALLOWED_USER_IDS", {"U1"}),
              mock.patch.object(attachments, "ATTACHMENTS_DIR", self.folder),
              mock.patch.object(handoff, "ALLOWED_USER_IDS", {"U1"}),
              mock.patch.object(runner, "run_codex", return_value=ModelResult("回答", "codex")) as cli):
            path = attachments.saved_path("C1", "100.3", {"id": "F1", "name": "a.csv"})
            path.parent.mkdir(parents=True)
            path.touch()
            self.request(model="sol")
        prompt, _, _, profile, *_ = cli.call_args.args
        for line in ("以前の条件", "この表を使う", "以前の返信", str(path)):
            self.assertEqual(prompt.count(line), 1, line)
        self.assertIn(path, profile.attachment_access)
        self.assertNotIn("権限のない投稿", prompt)
        self.client.conversations_replies.assert_called_once()

    def test_switch_back_includes_changed_and_deleted_notes(self):
        self.request()
        with mock.patch.object(runner, "run_codex", return_value=ModelResult("回答", "codex")):
            self.request(model="sol")
        (self.profile.work_dir / "RESEARCH.md").write_text("## 今の問い\n新しい方針")
        self.request()
        prompt = self.runs()[-1]["prompt"]
        self.assertIn("新しい方針", prompt)
        self.assertIn('"research": ""', prompt)

    def test_missing_session_restores_own_replies_only_and_reuses_thread_read(self):
        self.client.conversations_replies.return_value[0]["messages"].extend([
            {"ts": "100.4", "bot_id": "B2", "user": "U1", "text": "他のアプリ"},
            {"ts": "100.5", "bot_id": "B1", "text": "前回の図", "files": [{"name": "plot.png"}]},
        ])
        with mock.patch.object(runner, "run_claude", side_effect=[SessionNotFound(), ModelResult("回答", "new")]) as cli:
            self.request()
        prompt = cli.call_args_list[1].args[0]
        self.assertEqual(prompt.count("前回の結果"), 1)
        self.assertEqual(prompt.count("元の依頼"), 1)
        self.assertIn("plot.png", prompt)
        self.assertNotIn("他のアプリ", prompt)
        self.assertNotIn("別の人の投稿", prompt)
        self.client.conversations_replies.assert_called_once()

    def test_unknown_bot_is_excluded_even_when_identity_lookup_fails(self):
        self.client.auth_test.side_effect = RuntimeError()
        with mock.patch.object(runner, "run_claude", side_effect=[SessionNotFound(), ModelResult("回答", "new")]) as cli:
            self.request()
        self.assertNotIn("前回の結果", cli.call_args_list[1].args[0])
        self.assertIn("現在の方針", cli.call_args_list[1].args[0])

    def test_failure_does_not_hide_a_note_update(self):
        self.request()
        (self.profile.work_dir / "RESEARCH.md").write_text("更新した問い")
        with mock.patch.object(runner, "run_claude", return_value=ModelResult("失敗", SESSION, failed=True)):
            self.request()
        self.request()
        self.assertIn("更新した問い", self.runs()[-1]["prompt"])

    def test_token_usage_does_not_force_new_sessions(self):
        self.during_claude = lambda emit: emit({"type": "usage", "tokens": Tokens(130000, 1, 900000)})
        self.request()
        self.request()
        self.assertEqual(self.runs()[-1]["session"], SESSION)
        self.assertNotIn("new_tokens", sessions.load()[KEY])

    def check_continuation(self, **options):
        self.seed()
        self.request(ts=WEEK_LATER, **options)
        self.assertEqual(self.runs()[-1]["session"], "old")

    def test_preserves_active_work_and_recovery(self):
        self.check_continuation(resumed=True)
        self.check_continuation(approval="approved")
        with mock.patch.object(approvals, "pending", return_value=[{"id": "1"}]):
            self.check_continuation()
        experiments.STATE_FILE.write_text(json.dumps({KEY + ":101": {"notified": False}}))
        self.check_continuation()
        experiments.STATE_FILE.write_text("{}")
        threadstate.update(KEY, plan={"tasks": {"1": {"status": "in_progress", "subject": "調査"}}})
        self.check_continuation()

    def test_remaining_steps_do_not_prevent_renewal(self):
        threadstate.update(KEY, plan={"title": "残りの手順", "tasks": {"1": {"status": "pending", "subject": "確認"}}})
        self.request(ts=WEEK_LATER)
        self.assertIsNone(self.runs()[0]["session"])

    def test_preserves_session_without_notes_or_history(self):
        with mock.patch.object(research.Notes, "context", return_value={}):
            self.check_continuation()
        self.client.conversations_replies.side_effect = RuntimeError()
        self.check_continuation()

    def test_blank_templates_do_not_consume_context(self):
        work = self.profile.work_dir
        (work / "RESEARCH.md").unlink()
        research.initialize(work)
        notes = research.Notes(self.profile, "C1", "U1")
        self.assertFalse(any(notes.conversation_context().values()))
        with (work / "RESEARCH.md").open("a") as stream:
            stream.write("比較条件を決める")
        self.assertIn("比較条件を決める", notes.conversation_context()["research"])
        notes.research.write_text("# 研究の現在地\n\n## 今の問い\n\n## 未解決の課題\n")
        self.assertFalse(any(notes.conversation_context().values()))
        notes.research.write_text("## 分かったこと\n結果あり\n## 判断の履歴\n\n<details>古い方針</details>")
        context = notes.conversation_context()
        self.assertIn("結果あり", context["decisions"])
        self.assertNotIn("古い方針", context["research"])

    def test_long_context_shortens_only_history_and_not_decisions(self):
        note = "## 合意事項\n評価上限7回\n## その他\n" + "詳細\n"*2000
        (self.profile.work_dir / "RESEARCH.md").write_text(note)
        notes = research.Notes(self.profile, "C1", "U1")
        full, short = notes.context(), notes.conversation_context()
        self.assertEqual(short["decisions"], full["decisions"])
        self.assertIn("評価上限7回", short["decisions"])
        self.assertGreater(len(full["research"]), 3000)
        self.assertEqual(short["research"], "")
        self.assertNotIn("詳細", str(short))

    def test_long_note_keeps_the_agreement_and_only_sends_its_changes(self):
        path = self.profile.work_dir / "RESEARCH.md"
        for limit in (9, 12, 12, None):
            policy = f"## 合意事項\n上限{limit}回\n" if limit else ""
            path.write_text("昔の結果\n" * 1500 + policy + "## その他\n" + "詳細\n" * 2400)
            self.request()
        first, changed, same, removed = [r["prompt"] for r in self.runs()]
        self.assertIn("上限9回", first)
        self.assertIn("上限12回", changed)
        self.assertNotIn("昔の結果", changed)
        self.assertNotIn("上限12回", same)
        self.assertIn('"decisions": ""', removed)

    @mock.patch("research_agent.infrastructure.slack.handoff.ALLOWED_USER_IDS", {"U1"})
    def test_long_reply_does_not_bury_allowed_user_constraints(self):
        self.client.conversations_replies.return_value[0]["messages"].extend([
            {"ts": "101.1", "user": "U1", "text": "予算上限は20分"},
            {"ts": "102.1", "bot_id": "B1", "text": "ログ" * 5000 + "中断した"},
        ])
        self.request(ts=WEEK_LATER)
        prompt = self.runs()[0]["prompt"]
        self.assertIn("予算上限は20分", prompt)
        self.assertIn("中断した", prompt)
        self.assertNotIn("別の人の投稿", prompt)

    @mock.patch("research_agent.infrastructure.slack.handoff.ALLOWED_USER_IDS", {"U1"})
    def test_long_user_message_does_not_break_history_limit(self):
        from research_agent.infrastructure.slack import handoff
        self.client.conversations_replies.return_value = [{"messages": [
            {"ts": "101.1", "user": "U1", "text": "上限20分" + "記録" * 8000 + "更新は不要"},
        ]}]
        history = handoff.conversation(self.client, "C1", "100.1", None, "102.1")
        self.assertLessEqual(len(history), handoff.THREAD_HISTORY_MAX_LEN)
        self.assertIn("上限20分", history)
        self.assertIn("更新は不要", history)

    def test_unavailable_notes_do_not_imply_approval(self):
        with mock.patch.object(research.Notes, "context", side_effect=ValueError):
            self.request()
        self.assertIn("研究メモを取得できなかった", self.runs()[0]["prompt"])

    def test_lost_research_session_identifies_missing_history(self):
        self.client.conversations_replies.return_value = [{"messages": []}]
        with mock.patch.object(runner, "run_claude", side_effect=[SessionNotFound("old"), ModelResult("回答", "new")]) as cli:
            self.request()
        self.assertIn("引き継げる会話がない", cli.call_args_list[1].args[0])
