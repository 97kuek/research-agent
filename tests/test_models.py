"""Slack の呼び分けから CLI の選択とセッション再開まで。外部 API は使わない。"""

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from bot_case import BotTestCase
from src import approvals, config, controls, profiles, request_tools, research_memory, sessions, threadstate


class ModelSelectionTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.context = SimpleNamespace(bot_user_id="B1")
        self.profile = profiles.load("default", {"work_dir": str(self.folder), "model": "Opus"})
        self.enterContext(mock.patch.object(config, "ALLOWED_USER_IDS", {"U1"}))
        self.enterContext(mock.patch.object(self.bot.feedback, "pending", return_value=None))
        self.enterContext(mock.patch.object(self.bot.slack_delivery, "post_reply", return_value="300.1"))
        self.lookup = self.enterContext(mock.patch.object(profiles, "current", return_value=self.profile))
        self.claude = self.enterContext(mock.patch.object(self.bot, "run_claude", return_value=("答え", "C", False)))
        self.codex = self.enterContext(mock.patch.object(self.bot, "run_codex", return_value=("答え", "X", False)))

    def mention(self, ts, text, thread="100.1", user="U1", **extra):
        event = {"channel": "C1", "ts": ts, "user": user, "thread_ts": thread, "text": "<@B1> " + text, **extra}
        self.bot.on_mention(event, self.client, self.context)

    def reply(self, ts, text, thread="100.1"):
        self.bot.on_thread_message(
            {"channel": "C1", "ts": ts, "user": "U1", "thread_ts": thread, "text": text}, self.client, self.context,
        )

    def watch_action(self, enabled):
        def run(prompt, resume, model, profile, on_event, env):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            request_tools._call(directory, context, "set_thread_watch", {"enabled": enabled})
            return "返信の範囲", "session", False
        return run

    def test_watch_only_completions_require_a_successful_turn_on_both_clis(self):
        from src import claude, codex

        def stream(cmd, prompt, cwd, env, receive, **options):
            self.watch_action(False)(*runner.call_args.args)
            if code is None:
                raise subprocess.TimeoutExpired("cli", 1800)
            receive(event)
            return code

        self.enterContext(mock.patch.object(codex, "CODEX_BIN", "/bin/true"))
        self.codex.side_effect = codex.run_codex
        self.claude.side_effect = claude.run_claude
        for i, (cli, name, runner, event) in enumerate((
            (codex, "astra", self.codex, {"type": "turn.completed"}),
            (claude, "opus", self.claude, {"type": "result", "subtype": "success", "result": ""}),
            (claude, "opus", self.claude, {"type": "result", "subtype": "error_max_turns", "is_error": False}),
        ), 1):
            for j, code in enumerate((0, 1, None)):
                thread = f"20{i}.{j}"
                expected = code == 0 and event.get("subtype", "success") == "success"
                with self.subTest(event=event, code=code), mock.patch.object(cli, "stream", stream):
                    runner.reset_mock()
                    self.mention(thread, f"{name} これ以降は呼ぶまで見なくていいよ", thread=thread)
                    state = threadstate.get(f"C1:{thread}")
                    runner.assert_called_once()
                    self.assertEqual(state.get("mentions_only", False), expected)
                    reply = self.bot.slack_delivery.post_reply.call_args.args[3]
                    self.assertEqual("メンション" in reply, expected)

    def test_mentions_only_survives_provider_changes_until_explicit_resume(self):
        self.mention("100.1", "astra 質問", thread=None)
        self.codex.side_effect = self.watch_action(False)
        self.reply("100.2", "ここからは必要な時に呼ぶね")
        self.assertTrue(threadstate.get(self.KEY)["mentions_only"])
        self.assertEqual(sessions.get(self.KEY)["codex"]["id"], "session")
        self.client.reset_mock()
        self.bot.slack_delivery.post_reply.reset_mock()
        with mock.patch.object(self.bot.attachments, "download") as download:
            self.reply("100.3", "続き")
            self.bot.on_thread_message({"channel": "C1", "ts": "100.4", "user": "U1", "thread_ts": "100.1",
                                        "subtype": "file_share", "files": [{"id": "F1"}]}, self.client, self.context)
            download.assert_not_called()
        self.client.assistant_threads_setStatus.assert_not_called()
        self.bot.slack_delivery.post_reply.assert_not_called()
        self.assertEqual(self.codex.call_count, 2)
        with mock.patch.object(self.bot.attachments, "earlier") as earlier:
            self.mention("100.5", "opus これだけ教えて")
            earlier.assert_not_called()
        self.assertIn("メンション時のみ", self.claude.call_args.args[3].prompt)
        self.reply("100.6", "他の人への質問")
        self.claude.assert_called_once()
        sessions.register("C1:90.1")
        self.reply("100.7", "別のスレッド", thread="90.1")
        self.assertEqual(self.claude.call_count, 2)
        self.claude.side_effect = self.watch_action(True)
        self.mention("101.1", "また自動で返事して")
        self.assertFalse(threadstate.get(self.KEY)["mentions_only"])
        self.claude.side_effect = None
        self.reply("100.8", "遅れて届いた投稿")
        self.assertEqual(self.claude.call_count, 3)
        self.reply("101.2", "次の質問")
        self.assertEqual(self.claude.call_count, 4)

    def test_queued_automatic_reply_rechecks_after_the_thread_lock(self):
        sessions.register(self.KEY)
        queued = threading.Event()
        original = threadstate.turn

        def enqueue(*args, **kwargs):
            queued.set()
            return original(*args, **kwargs)

        with mock.patch.object(threadstate, "turn", enqueue):
            with self.bot.thread_lock(self.KEY):
                worker = threading.Thread(target=self.reply, args=("101.1", "続き"))
                worker.start()
                self.assertTrue(queued.wait(3))
                threadstate.update(self.KEY, mentions_only=True)
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(threadstate.get(self.KEY)["turns"], {})
        self.claude.assert_not_called()
        self.bot.slack_delivery.post_reply.assert_not_called()
        self.assertNotIn(self.KEY, self.bot._thread_locks)

    def test_duplicate_delivery_across_workers_and_cache_eviction(self):
        event = dict(channel="C1", user="U1", ts="101.1", thread_ts="100.1")
        with mock.patch.object(threadstate, "get", side_effect=OSError), self.assertRaises(OSError):
            self.bot.accept(event)
        with mock.patch.object(self.bot, "RECENT_EVENT_LIMIT", 2), ThreadPoolExecutor(4) as workers:
            self.assertEqual(sum(workers.map(self.bot.accept, [event] * 4)), 1)
            with threadstate.turn(self.KEY, event["ts"]):
                for ts in ("102.1", "103.1"):
                    self.assertTrue(self.bot.accept(dict(event, ts=ts)))
                self.assertEqual(len(self.bot._seen_events), 2)
                self.assertFalse(self.bot.accept(event))
            self.assertTrue(self.bot.accept(dict(event, channel="C2")))
        with mock.patch.object(threadstate.time, "time", return_value=200), threadstate.edit(self.KEY) as state:
            for i in range(101, 125):
                threadstate.record_delivery(state, f"{i}.1", "reply", "sent")
        self.bot._seen_events.clear()
        self.assertFalse(self.bot.accept(event))
        with threadstate.edit(self.KEY) as state:
            threadstate.record_delivery(state, "999999.1", "reply", "sent")
            self.assertEqual(len(state["deliveries"]), 20)

    def test_replacement_file_and_correction_arrive_before_answer(self):
        report = self.folder / "正しい資料.pptx"
        report.touch()
        def download(event, _):
            if event.get("files"):
                receiving.set()
                release.wait(5)
                return [(report, "pptx")]
            return []
        self.enterContext(mock.patch.object(self.bot.attachments, "download", side_effect=download))
        check = self.bot._has_followups
        def waiting(key, ts):
            checking.set()
            return check(key, ts)
        self.enterContext(mock.patch.object(self.bot, "_has_followups", waiting))
        for model, runner, thread in (("astra", self.codex, "101.1"), ("opus", self.claude, "102.1")):
            key = f"C1:{thread}"
            start, ready = threading.Event(), threading.Event()
            receiving, release, checking = threading.Event(), threading.Event(), threading.Event()
            out = self.folder / "outbox" / f"reply-C1-{thread}"
            out.mkdir(parents=True)
            def run(prompt, resume, *args):
                if not resume:
                    (out / "初稿.md").write_text("古い内容")
                    start.set()
                    ready.wait(5)
                    return "古い回答", "session", False
                return "改訂版", "session", False
            runner.side_effect = run
            self.bot.slack_delivery.post_reply.reset_mock()
            with self.subTest(model=model), ThreadPoolExecutor(3) as workers:
                first = workers.submit(self.mention, thread, model + " 報告の骨子を考えて", None)
                self.assertTrue(start.wait(5))
                event = dict(channel="C1", user="U1", ts=thread+"1", thread_ts=thread, files=[{}])
                second = workers.submit(self.bot.on_thread_message, event, self.client, self.context)
                self.assertTrue(receiving.wait(5))
                third = workers.submit(self.reply, thread+"2", "間違えたこれだ", thread)
                for _ in range(300):
                    if thread+"2" in threadstate.get(key)["turns"]:
                        break
                    time.sleep(0.01)
                ready.set()
                self.assertTrue(checking.wait(5))
                release.set()
                for future in (first, second, third):
                    future.result(timeout=5)
                self.assertEqual(runner.call_count, 2)
                prompt, resume, _, profile, *_ = runner.call_args.args
                self.assertEqual(resume, "session")
                self.assertIn(report, profile.attachments)
                self.assertLess(prompt.index(report.name), prompt.index("間違えたこれだ"))
                self.assertTrue((out / "held" / "初稿.md").is_file())
                self.bot.slack_delivery.post_reply.assert_called_once()
                self.assertEqual(self.bot.slack_delivery.post_reply.call_args.args[3], "改訂版")
                state = threadstate.get(key)
                self.assertFalse(state["turns"])
                self.assertIn([str(report), "U1"], state["context"]["files"])
                self.assertEqual(state["context"]["last_ts"], thread+"2")
                self.bot._seen_events.clear()
                self.assertFalse(self.bot.accept(event))

    def test_seven_models_and_effort(self):
        for index, (name, runner, model) in enumerate([
            ("Astra", self.codex, "gpt-6.3-astra"), ("SOL", self.codex, "gpt-6.2-sol"),
            ("Luna", self.codex, "gpt-6-luna"), ("Terra", self.codex, "gpt-6.1-terra"),
            ("Opus", self.claude, "opus"), ("Haiku", self.claude, "haiku"), ("Sonnet", self.claude, "sonnet"),
        ]):
            with self.subTest(name=name):
                self.mention(f"200.{index}", f"{name} --high\nOpus と Sol を比較して")
                prompt, _, actual, profile, _, _ = runner.call_args.args
                self.assertEqual((prompt.splitlines()[0], actual, profile.effort), ("Opus と Sol を比較して", model, "high"))
                self.assertNotIn("TaskCreate", profile.prompt)
                self.assertNotIn("CLAUDE_CODE_ENABLE_TODO_TOOLS", runner.call_args.args[5])

    def test_mention_selects_one_model_for_the_whole_request_even_with_old_skill_settings(self):
        self.lookup.return_value = profiles.load("research", dict(work_dir=str(self.folder), model="astra"))
        self.client.conversations_replies.return_value = {"messages": []}
        threadstate.update("_skill_models:T1:U1", settings={
            "scientific-figures": {"model": "opus", "effort": "high"},
            "literature-review": {"model": "sol", "effort": "high"},
        })
        for index, (text, runner, model, effort, question) in enumerate([
            ("Opusで図にして", self.claude, "opus", "medium", "図にして"),
            ("Opusでもう一度", self.claude, "opus", "medium", "もう一度"),
            ("Opusでもっと見やすくして", self.claude, "opus", "medium", "もっと見やすくして"),
            ("Opusできるだけ短く答えて", self.claude, "opus", "medium", "できるだけ短く答えて"),
            ("Opusではじめからお願い", self.claude, "opus", "medium", "はじめからお願い"),
            ("Opusで、前のをやり直して", self.claude, "opus", "medium", "前のをやり直して"),
            ("Opus これどう思う？", self.claude, "opus", "medium", "これどう思う？"),
            ("Opusですぐ調べて", self.claude, "opus", "medium", "すぐ調べて"),
            ("Opus highできれいに作図して", self.claude, "opus", "high", "きれいに作図して"),
            ("Ｓｏｌで 調べて", self.codex, "sol", "medium", "調べて"),
            ("opus high 調べて", self.claude, "opus", "high", "調べて"),
            ("sol high 図にして", self.codex, "sol", "high", "図にして"),
            ("Opusではどう？", self.codex, "astra", "medium", "Opusではどう？"),
            ("Opusでないと難しい？", self.codex, "astra", "medium", "Opusでないと難しい？"),
            ("Opusで試した方がいい？", self.codex, "astra", "medium", "Opusで試した方がいい？"),
            ("Opusで試した方がいい？\n理由も教えて", self.codex, "astra", "medium", "Opusで試した方がいい？"),
            ("Opusで試した方が\nいい？", self.codex, "astra", "medium", "Opusで試した方が"),
            ("Opusでの結果と比較", self.codex, "astra", "medium", "Opusでの結果と比較"),
            ("OpusではなくSolで", self.codex, "astra", "medium", "OpusではなくSolで"),
            ("Opusです。", self.codex, "astra", "medium", "Opusです。"),
            ("OpusでなくSolで", self.codex, "astra", "medium", "OpusでなくSolで"),
            ("「Opusで」の意味は？", self.codex, "astra", "medium", "「Opusで」の意味は？"),
        ], 1):
            with self.subTest(text=text), mock.patch("src.memory.workspace_id", return_value="T1"):
                self.mention(f"201.{index}", text, thread=None)
                prompt, _, actual, profile, *_ = runner.call_args.args
                self.assertEqual((actual, profile.effort), (config.MODELS[model]["id"], effort))
                self.assertEqual(prompt.splitlines()[0], question)
                self.assertIn("scientific-figures", profile.prompt)
                self.assertIn("literature-review", profile.prompt)
                self.assertNotIn("run_skill", profile.prompt)
                self.assertEqual(self.codex.call_count + self.claude.call_count, index)
        self.assertFalse({"run_skill", "manage_skill_model"} & set(request_tools.NAMES))

    def test_model_and_effort_changes_persist_only_in_this_thread(self):
        self.mention("100.1", "astra", thread=None)
        self.claude.assert_not_called()
        self.codex.assert_not_called()
        self.assertIn("Astra", self.client.chat_postMessage.call_args.kwargs["text"])
        self.reply("100.2", "ひとつめ")
        self.assertEqual(self.codex.call_args.args[:3], ("ひとつめ", None, "gpt-6.3-astra"))
        self.mention("100.3", "Opus HIGH")
        self.assertIn("Opus (high)", self.client.chat_postMessage.call_args.kwargs["text"])
        self.reply("100.4", "テスト")
        self.assertEqual(self.claude.call_args.args[3].effort, "high")
        self.mention("100.5", "Astra 続き")
        self.assertEqual(self.codex.call_args.args[1], "X")
        self.assertEqual(self.codex.call_args.args[3].effort, "high")
        self.mention("100.6", "--low")
        self.reply("100.7", "次")
        self.assertEqual(self.codex.call_args.args[3].effort, "low")
        question = "別の質問 --high の意味"
        self.mention("200.1", question, thread=None)
        self.assertEqual(self.claude.call_args.args[:3], (question, None, "opus"))
        self.assertEqual(self.claude.call_args.args[3].effort, "medium")

    def test_live_channel_defaults_and_thread_choice_are_distinct_on_resume(self):
        # 最初の実行が既定を読んだ直後に承認が確定しても、古い既定で上書きしない。
        with mock.patch.object(self.bot.model_updates, "defaults_for", return_value=("opus", "medium")) as defaults:
            self.mention("99.1", "要約して", thread=None)
            defaults.return_value = ("astra", "high")
            self.reply("99.2", "続きをお願い", thread="99.1")
            self.assertEqual(self.codex.call_args.args[2], config.MODELS["astra"]["id"])
            self.assertEqual(self.codex.call_args.args[3].effort, "high")
        with mock.patch.object(self.bot.model_updates, "defaults_for", return_value=("astra", "high")) as defaults:
            self.mention("100.1", "sol low 既定と今のモデルは？", thread=None)
            current = self.codex.call_args.args[3].turn_input("")
            self.assertIn("チャンネルの既定　gpt-6.3-astra（high）", current)
            self.assertIn("今回の実行　gpt-6.2-sol（low）", current)
            defaults.return_value = ("opus", "medium")
            self.reply("100.2", "既定は変わった？")
            self.assertEqual(self.codex.call_args.args[1], "X")
            current = self.codex.call_args.args[3].turn_input("")
            self.assertIn("opus（medium）", current)
            self.assertIn("gpt-6.2-sol（low）", current)
            self.mention("100.3", "sonnet 続き")
            self.assertIn("今回の実行　sonnet（low）", self.claude.call_args.args[3].turn_input(""))

    def test_only_intervening_questions_and_answers_cross_providers(self):
        self.claude.return_value = ("仮説は A", "C", False)
        self.mention("100.2", "opus 仮説を立てて")
        self.codex.return_value = ("棄却できない", "X", False)
        self.mention("100.3", "astra $literature-review 調査")
        self.assertIn("仮説を立てて", self.codex.call_args.args[0])
        self.assertIn("仮説は A", self.codex.call_args.args[0])
        self.reply("100.4", "もう一度")
        self.assertEqual(self.codex.call_args.args[0], "もう一度")
        self.mention("100.5", "haiku /literature-review 追加")
        prompt, resume = self.claude.call_args.args[:2]
        self.assertEqual(resume, "C")
        self.assertIn("棄却できない", prompt)
        self.assertIn("もう一度", prompt)
        self.assertNotIn("仮説を立てて", prompt)
        self.assertTrue(prompt.startswith("/literature-review 追加"))
        self.assertTrue(self.codex.call_args_list[0].args[0].startswith("$literature-review 調査"))
        self.mention("100.6", "sol 続き")
        self.assertEqual([c.args[1] for c in self.codex.call_args_list], [None, "X", "X"])

    def test_late_parent_correction_reaches_the_next_model_after_the_original_answer(self):
        self.client.conversations_replies.return_value = [{"messages": [
            {"ts": "100.1", "user": "U1", "text": "<@B1> Notion の予定ある？"}]}]
        self.codex.return_value = ("予定が見つかりません", "X", False)
        self.mention("100.2", "astra 反応してる？")
        self.codex.return_value = ("開催期間を調べると3件あります", "X", False)
        self.mention("100.1", "Notion の予定ある？", thread=None)
        self.assertIn("後続の質問", self.codex.call_args.args[0])
        self.mention("100.1", "Notion の予定ある？", thread=None)
        self.assertEqual(self.codex.call_count, 2)
        context = threadstate.get(self.KEY)["context"]
        self.assertEqual(context["last_ts"], "100.2")
        self.assertEqual(context["attachments_through"], "100.2")
        self.mention("100.3", "opus それぞれいつ？")
        prompt = self.claude.call_args.args[0]
        self.assertLess(prompt.index("予定が見つかりません"), prompt.index("3件あります"))

    def test_lost_claude_session_rebuilds_the_thread_even_after_a_model_switch(self):
        path = self.folder / "conditions.txt"
        path.write_text("検索件数")
        with mock.patch.object(self.bot.attachments, "download", return_value=[(path, "text/plain")]):
            self.claude.return_value = ("5件で比べますか？", "C", False)
            self.mention("100.1", "opus 条件を選んで", thread=None)
        # 更新前から続いているスレッドは provider を往復ごとに持たない。
        with threadstate.edit(self.KEY) as state:
            context = state["context"]
            context["provider"] = context["exchanges"][0].pop("provider")

        missing = ("No conversation found", None, True)
        self.claude.side_effect = [missing, ("5件で進めます", "D", False), missing, ("一覧", "E", False)]
        self.reply("100.2", "そうして")
        initial, retry = self.claude.call_args_list[-2:]
        self.assertEqual(initial.args[:2], ("そうして", "C"))
        self.assertIsNone(retry.args[1])
        self.assertIn("5件で比べますか？", retry.args[0])
        self.assertIn(str(path), retry.args[0])
        self.assertEqual(retry.args[3].attachments, (path,))

        self.codex.return_value = ("比較相手は10件です", "X", False)
        self.mention("100.3", "astra 比較相手は？")
        self.mention("100.4", "opus 両方を表にして")
        initial, retry = self.claude.call_args_list[-2:]
        self.assertEqual(initial.args[1], "D")
        self.assertNotIn("5件で進めます", initial.args[0])
        self.assertIn("比較相手は10件です", initial.args[0])
        self.assertIsNone(retry.args[1])
        for text in ("条件を選んで", "5件で進めます", "比較相手は10件です", "両方を表にして", str(path)):
            self.assertEqual(retry.args[0].count(text), 1)
        self.assertEqual(sessions.get(self.KEY)["claude"]["id"], "E")

    def show_review(self, question, *, legacy=False):
        config.ALLOWED_USER_IDS.add("U2")
        self.profile = profiles.load("research", {"work_dir": str(self.folder)})
        self.lookup.return_value = self.profile
        self.client.conversations_replies.return_value = {"messages": []}
        scope = controls.scope(self.profile)
        shown = "101.000003"
        if not legacy:
            self.client.chat_postMessage.return_value = {"ok": True, "channel": "C1", "ts": shown}
            threadstate.update("_research_review:C1", pending=dict(
                owner="U1", scope=scope, question=question, token="review",
                fingerprint=research_memory.fingerprint(research_memory.documents(self.folder))))
        self.mention("100.1", "astra 今日の結果は？", thread=None)
        if legacy:
            threadstate.update(self.KEY, review_questions={"U1": dict(scope=scope, ts=shown, question=question)})
        else:
            self.assertIn(question, self.client.chat_postMessage.call_args.kwargs["text"])
        self.client.chat_postEphemeral.assert_not_called()
        self.assertNotIn(question, self.codex.call_args.args[0])

    def test_old_private_review_stays_with_its_recipient_even_after_switching_models(self):
        question = "正答数は同じでした。検索は5件に戻しますか？"
        self.show_review(question, legacy=True)
        self.reply("101.000002", "表示前の投稿")
        self.assertNotIn(question, self.codex.call_args.args[0])
        self.mention("101.1", "別の人", user="U2")
        self.assertNotIn(question, self.codex.call_args.args[0])
        self.mention("101.2", "astra 別の実験", thread=None)
        self.assertNotIn(question, self.codex.call_args.args[0])
        self.lookup.return_value = replace(self.profile, work_dir=self.folder / "other")
        self.reply("101.25", "別の作業場")
        self.assertNotIn(question, self.codex.call_args.args[0])
        self.lookup.return_value = self.profile
        self.mention("101.3", "opus")
        self.claude.return_value = ("一時的な失敗", None, True)
        self.reply("101.4", "そうして")
        prompt = self.claude.call_args.args[0]
        self.assertEqual(prompt.splitlines()[0], "そうして")
        self.assertIn(question, prompt)
        self.claude.return_value = ("回答", "C", False)
        with mock.patch.object(self.bot.slack_delivery, "post_reply", side_effect=TimeoutError()):
            self.reply("101.45", "もう一度")
        self.assertIn(question, self.claude.call_args.args[0])
        self.reply("101.5", "じゃあ7件なら？")
        self.assertIn(question, self.claude.call_args.args[0])
        self.assertNotIn("review_questions", threadstate.get(self.KEY))
        self.reply("101.6", "続き")
        self.assertEqual(self.claude.call_args.args[1], "C")
        self.assertNotIn(question, self.claude.call_args.args[0])
        self.mention("101.7", "別の参加者の質問", user="U2")
        prompt, resume = self.claude.call_args.args[:2]
        self.assertIsNone(resume)
        self.assertIn("じゃあ7件なら？", prompt)
        self.assertNotIn(question, prompt)
        self.mention("101.8", "元の相談に戻ろう")
        self.assertIn(question, self.claude.call_args.args[0])
        self.mention("101.85", "astra その続き")
        self.assertIn(question, self.codex.call_args.args[0])
        self.mention("101.9", "別の人の続き", user="U2")
        self.assertIsNone(self.codex.call_args.args[1])
        self.assertNotIn(question, self.codex.call_args.args[0])

    def test_thread_review_follows_other_participants_and_models_after_posting(self):
        question = "計測はここで区切りますか？"
        self.show_review(question)
        self.reply("101.000002", "相談より前の投稿")
        self.assertNotIn(question, self.codex.call_args.args[0])
        self.mention("101.1", "別のスレッド", thread=None, user="U2")
        self.assertNotIn(question, self.codex.call_args.args[0])
        self.mention("101.2", "opus そうして", user="U2")
        self.assertIn(question, self.claude.call_args.args[0])
        self.assertNotIn("review_question", threadstate.get(self.KEY))
        self.mention("101.3", "astra その続き")
        prompt = self.codex.call_args.args[0]
        self.assertEqual(prompt.count(question), 1)
        self.assertIn("そうして", prompt)

    def test_review_reply_does_not_reject_a_pending_command_and_buttons_do_not_consume_the_question(self):
        question = "評価の対象を増やしますか？"
        self.show_review(question)
        self.client.chat_postMessage.side_effect = [{"ts": "102.1"}, {"ts": "102.2"}]
        with mock.patch.dict(os.environ, self.codex.call_args.args[-1]):
            first = approvals.request(self.KEY, "git push origin first", "送信")
            self.bot.post_approval_requests(self.client, self.KEY, can_share=lambda: True)
            second = approvals.request(self.KEY, "git push origin second", "送信")
            self.bot.post_approval_requests(self.client, self.KEY, can_share=lambda: True)
        event = {"channel": "C1", "ts": "103.1", "user": "U1", "thread_ts": "100.1"}
        self.codex.reset_mock()
        self.bot.finish_approval(self.client, event, False, [first], "102.1")
        self.codex.assert_not_called()
        self.reply("103.2", "いいえ")
        prompt, resume = self.codex.call_args.args[:2]
        self.assertEqual(resume, "X")
        self.assertEqual(prompt.splitlines()[0], "いいえ")
        self.assertIn(question, prompt)
        self.assertEqual([a["id"] for a in approvals.pending(self.KEY)], [second])
        self.mention("103.3", "他の人", user="U2")
        self.assertEqual(self.codex.call_args.args[1], "X")
        self.assertNotIn(question, self.codex.call_args.args[0])

    def pending_push(self, ts, name, runner):
        self.mention(ts, f"{name} high topic を送って", thread=None)
        env = runner.call_args.args[-1]
        with mock.patch.dict(os.environ, env):
            rid = approvals.request(f"C1:{ts}", "git push origin topic", "push")
        self.bot.post_approval_requests(self.client, f"C1:{ts}", can_share=lambda: True)
        return rid

    def check_pending_questions(self, ts, name, runner, old):
        env = runner.call_args.args[-1]
        self.mention(f"3{ts}", f"{name} high どのブランチ？", thread=ts)
        prompt = runner.call_args.args[0]
        for text in ("どのブランチ？", old, "git push origin topic", "agent-approval --withdraw"):
            self.assertIn(text, prompt)
        for i, answer in enumerate(("はい", "お願いします"), start=1):
            with self.subTest(answer=answer):
                self.reply(f"3{ts}{i}", answer, thread=ts)
                prompt = runner.call_args.args[0]
                self.assertEqual(prompt.splitlines()[0], answer)
                self.assertIn(old, prompt)
                with mock.patch.dict(os.environ, env):
                    self.assertFalse(approvals.consume(f"C1:{ts}", "git push origin topic"))
        self.client.chat_delete.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual([item["id"] for item in approvals.pending(f"C1:{ts}")], [old])

    def test_questions_keep_approval_but_changed_destination_or_content_replaces_it(self):
        cases = (
            ("opus", self.claude, "review", "review に変えて"),
            ("astra", self.codex, "review", "review に変えて"),
            ("opus", self.claude, "topic", "コミットを差し替えたので最新の内容を送って"),
        )
        for i, (name, runner, branch, message) in enumerate(cases, start=1):
            with self.subTest(model=name, branch=branch):
                self.client.reset_mock(side_effect=True)
                self.client.chat_postMessage.side_effect = [{"ts": "200.1"}, {"ts": "4200.2"}]
                ts = f"100.{i}"
                key = f"C1:{ts}"
                old = self.pending_push(ts, name, runner)
                if branch == "topic":
                    # 送信先が同じで、古いボタンが Slack に残っていても押せない。
                    self.client.chat_delete.side_effect = RuntimeError("Slack")
                else:
                    self.check_pending_questions(ts, name, runner, old)
                command = f"git push origin {branch}"

                def change(*args):
                    with mock.patch.dict(os.environ, args[-1]):
                        approvals.withdraw(key, [old])
                        approvals.request(key, command, "push")
                    return "変更", "session", False

                runner.side_effect = change
                try:
                    self.reply(f"4{ts}", message, thread=ts)
                finally:
                    runner.side_effect = None
                self.client.chat_delete.assert_called_once_with(channel="C1", ts="200.1")
                self.assertEqual(self.client.chat_postMessage.call_count, 2)
                new, = approvals.pending(key)
                self.assertNotEqual(new["id"], old)
                self.assertEqual(new["command"], command)
                self.assertEqual(threadstate.get(key)["approval_messages"],
                                 [{"ts": ["4200.2"], "ids": [new["id"]], "owner": "U1"}])

                event = {"channel": "C1", "ts": "5000.1", "user": "U1", "thread_ts": ts}
                runner.reset_mock()
                self.bot.finish_approval(self.client, event, True, [old], "200.1")
                runner.assert_not_called()
                self.assertEqual(approvals.pending(key), [new])
                self.bot.finish_approval(self.client, event, True, [new["id"]], "4200.2")
                runner.assert_called_once()
                self.assertIn(command, runner.call_args.args[0])
                if branch != "topic":
                    self.assertNotIn("git push origin topic", runner.call_args.args[0])

    def test_both_engines_allow_peers_to_chat_without_handling_others_pending_operations(self):
        config.ALLOWED_USER_IDS.add("U2")
        self.client.chat_postMessage.return_value = {"ts": "200.1"}
        for i, (name, runner) in enumerate([("opus", self.claude), ("astra", self.codex)], start=1):
            with self.subTest(name=name):
                ts = f"100.{i}"
                key = f"C1:{ts}"
                rid = self.pending_push(ts, name, runner)
                self.mention(f"300.{i}", "作業について質問", thread=ts, user="U2")
                self.assertEqual(runner.call_args.args[0], "作業について質問")
                self.assertEqual(runner.call_args.args[-1]["AGENT_OWNER"], "U2")
                self.assertEqual([item["id"] for item in approvals.pending(key)], [rid])
                self.mention(f"400.{i}", "宛先は？", thread=ts)
                self.assertIn(rid, runner.call_args.args[0])
                self.assertIn("git push origin topic", runner.call_args.args[0])
                self.client.chat_delete.assert_not_called()

    def test_experiment_parent_is_reused_only_while_the_record_is_readable(self):
        profile = profiles.load("research", {"work_dir": str(self.folder)})
        self.lookup.return_value = profile
        self.enterContext(mock.patch.object(self.bot.attachments, "earlier", return_value=[]))
        config.ALLOWED_USER_IDS.add("U2")
        run = dict(channel="C1", owner="U2", scope=controls.scope(profile), phase="sent", title="実験用の題",
                   command="python compare.py", permalink="https://example.org/parent")
        threadstate.update(self.KEY, experiment=run)
        self.mention("100.2", "opus 結果は？")
        prompt = self.claude.call_args.args[0]
        self.assertIn(run["title"], prompt)
        self.assertIn(run["permalink"], prompt)
        self.assertIn(run["command"], prompt)
        config.ALLOWED_USER_IDS.remove("U2")
        self.reply("100.3", "続き")
        prompt, session = self.claude.call_args.args[:2]
        self.assertIsNone(session)
        for field in ("title", "permalink", "command"):
            self.assertNotIn(run[field], prompt)
        self.client.conversations_replies.assert_not_called()
        self.client.chat_getPermalink.assert_not_called()

    def test_missing_experiment_link_retries_only_the_permalink(self):
        run = dict(channel="C1", owner="U1", scope="lab", title="実験用の題")
        threadstate.update(self.KEY, experiment=run)
        self.client.chat_getPermalink.side_effect = [
            {"channel": "C2", "permalink": "https://example.org/other"},
            {"channel": "C1", "permalink": "https://example.org/parent"},
        ]
        for i in range(3):
            brief = self.bot.thread_brief(self.client, self.KEY, threadstate.get(self.KEY), "lab")
            self.assertIn(run["title"], brief)
            self.assertNotIn("https://example.org/other", brief)
            self.assertEqual("https://example.org/parent" in brief, i > 0)
        self.client.conversations_replies.assert_not_called()
        self.assertEqual(self.client.chat_getPermalink.call_count, 2)

    def test_mention_reuses_the_parent_and_session_only_in_the_same_workspace(self):
        self.lookup.return_value = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(mock.patch.object(self.bot.attachments, "ALLOWED_USER_IDS", {"U1"}))
        self.client.conversations_replies.return_value = [{"messages": [
            {"ts": "100.1", "user": "U1", "text": "比較条件はAとB\n検証は2回"},
            {"ts": "100.2", "user": "U1", "text": "数値はあとで共有"},
        ]}]
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.org/parent"}
        self.mention("100.3", "opus どの条件？")
        self.client.conversations_replies.assert_called_once_with(channel="C1", ts="100.1", latest="100.3", limit=200)
        prompt = self.claude.call_args.args[0]
        self.assertEqual(prompt.count("比較条件はAとB"), 1)
        self.assertIn("検証は2回", prompt)
        self.assertIn("https://example.org/parent", prompt)
        self.assertEqual(threadstate.get(self.KEY)["brief"]["title"], "比較条件はAとB")
        self.lookup.return_value = replace(self.lookup.return_value, work_dir=self.folder / "other")
        with mock.patch.object(self.bot.attachments, "earlier") as earlier:
            self.reply("100.4", "続き")
            earlier.assert_not_called()
        self.lookup.assert_called_with(self.client, "C1")
        prompt, session, _, profile = self.claude.call_args.args[:4]
        self.assertNotIn("比較条件はAとB", prompt)
        self.assertIsNone(session)
        self.assertEqual(profile.work_dir, self.folder / "other")

    def test_parent_lookup_does_not_recover_hidden_or_paused_history(self):
        self.lookup.return_value = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(mock.patch.object(self.bot.attachments, "ALLOWED_USER_IDS", {"U1"}))
        root = {"ts": "100.1", "user": "U1", "text": "非表示の親投稿", "hidden": True}
        self.client.conversations_replies.side_effect = [[{"messages": [root]}], {"messages": [root]}]
        self.mention("100.2", "opus 結果は？")
        self.assertNotIn(root["text"], self.claude.call_args.args[0])
        self.client.conversations_replies.reset_mock()
        threadstate.set_watch(self.KEY, "100.3", enabled=False)
        self.mention("100.4", "opus この質問だけ答えて")
        self.client.conversations_replies.assert_not_called()

    def test_parent_title_is_cached_only_for_permitted_authors(self):
        self.lookup.return_value = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(mock.patch.object(self.bot.attachments, "earlier", return_value=[]))
        self.client.conversations_replies.return_value = {"messages": [{"user": "U2", "text": "親投稿の題\n本文"}]}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.org/parent"}
        self.mention("100.2", "opus 続き")
        self.reply("100.3", "補足")
        for call in self.claude.call_args_list:
            self.assertNotIn("親投稿の題", call.args[0])
            self.assertIn("https://example.org/parent", call.args[0])
        self.client.conversations_replies.assert_called_once_with(channel="C1", ts="100.1", limit=1)
        config.ALLOWED_USER_IDS.add("U2")
        self.reply("100.4", "続き")
        self.reply("100.5", "補足")
        self.assertIn("親投稿の題", self.claude.call_args.args[0])
        self.assertNotIn("本文", self.claude.call_args.args[0])
        config.ALLOWED_USER_IDS.remove("U2")
        self.reply("100.6", "続き")
        self.assertNotIn("親投稿の題", self.claude.call_args.args[0])
        self.assertNotIn("親投稿の題", str(threadstate.get(self.KEY)["brief"]))
        self.assertEqual(self.client.conversations_replies.call_count, 2)
        self.client.chat_getPermalink.assert_called_once_with(channel="C1", message_ts="100.1")

    def test_revocation_starts_new_sessions_and_does_not_grant_old_files(self):
        path = self.folder / "prior.txt"
        config.ALLOWED_USER_IDS.add("U2")
        with mock.patch.object(self.bot.attachments, "earlier", return_value=[("旧投稿", [(path, "text/plain")])]):
            self.mention("100.2", "opus 調べて")
        self.assertIn(path, self.claude.call_args.args[3].attachments)
        config.ALLOWED_USER_IDS.remove("U2")
        self.mention("100.3", "astra 続き")
        self.assertEqual(self.codex.call_args.args[0], "続き")
        self.assertEqual(self.codex.call_args.args[3].attachments, ())
        self.mention("100.4", "opus 結論は？")
        self.assertIsNone(self.claude.call_args.args[1])

    def test_an_unused_grant_cannot_move_between_engines(self):
        self.mention("100.2", "opus 質問")
        old = self.claude.call_args.args[-1]
        with mock.patch.dict(os.environ, old):
            approval = approvals.request(self.KEY, "git push", "承認")
        approvals.approve(self.KEY, [approval], owner="U1", button=True)
        self.mention("100.3", "astra 続き")
        with mock.patch.dict(os.environ, self.codex.call_args.args[-1]):
            self.assertFalse(approvals.consume(self.KEY, "git push"))
        with mock.patch.dict(os.environ, old):
            self.assertTrue(approvals.consume(self.KEY, "git push"))
            self.assertFalse(approvals.consume(self.KEY, "git push"))

    def test_failed_reply_still_presents_the_approval_once(self):
        def ask(prompt, session, model, profile, on_event, env):
            with mock.patch.dict(os.environ, env):
                approvals.request(self.KEY, "git push", "送信")
            return "確認してください", "C", False

        self.claude.side_effect = ask
        self.client.chat_postMessage.return_value = {"ts": "200.1"}
        self.bot.slack_delivery.post_reply.side_effect = TimeoutError()
        self.mention("100.1", "opus 送って", thread=None)
        self.bot.slack_delivery.post_reply.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        item, = threadstate.get(self.KEY)["approval_messages"]
        self.assertEqual(item["ids"], [approvals.pending(self.KEY)[0]["id"]])

    def test_unfinished_files_cannot_follow_a_later_reply(self):
        config.ALLOWED_USER_IDS.add("U2")

        def write(*args):
            outbox = args[3].edit_dir
            outbox.mkdir(parents=True, exist_ok=True)
            (outbox / "unfinished.csv").write_text("確認前")
            return "回答", "C", cli_failed

        self.claude.side_effect = write
        for n, cli_failed in enumerate((True, False)):
            with self.subTest(cli_failed=cli_failed):
                ts = f"100.{n}"
                self.bot.slack_delivery.post_reply.side_effect = None if cli_failed else TimeoutError()
                self.mention(ts, "opus 集計して", thread=None)
                self.bot.slack_delivery.post_reply.side_effect = None
                self.mention(f"200.{n}", "astra 別の質問", thread=ts, user="U2")
                self.client.files_upload_v2.assert_not_called()
                outbox = self.claude.call_args.args[3].edit_dir
                self.assertTrue((outbox / "held/unfinished.csv").exists())
                self.assertNotEqual(outbox, self.codex.call_args.args[3].edit_dir)

    def test_sharing_changed_during_generation_withholds_answer_and_files(self):
        def share(*args):
            outbox = args[3].edit_dir
            outbox.mkdir(parents=True, exist_ok=True)
            (outbox / "private.csv").write_text("内部資料")
            self.lookup.return_value = replace(self.profile, external=True)
            return "内部の回答", "C", False

        self.claude.side_effect = share
        with mock.patch.object(self.bot.slack_delivery, "upload_outbox") as upload:
            self.mention("100.1", "opus 資料をまとめて", thread=None)
            self.bot.slack_delivery.post_reply.assert_not_called()
            upload.assert_not_called()
            self.assertTrue((self.claude.call_args.args[3].edit_dir / "held/private.csv").exists())
        self.claude.side_effect = None
        with mock.patch.object(self.bot.controls, "improvements") as instructions:
            self.mention("100.2", "opus 続き")
            instructions.assert_not_called()
        self.assertIsNone(self.claude.call_args.args[1])
        self.assertNotIn("内部の回答", self.claude.call_args.args[0])
        self.assertNotIn("propose_improvement", self.claude.call_args.args[3].prompt)

    def test_approval_is_invalid_after_workspace_permissions_or_model_change(self):
        for ts, change in [("100.1", {"work_dir": self.folder / "other"}), ("100.2", {"settings": "{}"}),
                           ("100.3", {"model": "sol"})]:
            with self.subTest(change=change):
                key = f"C1:{ts}"
                self.lookup.return_value = self.profile
                self.mention(ts, "opus 送って", thread=None)
                env = self.claude.call_args.args[-1]
                with mock.patch.dict(os.environ, env):
                    rid = approvals.request(key, "git push", "承認")
                self.client.chat_postMessage.return_value = {"ts": "200.1"}
                self.bot.post_approval_requests(self.client, key, can_share=lambda: True)
                if "model" in change:
                    threadstate.update(key, **change)
                else:
                    self.lookup.return_value = replace(self.profile, **change)
                event = {"channel": "C1", "ts": "200.2", "user": "U1", "thread_ts": ts}
                self.claude.reset_mock()
                self.bot.finish_approval(self.client, event, True, [rid], "200.1")
                self.claude.assert_not_called()
                self.codex.assert_not_called()
                self.assertIn("再開しませんでした", self.bot.slack_delivery.post_reply.call_args.args[3])
                with mock.patch.dict(os.environ, env):
                    self.assertFalse(approvals.consume(key, "git push"))

    def test_both_providers_record_usage_without_changing_the_reply(self):
        def claude(prompt, resume, model, profile, on_event, env):
            on_event({"type": "result", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 5,
                      "cache_read_input_tokens": 40, "output_tokens": 2}})
            return "回答", "c1", False

        def codex(prompt, resume, model, profile, on_event, env):
            on_event({"type": "thread.started", "session_id": "T1"})
            on_event({"type": "turn.completed", "usage": {"input_tokens": 55, "cached_input_tokens": 40, "output_tokens": 2}})
            return "回答", "T1", False

        self.claude.side_effect = claude
        self.codex.side_effect = codex
        for ts, selection in [("100.1", "sonnet"), ("100.2", "astra")]:
            self.mention(ts, selection + " high 調査")
            self.assertEqual(self.bot.slack_delivery.post_reply.call_args.args[3], "回答")
            footer = self.bot.slack_delivery.post_reply.call_args.kwargs["footer"]
            self.assertIn(selection.title(), footer)
            self.assertTrue(footer.endswith("(high) / 57 tokens"))
            record = json.loads((self.folder / "usage.jsonl").read_text().splitlines()[-1])
            self.assertEqual((record["effort"], record["total_tokens"]), ("high", 57))
        ids = [json.loads(line)["reply_id"] for line in (self.folder / "usage.jsonl").read_text().splitlines()]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(ids, [call.kwargs["reply_id"] for call in self.bot.slack_delivery.post_reply.call_args_list])
