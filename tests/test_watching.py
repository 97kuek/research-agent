"""モデルの判断でスレッドの監視を止め、メンションで再開できることを確かめる。"""

from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from support import KEY, REPLY, SESSION, AssistantTestCase, init

from research_agent.application.ports import ModelResult
from research_agent.domain.watching import UNWATCH_DIRECTIVE, split_directive, unread_from
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.slack import attachments
from research_agent.infrastructure.storage import threadstate, watching


class WatchingTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.replies = {}
        self.received = []
        self.messages = []
        for target, attr, value in (
            (self.assistant, "ALLOWED_USER_IDS", {"U1"}),
            (attachments, "ALLOWED_USER_IDS", {"U1"}),
            (self.assistant, "seen_events", self.assistant.RecentEvents(ttl=86400)),
        ):
            patch = mock.patch.object(target, attr, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.client.conversations_replies.side_effect = lambda **kwargs: [{"messages": list(self.messages)}]
        self.client.reactions_add.side_effect = lambda **kwargs: self._append("added.jsonl", [kwargs["timestamp"], kwargs["name"]])

    def fake_claude(self, prompt, session, model, profile, on_event, env=None):
        self.received.append(prompt)
        super().fake_claude(prompt, session, model, profile, on_event, env)
        for text, (reply, is_error) in self.replies.items():
            if prompt.startswith(text):
                return ModelResult(reply, SESSION, failed=is_error)
        return ModelResult(REPLY, SESSION)

    def _event(self, text, ts, user="U1"):
        event = {"channel": "C1", "ts": ts, "thread_ts": "100.1", "user": user, "text": text}
        self.messages.append(event)
        return event

    def mention(self, text, ts):
        self.assistant.on_mention(self._event(f"<@BOT> {text}", ts), self.client)

    def reply(self, text, ts, user="U1"):
        self.assistant.on_thread_message(self._event(text, ts, user), self.client, mock.Mock(bot_user_id="BOT"))

    def prompts(self):
        return [run["prompt"] for run in self.runs()]

    def stop_watching(self, ts="110.1"):
        self.replies["あとはメモにする"] = (UNWATCH_DIRECTIVE, False)
        self.mention("最初の依頼", "101.1")
        self.reply("あとはメモにする", ts)

    def test_only_an_exact_last_line_stops_watching(self):
        self.assertEqual(split_directive("[[unwatch]]\n"), ("", True))
        self.assertEqual(split_directive("まとめたよ\n\n[[unwatch]]"), ("まとめたよ", True))
        for reply in ("", "`[[unwatch]]`", "[[unwatch]] と書く", "[[unwatch]]\nと書くと止まるよ"):
            self.assertEqual(split_directive(reply), (reply, False))

    def test_model_decides_and_stopping_only_adds_a_check(self):
        self.stop_watching()
        # 再開したセッションにはシステムプロンプトの変更が届かないので、どの依頼にも本文で渡す
        self.assertEqual([run["session"] for run in self.runs()], [None, SESSION])
        for prompt in self.received:
            self.assertEqual(prompt.count(prompts.WATCHING_HINT), 1)
        self.assertEqual(self.posts(), [REPLY])
        self.assertEqual(self._read("added.jsonl")[-1], ["110.1", "white_check_mark"])
        self.reply("loss は 0.32", "120.1")
        self.assertEqual(len(self.runs()), 2)
        self.assertNotIn(["120.1", "eyes"], self._read("added.jsonl"))

    def test_the_same_words_do_nothing_without_the_model_decision(self):
        self.mention("最初の依頼", "101.1")
        self.reply("このログは見なくていいよ、unwatch", "110.1")
        self.reply("続き", "120.1")
        self.assertEqual(len(self.runs()), 3)

    def test_old_measurement_tags_do_not_interfere_with_pause(self):
        self.mention("最初の依頼", "101.1")
        for i, suffix in enumerate(("[[interaction:other]]\n[[unwatch]]", "[[unwatch]]\n[[interaction:other]]")):
            self.replies["まとめて"] = ("まとめたよ\n" + suffix, False)
            self.mention("まとめて", f"11{i}.1")
            self.assertEqual(self.posts()[-1], "まとめたよ")
            self.assertEqual(threadstate.get(KEY)["unwatched_at"], f"11{i}.1")

    def test_reply_is_posted_without_the_directive(self):
        self.replies["まとめて"] = (f"まとめたよ\n{UNWATCH_DIRECTIVE}", False)
        self.mention("まとめて、あとは見なくていい", "101.1")
        self.assertEqual(self.posts(), ["まとめたよ"])
        self.assertTrue(watching.paused(KEY, "102.1"))

    def test_error_reply_does_not_stop_watching(self):
        self.replies["まとめて"] = (f"エラー\n{UNWATCH_DIRECTIVE}", True)
        self.mention("まとめて", "101.1")
        self.assertFalse(watching.paused(KEY, "102.1"))

    def test_mention_resumes_with_the_unwatched_posts_of_allowed_users_once(self):
        self.stop_watching()
        self.reply("lr を 0.001 に変えた\nseed は 3", "120.1")
        self.reply("ほかの人の投稿", "121.1", user="U2")
        self.client.conversations_replies.reset_mock()
        self.mention("ここまでを分析して", "130.1")
        self.client.conversations_replies.assert_called_once_with(channel="C1", ts="100.1", oldest="110.1", latest="130.1", limit=200)
        prompt = self.prompts()[-1]
        self.assertIn("- lr を 0.001 に変えた\n  seed は 3", prompt)
        for text in ("ほかの人の投稿", "あとはメモにする", "最初の依頼"):
            self.assertNotIn(text, prompt)
        self.assertEqual(self.runs()[-1]["session"], SESSION)
        self.reply("続き", "140.1")
        self.assertTrue(self.prompts()[-1].startswith("続き"))
        self.assertNotIn("lr を 0.001", self.prompts()[-1])

    def test_unwatched_posts_are_kept_until_a_request_succeeds(self):
        self.stop_watching()
        self.reply("loss は 0.32", "120.1")
        self.replies["分析して"] = ("失敗", True)
        self.mention("分析して", "130.1")
        self.reply("もう一度", "140.1")
        self.assertIn("loss は 0.32", self.prompts()[-1])
        self.assertIsNone(threadstate.get(KEY)["unread_from"])

    def test_unreadable_thread_is_reported_and_retried(self):
        self.stop_watching()
        self.reply("loss は 0.32", "120.1")
        with mock.patch.object(attachments, "unread", side_effect=OSError):
            self.mention("分析して", "130.1")
        self.assertIn(prompts.UNREAD_FAILED, self.prompts()[-1])
        self.reply("もう一度", "140.1")
        self.assertIn("loss は 0.32", self.prompts()[-1])

    def test_note_posted_while_the_model_decides_is_kept_for_later(self):
        self.mention("最初の依頼", "101.1")
        self.replies["あとはメモにする"] = (UNWATCH_DIRECTIVE, False)
        with ThreadPoolExecutor(max_workers=1) as pool:
            queued = []

            def post_note(on_event):
                init(on_event)
                if not queued:
                    queued.append(pool.submit(self.reply, "loss は 0.32", "111.1"))
                    while "111.1" not in threadstate.get(KEY).get("turns", {}):
                        if queued[0].done():
                            break

            self.during_claude = post_note
            self.reply("あとはメモにする", "110.1")
            queued[0].result(timeout=5)
        self.assertEqual(len(self.runs()), 2)
        self.assertNotIn(["111.1", "white_check_mark"], self._read("added.jsonl"))
        self.assertEqual(threadstate.get(KEY)["turns"], {})
        self.mention("分析して", "130.1")
        self.assertIn("loss は 0.32", self.prompts()[-1])

    def test_queued_note_is_still_skipped_after_restart(self):
        self.stop_watching()
        turn = {"prompt": "loss は 0.32", "model": "opus", "user": "U1", "thread_reply": True}
        self.assistant.resume_thread(KEY, {"120.1": turn})
        self.assertEqual(len(self.runs()), 2)

    def test_mention_during_the_decision_wins_over_the_older_request(self):
        watching.mention(KEY, "112.1")
        watching.pause(KEY, "110.1")
        self.assertTrue(watching.paused(KEY, "111.1"))
        self.assertFalse(watching.paused(KEY, "113.1"))
        self.assertEqual(unread_from(threadstate.get(KEY), "112.1"), "110.1")

    def test_requests_before_the_stop_and_approval_buttons_still_run(self):
        self.stop_watching()
        self.request("承認された操作", ts="125.1")
        self.assertEqual(self.prompts()[-1].split("\n")[0], "承認された操作")
        self.assertFalse(watching.paused(KEY, "109.1"))
        self.assertTrue(watching.paused(KEY, "126.1"))
        self.assertEqual(threadstate.get(KEY)["unread_from"], "110.1")

    def test_mentioned_stop_request_stays_stopped(self):
        self.stop_watching()
        self.mention("あとはメモにする", "130.1")
        self.assertTrue(watching.paused(KEY, "131.1"))
        self.assertEqual(threadstate.get(KEY)["unread_from"], "130.1")

    def test_long_notes_keep_the_newest_and_say_what_was_omitted(self):
        self.messages = [{"ts": f"{n}.1", "user": "U1", "text": f"{n}" * 10} for n in (120, 121, 122)]
        with mock.patch.object(attachments, "UNREAD_TOTAL_LEN", 70):
            text = attachments.unread(self.client, "C1", "100.1", "110.1", "130.1")
        self.assertEqual(text.splitlines()[1:], [attachments.UNREAD_OMITTED, "- " + "121" * 10, "- " + "122" * 10])
