"""通常の会話から提案を作り、Slack の確認を経て反映する。"""

import json
import tomllib
from dataclasses import replace
from unittest import mock

from test_turns import BotTestCase
from src import claude, codex, config, controls, feedback, profiles, request_tools, sessions, threadstate


class ControlsTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.client.chat_postMessage.side_effect = lambda **kwargs: {"ts": f"200.{self.client.chat_postMessage.call_count}"}
        self.profile = profiles.load("default", {"work_dir": str(self.folder)})
        self.owner = "U1"
        self.enterContext(mock.patch.object(self.bot, "ALLOWED_USER_IDS", {self.owner, "U2"}))
        self.enterContext(mock.patch.object(config, "ADMIN_CHANNEL_ID", "C9"))
        self.enterContext(mock.patch.object(config, "ADMIN_USER_IDS", {"U9"}))
        self.enterContext(mock.patch.object(config, "SCHEDULE_TIMEZONE", "Asia/Tokyo"))
        self.enterContext(mock.patch.object(sessions, "SESSIONS_FILE", self.folder / "sessions.json"))
        self.enterContext(mock.patch.object(self.bot, "StatusReporter"))
        self.enterContext(mock.patch.object(self.bot, "seen_events", set()))
        self.enterContext(mock.patch.object(profiles, "for_channel", return_value=self.profile))
        self.schedule = dict(task="実験ごとの結果を集計する", cron="0 8 * * 1-5", lead_minutes=10)
        self.runs = []

    def request(self, name, args, ts="100.1", model="astra", failed=False):
        def run(prompt, session, model, profile, on_event, env):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            self.runs.append((prompt, profile, context))
            if name:
                self.assertFalse(request_tools._call(directory, context, name, args)["isError"])
            return "応答", None, failed
        with mock.patch.object(self.bot, "run_codex", run), mock.patch.object(self.bot, "run_claude", run):
            self.bot.on_mention({"user": self.owner, "channel": "C1", "ts": ts, "thread_ts": "100.1",
                                 "text": f"<@BOT> {model} いつもの集計、見やすくしてほしい"}, self.client)
        self.assertFalse(self.runs[-1][1].request_dir.exists())

    def press(self, number=-1, *, owner="U1", channel="C1", thread="100.1", confirm=True, token=None):
        posted = self.client.chat_postMessage.call_args_list[number].kwargs
        selected = posted["blocks"][-1]["elements"][0 if confirm else 1]
        timestamp = self.client.chat_postMessage.call_args_list.index(self.client.chat_postMessage.call_args_list[number])
        body = {"user": {"id": owner}, "channel": {"id": channel}, "message": {"thread_ts": thread, "ts": f"200.{timestamp+1}"},
                "actions": [{**selected, "value": token or selected["value"]}]}
        ack = mock.Mock()
        self.bot.on_schedule(ack, body, self.client)
        ack.assert_called_once()

    def tasks(self):
        return controls.store().list("U1", "C1", "100.1")

    def test_both_engines_attach_the_report_to_the_same_thread_and_preserve_earlier_files(self):
        link = "https://example.slack.com/files/U1/F1"
        self.client.conversations_info.return_value = {"channel": {"id": "C1", "is_member": True}}
        self.enterContext(mock.patch.object(profiles, "from_info", return_value=self.profile))
        self.client.files_upload_v2.return_value = {"ok": True, "files": [{"id": "F1", "permalink": link}]}
        args = dict(title="検証", summary="変化あり", body="## 結果\n\n結果の詳細")
        for index, model in enumerate(("astra", "opus")):
            self.request("create_report", args, f"101.{index}", model)
            upload = self.client.files_upload_v2.call_args.kwargs
            self.assertEqual((upload["channel"], upload["thread_ts"]), ("C1", "100.1"))
            self.assertIn("結果の詳細", upload["file"].decode())
            text = self.client.chat_postMessage.call_args.kwargs["text"]
            self.assertIn(link, text)
            self.assertIn("変化あり", text)
            self.assertIn("create_report", self.runs[-1][1].prompt)
            self.assertNotIn("結果の詳細", text)
        self.request("create_report", args, "101.3", failed=True)
        self.assertEqual(self.client.files_upload_v2.call_count, 2)
        self.assertEqual(len(list((self.folder / "outbox/100.1/sent").glob("*.html"))), 2)

    def test_channel_change_holds_report_and_other_attachments(self):
        folder = self.folder / "outbox/100.1"
        folder.mkdir(parents=True)
        (folder / "data.csv").write_text("sample")
        self.client.conversations_info.return_value = {"channel": {"id": "C1", "is_member": True}}
        with mock.patch.object(profiles, "from_info", return_value=replace(self.profile, work_dir=self.folder / "other")):
            self.request("create_report", dict(title="検証", summary="変化あり", body="## 結果"))
        self.client.files_upload_v2.assert_not_called()
        self.assertTrue((folder / "held/data.csv").exists())
        text = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("保留", text)
        self.assertNotIn("変化あり", text)

    def test_only_owner_can_confirm_the_exact_card_once(self):
        self.request("schedule_task", self.schedule)
        self.assertIn("いつもの集計", self.runs[0][0])
        self.assertIn("月〜金曜 8:00", str(self.client.chat_postMessage.call_args))
        for kwargs in [{"owner": "U2"}, {"owner": "U9"}, {"thread": "101.1"}, {"channel": "C2"}, {"token": "wrong"}]:
            self.press(**kwargs)
        self.assertFalse(self.tasks())
        self.press()
        self.press()
        job, = self.tasks()
        self.assertEqual((job["model"], job["timezone"], job["lead_minutes"]), ("astra", "Asia/Tokyo", 10))
        self.client.chat_update.assert_called_once()

    def test_schedule_edit_pause_resume_and_delete(self):
        self.request("schedule_task", self.schedule)
        self.press()
        job = self.tasks()[0]["id"]
        self.request("schedule_task", {**self.schedule, "job_id": job, "cron": "0 10 * * 1"}, "100.2", "opus")
        self.press()
        self.assertEqual(self.tasks()[0]["model"], "opus")
        self.assertEqual(self.tasks()[0]["cron"], "0 10 * * 1")
        for i, action in enumerate(("pause", "resume", "delete"), 3):
            self.request("manage_task", {"job_id": job, "action": action}, f"100.{i}")
            self.press()
            self.assertEqual([r["active"] for r in self.tasks()], [] if action == "delete" else [int(action == "resume")])

    def test_replaced_cancelled_and_error_turns_do_not_register(self):
        self.request("schedule_task", self.schedule)
        self.request("schedule_task", self.schedule, "100.2")
        self.press(1)
        self.press(confirm=False)
        self.press()
        self.request("schedule_task", self.schedule, "100.3", failed=True)
        self.assertFalse(self.tasks())
        self.assertFalse(threadstate.get(self.KEY)["schedule_cards"])

    def test_improvement_requires_admin_and_applies_to_both_models(self):
        rule = "実験ごとの表を先頭に置く。"
        self.request("propose_improvement", {"reason": "数字を比較したい", "instruction": rule})
        card = self.client.chat_postMessage.call_args_list[1].kwargs
        self.assertEqual(card["channel"], "C9")
        self.assertNotIn("いつもの集計", str(card))
        button = card["blocks"][-1]["elements"][0]
        for user in ("U1", "U9"):
            self.assertFalse(controls.improvements().instructions("C1"))
            body = {"user": {"id": user}, "channel": {"id": "C9"}, "message": {"ts": "200.2"}, "actions": [button]}
            self.bot.on_improvement(mock.Mock(), body, self.client)
        for ts, model in [("100.2", "opus"), ("100.3", "sol")]:
            self.request(None, {}, ts, model)
            self.assertIn(rule, self.runs[-1][1].prompt)
        self.assertFalse(controls.improvements().instructions("C2"))

    def test_no_proposal_by_keyword_or_quoted_text(self):
        self.request(None, {})
        self.assertFalse(self.tasks())
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn("schedule_cards", threadstate.get(self.KEY))

    def test_research_tools_request_a_default_without_changing_the_current_model(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        self.client.conversations_replies.return_value = {"messages": [{"user": self.owner, "text": "依頼"}]}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.org/thread"}
        with (mock.patch.object(profiles, "for_channel", return_value=research),
              mock.patch.object(controls.model_updates, "request", return_value="提案済み") as change):
            self.request("propose_default_model", {"model": "gpt-6.3-sol"})
        change.assert_called_once_with(self.client, "C1", "gpt-6.3-sol")
        self.assertEqual(threadstate.get(self.KEY)["model"], "astra")
        self.assertIn("propose_default_model", self.runs[-1][1].prompt)
        self.assertIn("propose_experiment", self.runs[-1][1].prompt)

    def test_default_change_only_affects_new_threads_without_an_explicit_model(self):
        research = profiles.load("research", {"work_dir": str(self.folder), "model": "sol"})
        self.client.conversations_replies.return_value = {"messages": []}
        with (mock.patch.object(profiles, "for_channel", return_value=research),
              mock.patch.object(self.bot, "run_codex", return_value=("応答", None, False)) as run,
              mock.patch.object(controls.model_updates, "default_for", side_effect=["sol", "astra", "astra"])):
            for ts, thread in (("100.1", "100.1"), ("100.2", "100.1"), ("200.1", "200.1")):
                self.bot.on_mention({"user": self.owner, "channel": "C1", "ts": ts, "thread_ts": thread,
                                     "text": "<@BOT> 条件を比べて"}, self.client)
        self.assertEqual([call.args[2] for call in run.call_args_list],
                         [config.MODELS[m]["id"] for m in ("sol", "sol", "astra")])

    def test_both_providers_can_finish_the_same_figure_in_its_original_thread(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        target = controls.scope(research)
        experiment = dict(channel="C1", owner=self.owner, title="比較", scope=target, phase="sent", code=0,
                          command="python train.py", figure={"kind": "line", "labels": [["accuracy", "%"]]})
        threadstate.update(self.KEY, experiment=experiment)
        paper = {"venue": "Test", "width_mm": 85, "font_pt": 8}
        self.client.conversations_replies.return_value = {"messages": []}
        with (mock.patch.object(profiles, "for_channel", return_value=research),
              mock.patch.object(self.bot.experiments, "publish_figure", return_value="添付しました") as publish):
            for ts, model in [("100.1", "opus"), ("100.2", "astra")]:
                self.request("prepare_paper_figure", paper, ts, model)
                prompt, profile, context = self.runs[-1]
                self.assertTrue(context["paper"])
                self.assertIn("prepare_paper_figure", profile.prompt)
                self.assertIn("accuracy", prompt)
                publish.assert_called_with(self.client, self.KEY, self.owner, target, paper)
            self.assertEqual(publish.call_count, 2)
            self.owner = "U2"
            self.request(None, {}, "100.3")
            self.assertFalse(self.runs[-1][2]["paper"])
            self.assertNotIn("prepare_paper_figure", self.runs[-1][1].prompt)

    def test_only_advertise_configured_tools_in_both_providers(self):
        for index, (model, channel) in enumerate([("sol", ""), ("opus", ""), ("sol", "C9"), ("opus", "C9")]):
            with self.subTest(model=model, channel=channel), mock.patch.object(config, "ADMIN_CHANNEL_ID", channel):
                self.request(None, {}, ts=f"100.{index+1}", model=model)
                _, profile, context = self.runs[-1]
                self.assertEqual("propose_improvement" in profile.prompt, context["improvements"])
                self.assertEqual(context["improvements"], bool(channel))
                self.assertIn("schedule_task", profile.prompt)

    def test_feedback_only_receives_shared_persona_and_edit_instructions(self):
        research = profiles.load("research")
        editing = feedback.profile(research)
        self.assertIn(profiles.persona(), editing.prompt)
        self.assertIn(str(feedback.WORKTREE), editing.prompt)
        self.assertEqual(editing.work_dir, editing.edit_dir)
        self.assertIn("差分", editing.prompt)
        self.assertIn("EXPERIMENTS.sqlite3", research.prompt)
        self.assertNotIn("EXPERIMENTS.sqlite3", editing.prompt)
        self.assertNotIn("schedule_task", editing.prompt)
        self.assertNotIn("propose_improvement", editing.prompt)

    def test_tools_use_isolated_python_and_no_slack_token(self):
        profile = replace(self.profile, request_dir=self.folder)
        with mock.patch.object(codex, "CODEX_BIN", "/bin/true"):
            cmd = codex.command("astra", profile, None)
        options = tomllib.loads("\n".join(cmd[i+1] for i, arg in enumerate(cmd) if arg == "-c"))
        server = options["mcp_servers"]["requests"]
        self.assertEqual(set(server["tools"]), set(request_tools.NAMES))
        with mock.patch.object(claude, "stream", return_value=0) as run:
            claude.run_claude("test", None, "opus", profile, lambda e: None)
        argv = run.call_args.args[0]
        entry = json.loads(argv[argv.index("--mcp-config")+1])["mcpServers"]["requests"]
        self.assertEqual(entry["args"], ["-I", "-m", "src.request_tools", str(self.folder)])
        self.assertEqual(server["args"], entry["args"])
        self.assertNotIn("SLACK_BOT_TOKEN", config.CLI_ENV)
