"""通常の会話から提案を作り、Slack の確認を経て反映する。"""

import json
import subprocess
import sys
import tomllib
from dataclasses import replace
from unittest import mock

from test_turns import BotTestCase
from src import claude, codex, config, controls, feedback, notion, profiles, request_tools, sessions, threadstate


class ControlsTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.client.conversations_info.side_effect = lambda channel: {
            "channel": {"id": channel, "is_member": True, "is_private": False, "is_ext_shared": False}}
        self.client.chat_postMessage.side_effect = lambda **kwargs: {"ts": f"200.{self.client.chat_postMessage.call_count}"}
        self.client.chat_update.side_effect = lambda channel, ts, **kwargs: {"ok": True, "channel": channel, "ts": ts}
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

    def posted_card(self):
        posted = self.client.chat_postMessage
        return {**posted.call_args.kwargs, "ts": f"200.{posted.call_count}"}

    def press(self, card=None, *, owner="U1", channel="C1", thread="100.1", confirm=True, token=None):
        card = card or self.posted_card()
        selected = card["blocks"][-1]["elements"][0 if confirm else 1]
        body = {"user": {"id": owner}, "channel": {"id": channel}, "message": {"thread_ts": thread, "ts": card["ts"]},
                "actions": [{**selected, "value": token or selected["value"]}]}
        ack = mock.Mock()
        self.bot.on_schedule(ack, body, self.client)
        ack.assert_called_once()

    def tasks(self):
        return controls.store().list("U1", "C1", "100.1")

    def connect_notion(self):
        self.experiment_args()
        self.enterContext(mock.patch.multiple(config, RUNTIME_DIR=self.folder, NOTION_TOKENS={"U1": "example"}))
        research = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(mock.patch.object(profiles, "from_info", return_value=research))
        auth = notion.account()
        return auth.bind("U1", "C1", "11111111-1111-4111-8111-111111111111", "論文DB", True, version=auth.version("U1"))

    def test_notion_update_requires_the_original_owner_and_card_once(self):
        binding = self.connect_notion()
        args = {"database": binding.key, "page": "22222222-2222-4222-8222-222222222222", "properties": {"既読": True}}
        with mock.patch.object(notion, "Notion", autospec=True) as connect:
            api = connect.return_value
            api.update.return_value = {"url": "https://www.notion.so/example"}
            self.request("propose_notion_change", args)
            card = self.posted_card()
            self.assertIn("既読", str(card["blocks"]))
            for options in ({"owner": "U2"}, {"token": "invalid"}, {"channel": "C2"}):
                self.press(card, **options)
            self.press({**card, "ts": "300.3"})
            api.update.assert_not_called()
            self.press(card)
            self.press(card)
            api.update.assert_called_once_with(binding.source_id, page=args["page"], properties=args["properties"])
            self.assertIn("更新済み", self.client.chat_update.call_args.kwargs["text"])

    def test_notion_change_and_schedule_cannot_be_approved_after_unbinding(self):
        binding = self.connect_notion()
        self.request("schedule_task", {**self.schedule, "notion": "add:" + binding.key})
        schedule = self.posted_card()
        self.request("propose_notion_change", {"database": binding.key, "page": "2" * 32,
                                               "properties": {"既読": True}}, "100.2")
        change = self.posted_card()
        notion.account().unbind("U1", "C1", binding.key)
        with mock.patch.object(notion, "Notion", autospec=True) as connect:
            self.press(change)
            self.press(schedule)
            connect.return_value.update.assert_not_called()
            self.assertFalse(self.tasks())

    def test_notion_schedule_edits_preserve_grant_and_pending_removal(self):
        grant = "add:" + self.connect_notion().key
        self.request("schedule_task", {**self.schedule, "notion": grant})
        self.assertIn("論文DB", str(self.posted_card()["blocks"]))
        self.press()
        job, = self.tasks()
        self.assertEqual(job["notion"], grant)
        self.request("schedule_task", {"job_id": job["id"], "cron": "0 9 * * *"}, "100.2", "opus")
        self.press()
        self.assertEqual(self.tasks()[0]["notion"], grant)
        self.request("schedule_task", {"job_id": job["id"], "cron": "0 9 * * *", "notion": "none"}, "100.3")
        card = self.posted_card()
        self.request("schedule_task", {"cron": "0 10 * * *"}, "100.4")
        self.assertEqual(self.runs[-1][2]["pending_schedule"]["notion"], "none")
        self.press({**card, **self.client.chat_update.call_args.kwargs})
        job, = self.tasks()
        self.assertEqual((job["notion"], job["cron"]), ("", "0 10 * * *"))

    def test_read_only_tools_receive_scoped_experiment_details_on_demand(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        scope = controls.scope(research)
        self.client.auth_test.return_value = {"user_id": "UBOT", "bot_id": "B1"}
        self.client.conversations_history.return_value = {"messages": [{"user": "U1", "ts": "100.1", "text": "計測"}]}
        self.client.conversations_replies.return_value = {"messages": [{"user": "U1", "ts": "100.1", "text": "計測"}]}
        run = dict(owner=self.owner, channel="C1", scope=scope, question="精度の下限は93%", source_thread="C1:90.1")
        threadstate.update(self.KEY, experiment=run)
        context, _ = controls.prepare(self.folder, self.owner, "C1", "100.1", scope, experiments=True)
        env = {}
        with controls.reader(self.client, "C1", self.owner, self.bot.ALLOWED_USER_IDS, scope, self.folder, context, env):
            if not (self.folder / "reader.sock").is_socket():
                self.skipTest("ローカルソケットを作成できない環境")
            self.client.conversations_info.assert_not_called()
            key = env[request_tools.READER_KEY]
            self.assertNotIn(key, (self.folder / "context.json").read_text())
            self.assertTrue(request_tools._call(self.folder, context, "read_thread", {"thread": self.KEY}, "wrong")["isError"])
            self.client.conversations_info.assert_not_called()
            requests = [("search_slack", {"query": "計測"}), ("read_thread", {"thread": self.KEY}),
                        ("read_thread", {"thread": "C2:100.1"}), ("search_slack", {"query": "計測", "channel": "C2"})]
            lines = [json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                 "params": {"name": name, "arguments": args}}) for i, (name, args) in enumerate(requests)]
            p = subprocess.run([sys.executable, "-I", "-m", "src.request_tools", str(self.folder)],
                               input="\n".join(lines) + "\n", cwd=self.folder, env=env, text=True,
                               capture_output=True, check=True, timeout=15)
            found, response, denied, extra = [json.loads(line) for line in p.stdout.splitlines()]
            self.assertIn(self.KEY, found["result"]["content"][0]["text"])
            result = json.loads(response["result"]["content"][0]["text"])
            self.assertEqual(result["experiment"], {"question": run["question"], "source_thread": "C1:90.1"})
            self.assertTrue(denied["result"]["isError"])
            self.assertIn("error", extra)
            self.client.conversations_replies.assert_called_once()
            threadstate.update(self.KEY, experiment={**run, "scope": "other"})
            output = request_tools._call(self.folder, context, "read_thread", {"thread": self.KEY}, key)
            self.assertNotIn("experiment", json.loads(output["content"][0]["text"]))
            self.assertFalse(request_tools.read_requests(self.folder, context))
        self.assertTrue(request_tools._call(self.folder, context, "read_thread", {"thread": self.KEY}, key)["isError"])

    def test_slack_read_tools_are_scoped_to_the_task(self):
        for context in (None, {"experiments": False, "improvements": False, "timezone": "UTC"}):
            names = {tool["name"] for tool in request_tools._tools(context)}
            self.assertFalse(names.intersection({"search_slack", "read_thread"}))
        context = {"experiments": True, "improvements": False, "timezone": "UTC"}
        chat = {t["name"]: t["inputSchema"] for t in request_tools._tools(context)}
        self.assertIn("search_slack", chat)
        self.assertEqual(chat["read_thread"]["required"], ["thread"])
        report = {t["name"]: t["inputSchema"] for t in request_tools._tools({**context, "report": True})}
        self.assertNotIn("search_slack", report)
        self.assertEqual(report["read_thread"]["required"], [])
        self.assertEqual(report["read_thread"]["properties"], {"after": chat["read_thread"]["properties"]["after"]})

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

    def test_schedule_confirmation_waits_for_lookup_and_rejects_a_changed_workspace(self):
        self.request("schedule_task", self.schedule)
        card = self.posted_card()
        with mock.patch.object(profiles, "for_channel", return_value=None):
            self.press(card)
        self.assertFalse(self.tasks())
        self.client.chat_postEphemeral.assert_called_once()
        self.client.chat_update.assert_not_called()
        self.press(card)
        self.assertEqual(len(self.tasks()), 1)
        self.request("schedule_task", self.schedule, "100.2")
        with mock.patch.object(profiles, "for_channel", return_value=replace(self.profile, work_dir=self.folder / "new")):
            self.press()
            self.assertIn("作業場", self.client.chat_update.call_args.kwargs["text"])
            self.request("list_tasks", {}, "100.3")
        self.assertEqual(self.runs[-1][2]["jobs"], [])
        self.assertEqual(len(self.tasks()), 1)

    def test_schedule_edit_pause_resume_and_delete(self):
        self.request("schedule_task", self.schedule)
        original = self.posted_card()
        self.press()
        job = self.tasks()[0]["id"]
        self.request("schedule_task", {**self.schedule, "job_id": job, "cron": "0 10 * * 1"}, "100.2", "opus")
        self.assertNotEqual(self.posted_card()["ts"], original["ts"])
        self.assertEqual(self.tasks()[0]["cron"], self.schedule["cron"])
        self.press()
        self.assertEqual(self.tasks()[0]["model"], "astra")
        self.assertEqual(self.tasks()[0]["cron"], "0 10 * * 1")
        for i, action in enumerate(("pause", "resume", "delete"), 3):
            self.request("manage_task", {"job_id": job, "action": action}, f"100.{i}")
            self.press()
            self.assertEqual([r["active"] for r in self.tasks()], [] if action == "delete" else [int(action == "resume")])

    def test_schedule_keeps_unspecified_settings_across_conversations(self):
        args = {**self.schedule, "timezone": "UTC", "effort": "high"}
        self.request("schedule_task", args)
        self.press()
        changes = {"job_id": self.tasks()[0]["id"], "task": args["task"], "cron": "0 10 * * 1"}
        self.request("schedule_task", changes, "100.2", "opus")
        self.press()
        job, = self.tasks()
        self.assertEqual((job["model"], job["effort"], job["timezone"], job["lead_minutes"]),
                         ("astra", "high", "UTC", 10))
        self.request("schedule_task", {**changes, "model": "Opus", "effort": "medium"}, "100.3")
        self.assertEqual(self.tasks()[0]["model"], "astra")
        self.press()
        job, = self.tasks()
        self.assertEqual((job["model"], job["effort"]), ("opus", "medium"))

    def test_pending_schedule_time_change_keeps_settings_until_confirmation(self):
        args = {**self.schedule, "timezone": "UTC", "effort": "high"}
        self.request("schedule_task", args)
        original = self.posted_card()
        self.request("schedule_task", {"task": args["task"], "cron": "0 9 * * 1-5"}, "100.2", "opus")
        revised = self.client.chat_update.call_args.kwargs
        self.assertEqual(revised["ts"], original["ts"])
        self.assertEqual(self.runs[-1][2]["pending_schedule"], {**args, "model": "astra"})
        self.press(original)
        self.assertFalse(self.tasks())
        self.press(revised)
        job, = self.tasks()
        self.assertEqual((job["cron"], job["timezone"], job["lead_minutes"], job["model"], job["effort"]),
                         ("0 9 * * 1-5", "UTC", 10, "astra", "high"))

    def test_pending_update_keeps_registered_id_and_uses_the_latest_proposal(self):
        self.request("schedule_task", self.schedule)
        self.press()
        job, = self.tasks()
        update = {**self.schedule, "job_id": job["id"], "timezone": "UTC", "lead_minutes": 25, "model": "opus"}
        self.request("schedule_task", update, "100.2")
        old = self.posted_card()
        self.request("schedule_task", {"cron": "0 11 * * 1"}, "100.3")
        revised = self.client.chat_update.call_args.kwargs
        self.press(old)
        self.assertEqual(self.tasks(), [job])
        self.press(revised)
        changed, = self.tasks()
        self.assertEqual((changed["id"], changed["revision"]), (job["id"], job["revision"] + 1))
        self.assertEqual((changed["cron"], changed["timezone"], changed["lead_minutes"], changed["model"]),
                         ("0 11 * * 1", "UTC", 25, "opus"))

    def test_pending_schedule_requires_same_owner_scope_and_current_revision(self):
        self.request("schedule_task", self.schedule)
        self.press()
        job, = self.tasks()
        self.request("schedule_task", {**self.schedule, "job_id": job["id"], "model": "opus"}, "100.2")
        old = self.posted_card()

        def pending(owner="U1", target=job["scope"]):
            return controls.prepare(self.folder, owner, "C1", "100.1", target)[0].get("pending_schedule")

        self.assertEqual(pending()["job_id"], job["id"])
        self.assertIsNone(pending("U2"))
        self.assertIsNone(pending(target="changed"))
        controls.store().change(job["id"], job["revision"], "U1", "C1", "100.1", "pause", now=0)
        self.assertIsNone(pending())
        self.press(old)
        self.assertEqual(self.tasks()[0]["model"], "astra")

    def test_list_shows_latest_delivery_state_without_the_report_body(self):
        self.request("schedule_task", self.schedule)
        self.press()
        store = controls.store()
        due = self.tasks()[0]["next_at"]
        run = store.claim(due)
        store.complete(run["run_id"], "非公開の本文", due)
        self.request("list_tasks", {}, "100.2")
        listing = self.runs[-1][2]["jobs"]
        self.assertEqual(listing[0]["last_status"], "ready")
        self.assertNotIn("非公開の本文", str(listing))
        store.take_ready(due)
        store.finish(run["run_id"], "sent")
        self.request("list_tasks", {}, "100.3")
        self.assertEqual(self.runs[-1][2]["jobs"][0]["last_status"], "sent")

    def test_schedule_revision_updates_only_the_requesters_pending_card(self):
        self.request("schedule_task", self.schedule)
        old = self.posted_card()
        self.owner = "U2"
        self.request("schedule_task", self.schedule, "100.2")
        other = self.posted_card()
        self.owner = "U1"
        self.request("schedule_task", {**self.schedule, "cron": "0 10 * * 1"}, "100.3")
        self.client.chat_update.assert_called_once()
        revised = self.client.chat_update.call_args.kwargs
        self.assertEqual((revised["channel"], revised["ts"]), ("C1", old["ts"]))
        self.assertIn("10:00", revised["blocks"][0]["text"]["text"])
        self.assertNotEqual(old["blocks"][-1]["elements"][0]["value"], revised["blocks"][-1]["elements"][0]["value"])
        cards = [c for c in self.client.chat_postMessage.call_args_list if c.kwargs["blocks"][-1]["type"] == "actions"]
        self.assertEqual(len(cards), 2)
        self.press(old)
        self.assertFalse(self.tasks())
        self.press(revised)
        self.press(revised)
        self.press(other, owner="U2")
        self.assertEqual([j["cron"] for j in self.tasks()], ["0 10 * * 1"])
        self.assertEqual([j["cron"] for j in controls.store().list("U2", "C1", "100.1")], [self.schedule["cron"]])

    def test_schedule_update_timeout_cannot_register_the_previous_time(self):
        self.request("schedule_task", self.schedule)
        old = self.posted_card()
        self.client.chat_update.side_effect = TimeoutError("private")
        self.request("schedule_task", {**self.schedule, "cron": "0 10 * * 1"}, "100.2")
        notice = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("カードの表示を確認できませんでした", notice)
        self.assertNotIn("private", notice)
        self.press(old)
        self.press(self.client.chat_update.call_args.kwargs)
        self.assertFalse(self.tasks())

    def test_cancelled_and_error_turns_do_not_register(self):
        self.request("schedule_task", self.schedule)
        self.press(confirm=False)
        self.press()
        self.request("schedule_task", self.schedule, "100.2", failed=True)
        self.assertFalse(self.tasks())
        self.assertFalse(threadstate.get(self.KEY)["schedule_cards"])

    def test_improvement_requires_admin_and_applies_to_both_models(self):
        rule = "実験ごとの表を先頭に置く。"
        self.request("propose_improvement", {"kind": "instruction", "reason": "数字を比較したい", "instruction": rule})
        answer, card_post = self.client.chat_postMessage.call_args_list
        self.assertEqual(answer.kwargs["channel"], "C1")
        self.assertIn("応答", answer.kwargs["text"])
        card = card_post.kwargs
        self.assertEqual(card["channel"], "C9")
        self.assertNotIn("いつもの集計", str(card))
        button = card["blocks"][-1]["elements"][0]
        self.assertEqual(button["action_id"], "improvement_source")
        for user in ("U1", "U9"):
            self.assertFalse(controls.improvements().instructions("C1"))
            body = {"user": {"id": user}, "channel": {"id": "C9"}, "message": {"ts": "200.2"}, "actions": [button]}
            self.bot.on_improvement(mock.Mock(), body, self.client)
        for ts, model in [("100.2", "opus"), ("100.3", "sol")]:
            self.request(None, {}, ts, model)
            self.assertIn(rule, self.runs[-1][1].prompt)
        self.assertFalse(controls.improvements().instructions("C2"))

    def test_same_request_can_propose_code_without_editing_or_adding_a_rule(self):
        with mock.patch.object(feedback, "start") as start:
            self.request("propose_improvement", {"kind": "code", "reason": "数字を比較したい",
                                                  "instruction": "集計表を並べ替えるボタンを追加する。"}, model="opus")
            start.assert_not_called()
        self.assertEqual([c.kwargs["channel"] for c in self.client.chat_postMessage.call_args_list], ["C1", "C9"])
        card, = (c.kwargs for c in self.client.chat_postMessage.call_args_list if c.kwargs["channel"] == "C9")
        self.assertEqual([button["action_id"] for button in card["blocks"][-1]["elements"]],
                         ["improvement_code", "improvement_reject"])
        self.assertFalse(controls.improvements().instructions("C1"))

    def test_unsent_improvement_still_warns_the_requester(self):
        self.client.conversations_info.side_effect = TimeoutError()
        self.request("propose_improvement", {"kind": "instruction", "reason": "数字を比較したい",
                                             "instruction": "比較は表で示す。"})
        answer, warning = self.client.chat_postMessage.call_args_list
        self.assertIn("応答", answer.kwargs["text"])
        self.assertEqual(warning.kwargs["channel"], "C1")
        self.assertIn("改善案を送りませんでした", warning.kwargs["text"])

    def test_no_proposal_by_keyword_or_quoted_text(self):
        self.request(None, {})
        self.assertFalse(self.tasks())
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn("schedule_cards", threadstate.get(self.KEY))

    def experiment_args(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(mock.patch.object(profiles, "for_channel", return_value=research))
        self.enterContext(mock.patch.object(profiles, "current", return_value=research))
        self.enterContext(mock.patch.object(config, "ALLOWED_USER_IDS", {self.owner}))
        self.client.conversations_replies.return_value = {"messages": []}
        (self.folder / "compare.py").write_text("print(1)\n")
        return dict(title="二つの設定の精度を比較", command="python compare.py", gpu_index=-1)

    def test_experiment_alone_delivers_only_the_card_and_remembers_its_title(self):
        args = self.experiment_args()
        for ts, model, delivery in (("100.1", "astra", self.client.chat_postMessage),
                                    ("100.2", "opus", self.client.chat_update)):
            with self.subTest(model=model), mock.patch.object(self.bot.ratings, "register") as rate:
                self.request("propose_experiment", args, ts, model)
                delivery.assert_called_once()
                card = delivery.call_args.kwargs
                self.assertEqual(card["text"], args["title"])
                self.assertEqual([b["type"] for b in card["blocks"]], ["section", "actions"])
                self.assertEqual([b["action_id"] for b in card["blocks"][1]["elements"]],
                                 ["experiment_start", "experiment_dismiss", "experiment_details"])
                rate.assert_not_called()
                state = threadstate.get(self.KEY)
                self.assertEqual(state["experiment_cards"][self.owner]["values"]["title"], args["title"])
                self.assertEqual(state["turns"], {})
                self.assertIn(args["title"], state["context"]["exchanges"][-1]["text"])
                self.assertNotIn("応答", state["context"]["exchanges"][-1]["text"])
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(len((self.folder / "usage.jsonl").read_text().splitlines()), 2)

    def test_experiment_keeps_a_separate_answer_before_the_card(self):
        args = self.experiment_args()
        self.request("propose_experiment", {**args, "include_answer": True})
        reply, card = [c.kwargs for c in self.client.chat_postMessage.call_args_list]
        self.assertTrue(reply["text"].startswith("応答"))
        self.assertEqual(card["text"], args["title"])
        self.assertNotIn("include_answer", threadstate.get(self.KEY)["experiment_cards"][self.owner]["values"])

    def test_experiment_rejection_shows_the_reason_instead_of_a_confirmation(self):
        args = self.experiment_args()
        self.request("propose_experiment", {**args, "command": "python missing.py"})
        self.client.chat_postMessage.assert_called_once()
        notice = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("Python ファイル", notice)
        state = threadstate.get(self.KEY)
        self.assertNotIn("experiment_cards", state)
        self.assertIn(notice, state["context"]["exchanges"][-1]["text"])

    def test_invalid_command_does_not_send_a_premature_answer_or_create_a_card(self):
        args = self.experiment_args()
        self.request("propose_experiment", {**args, "command": "python -c pass", "include_answer": True})
        self.client.chat_postMessage.assert_called_once()
        notice = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("開始カードを作れませんでした", notice)
        self.assertNotIn("応答", notice)
        self.assertNotIn("experiment_cards", threadstate.get(self.KEY))

    def test_card_delivery_timeout_does_not_retry_or_report_success(self):
        args = self.experiment_args()
        self.client.chat_postMessage.side_effect = [TimeoutError("private"), {"ts": "200.2"}]
        self.request("propose_experiment", args)
        attempt, notice = [c.kwargs for c in self.client.chat_postMessage.call_args_list]
        self.assertEqual(attempt["text"], args["title"])
        self.assertIn("確認できませんでした", notice["text"])
        self.assertNotIn("private", notice["text"])
        self.assertNotIn("experiment_cards", threadstate.get(self.KEY))

    def test_experiment_and_other_requests_keep_the_reply(self):
        args = self.experiment_args()
        context, _ = controls.prepare(self.folder, self.owner, "C1", "100.1", controls.scope(self.profile), experiments=True)
        request_tools._call(self.folder, context, "propose_experiment", args)
        request_tools._call(self.folder, context, "set_thread_watch", {"enabled": False})
        reply, items = controls.prepare_reply(self.client, self.KEY, "100.1", self.folder, context, "応答")
        self.assertEqual(reply, "応答")
        self.assertEqual([item["name"] for item in items], ["propose_experiment"])
        self.assertTrue(threadstate.get(self.KEY)["mentions_only"])

    def test_research_tools_request_a_default_without_changing_the_current_model(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        self.client.conversations_replies.return_value = {"messages": [{"user": self.owner, "text": "依頼"}]}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.org/thread"}
        with (mock.patch.object(profiles, "for_channel", return_value=research),
              mock.patch.object(controls.model_updates, "request", return_value="提案済み") as change):
            self.request("propose_default_model", {"model": "gpt-6.3-sol"})
        change.assert_called_once_with(self.client, "C1", "gpt-6.3-sol", None)
        self.client.chat_postMessage.assert_called_once()
        message = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("提案済み", message)
        self.assertNotIn("応答", message)
        self.assertEqual(threadstate.get(self.KEY)["model"], "astra")
        self.assertIn("propose_default_model", self.runs[-1][1].prompt)
        self.assertIn("propose_experiment", self.runs[-1][1].prompt)

    def test_default_effort_uses_the_channel_model_and_leaves_old_threads_untouched(self):
        research = profiles.load("research", {"work_dir": str(self.folder), "model": "opus"})
        self.client.conversations_replies.return_value = {"messages": []}
        threadstate.update("C1:150.1", model="sol")
        with (mock.patch.object(profiles, "for_channel", return_value=research),
              mock.patch.object(profiles, "current", return_value=research),
              mock.patch.object(controls.model_updates, "_available", return_value=True) as check):
            self.request("propose_default_model", {"effort": "high"})
            check.assert_called_once_with(config.MODELS["opus"], "high")
            card, reply = [post.kwargs for post in self.client.chat_postMessage.call_args_list]
            self.assertEqual((card["channel"], reply["channel"]), ("C9", "C1"))
            self.assertNotIn("応答", reply["text"])
            controls.model_updates.respond(self.client, {
                "user": {"id": "U9"}, "channel": {"id": "C9"}, "message": {"ts": "200.1"},
                "actions": [card["blocks"][-1]["elements"][0]],
            })
            with (mock.patch.object(self.bot, "run_claude", return_value=("応答", None, False)) as claude_run,
                  mock.patch.object(self.bot, "run_codex", return_value=("応答", None, False)) as codex_run):
                for thread, prompt in (("100.1", "続き"), ("150.1", "続き"), ("200.1", "新しい依頼"),
                                       ("300.1", "sol 新しい依頼"), ("400.1", "sol low 新しい依頼")):
                    self.bot.on_mention({"user": self.owner, "channel": "C1", "thread_ts": thread,
                                         "ts": thread + "5", "text": f"<@BOT> {prompt}"}, self.client)
                claude_run.assert_called_once()
                self.assertEqual(claude_run.call_args.args[2], "opus")
                self.assertEqual(claude_run.call_args.args[3].effort, "high")
                self.assertEqual([call.args[3].effort for call in codex_run.call_args_list],
                                 ["medium", "medium", "high", "low"])

    def test_default_request_returns_only_confirmed_status_and_keeps_separate_answers(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        self.client.conversations_replies.return_value = {"messages": []}
        with (mock.patch.object(profiles, "for_channel", return_value=research),
              mock.patch.object(controls.model_updates, "request",
                                side_effect=["版を確認できません。", "確認待ちです。", OSError("private")]) as change):
            self.request("propose_default_model", {"model": "Sol 7.1"}, model="sonnet")
            self.request("propose_default_model", {"model": "sol", "include_answer": True}, "100.2")
            self.request("propose_default_model", {"model": "sol"}, "100.3")
            self.request("propose_default_model", {"model": "sol"}, "100.4", failed=True)
        self.assertEqual(change.call_count, 3)
        rejected, mixed, unknown, failed = [c.kwargs["text"] for c in self.client.chat_postMessage.call_args_list]
        self.assertTrue(rejected.startswith("版を確認できません。"))
        self.assertNotIn("応答", rejected)
        self.assertTrue(mixed.startswith("確認待ちです。\n\n応答"))
        self.assertIn("送信を確認できません", unknown)
        self.assertNotIn("private", unknown)
        self.assertNotIn("応答", unknown)
        self.assertIn("応答", failed)

    def test_default_change_only_affects_new_threads_without_an_explicit_model(self):
        research = profiles.load("research", {"work_dir": str(self.folder), "model": "sol"})
        self.client.conversations_replies.return_value = {"messages": []}
        with (mock.patch.object(profiles, "for_channel", return_value=research),
              mock.patch.object(self.bot, "run_codex", return_value=("応答", None, False)) as run,
              mock.patch.object(controls.model_updates, "defaults_for", side_effect=[("sol", "low"), ("astra", "high")])):
            for ts, thread in (("100.1", "100.1"), ("100.2", "100.1"), ("200.1", "200.1")):
                self.bot.on_mention({"user": self.owner, "channel": "C1", "ts": ts, "thread_ts": thread,
                                     "text": "<@BOT> 条件を比べて"}, self.client)
        self.assertEqual([call.args[2] for call in run.call_args_list],
                         [config.MODELS[m]["id"] for m in ("sol", "sol", "astra")])
        self.assertEqual([call.args[3].effort for call in run.call_args_list], ["low", "low", "high"])

    def test_experiment_context_requires_matching_channel_workspace_and_access(self):
        run = dict(channel="C1", owner=self.owner, scope="lab", title="比較", command="python compare.py", code=0)
        context = self.bot.experiments.context
        allowed = {self.owner}
        self.assertIn("python compare.py", context(self.KEY, run, self.owner, allowed, "lab"))
        for key, members, target in (("C2:100.1", allowed, "lab"), (self.KEY, set(), "lab"),
                                     (self.KEY, allowed, "other")):
            self.assertEqual(context(key, run, self.owner, members, target), "")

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
        skill = ".agents/skills/prompt-engineering/SKILL.md"
        self.assertTrue((config.ROOT_DIR / skill).is_file())
        self.assertIn(skill, editing.prompt)
        self.assertNotIn(skill, research.prompt)
        self.assertNotIn((config.ROOT_DIR / skill).read_text().strip(), editing.prompt)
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
