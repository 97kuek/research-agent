"""通常の会話から提案を作り、Slack の確認を経て反映する。"""

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from unittest import mock

from bot_case import BotTestCase, discover_notion
from src import config, controls, feedback, jobs, notion, pending_actions, profiles, request_tools, threadstate, weekly_report
from src.turn import serve_tools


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
        self.enterContext(mock.patch.object(config, "ALLOWED_USER_IDS", {self.owner, "U2"}))
        self.enterContext(mock.patch.object(config, "ADMIN_CHANNEL_ID", "C9"))
        self.enterContext(mock.patch.object(config, "ADMIN_USER_IDS", {"U9"}))
        self.enterContext(mock.patch.object(config, "SCHEDULE_TIMEZONE", "Asia/Tokyo"))
        self.enterContext(mock.patch.object(self.bot, "StatusReporter"))
        self.enterContext(mock.patch.object(profiles, "current", return_value=self.profile))
        self.schedule = dict(task="実験ごとの結果を集計する", cron="0 8 * * 1-5", lead_minutes=10)
        self.runs = []

    def request(self, name, args, ts="100.1", model="astra", *, thread="100.1"):
        def run(prompt, session, model, profile, on_event, env):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            self.runs.append((prompt, profile, context))
            if name:
                self.assertFalse(request_tools._call(directory, context, name, args)["isError"])
            return "応答", None, False
        # 提案はファイルで届く。読み取り用のソケットは実際に資料を取得する試験でだけ開く。
        with (mock.patch.object(self.bot, "run_codex", run), mock.patch.object(self.bot, "run_claude", run),
              mock.patch.object(self.bot.Turn, "reader", return_value=nullcontext())):
            self.bot.on_mention({"user": self.owner, "channel": "C1", "ts": ts, "thread_ts": thread,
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
        self.bot.on_thread_card(ack, body, self.client)
        ack.assert_called_once()

    def listed_tasks(self):
        result = request_tools._call(self.folder, self.runs[-1][2], "list_tasks", {})
        return json.loads(result["content"][0]["text"])

    def tasks(self):
        return controls.store().list("U1", "C1", "100.1")

    def register_schedule(self, **options):
        self.request("schedule_task", self.schedule | options)
        self.press()
        job, = self.tasks()
        return job

    def pending(self, ts, *, revise=None, offset=0):
        results = []

        def run(prompt, session, model, profile, on_event, env):
            directory = profile.request_dir
            if not (directory / "reader.sock").is_socket():
                results.append(None)
                return "", None, True
            context = json.loads((directory / "context.json").read_text())
            if revise:
                request_tools._call(directory, context, "propose_experiment", revise)
            results.append(request_tools._call(directory, context, "read_pending_actions", {"offset": offset},
                                               env[request_tools.READER_KEY]))
            return "モデルの回答", None, False

        def link(channel, message_ts):
            return {"channel": channel,
                    "permalink": f"https://example.slack.com/archives/{channel}/p{message_ts.replace('.', '')}"}

        self.client.chat_getPermalink.side_effect = link
        with (mock.patch.object(self.bot, "run_codex", run),
              mock.patch.object(self.bot, "thread_brief", return_value="")):
            self.bot.on_mention({"user": self.owner, "channel": "C1", "ts": ts, "thread_ts": "100.1",
                                 "text": "<@BOT> astra 今、僕が決めることある？"}, self.client)
        reply, = results
        if reply is None:
            self.skipTest("ローカルソケットが必要です")
        self.assertFalse(reply["isError"], reply)
        self.client.chat_postEphemeral.assert_not_called()
        return json.loads(reply["content"][0]["text"])

    def test_pending_actions_only_links_live_cards_for_this_person_and_channel(self):
        self.profile = profiles.load("research", {"work_dir": str(self.folder)})
        profiles.current.return_value = self.profile
        self.request("schedule_task", self.schedule)
        target = controls.scope(self.profile)
        now = time.time()

        def experiment(ts, **extra):
            return dict(ts=ts, token="private", values={"at": now, "title": "検索件数", "scope": target, **extra})

        cards = {"U1": experiment("201.0", title="検索件数|><!here>"), "U2": experiment("202.0")}
        threadstate.update("C1:101.0", experiment_cards=cards,
                           notion_cards={"U1": {**experiment("203.0"), "result": "完了"}})
        threadstate.update("C1:102.0", experiment_cards={"U1": experiment("204.0", at=now-3601)})
        threadstate.update("C1:103.0", experiment_cards={"U1": experiment("205.0", scope="other")})
        threadstate.update("C2:104.0", experiment_cards={"U1": experiment("206.0")})
        self.client.chat_postMessage.reset_mock()
        view = self.pending("110.0")
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.posted_card()["text"], "モデルの回答")
        self.assertFalse(view["incomplete"])
        self.assertEqual(len(view["items"]), 2)
        for text in ("検索件数", "<!here>", self.schedule["task"], "private"):
            self.assertNotIn(text, str(view))
        self.assertIn("/p2010", str(view))
        self.assertIn("実験の開始", str(view))
        self.assertIn("定期実行の登録", str(view))
        self.assertEqual({call.kwargs["message_ts"] for call in self.client.chat_getPermalink.call_args_list},
                         {"200.1", "201.0"})
        self.assertTrue(threadstate.get(self.KEY)["schedule_cards"]["U1"]["token"])
        for n in range(11):
            threadstate.update(f"C1:12{n}.0", experiment_cards={"U1": experiment(f"30{n}.0")})
        first = self.pending("110.1")
        self.assertEqual(len(first["items"]), 12)
        second = self.pending("110.2", offset=first["next_offset"])
        self.assertNotIn("next_offset", second)
        self.assertEqual(len({x["url"] for x in first["items"] + second["items"]}), 13)

    def test_pending_commands_are_filtered_in_one_read_without_granting_or_withdrawing(self):
        from src import approvals, state_file

        states, recorded = {}, {}
        for i, (owner, scope) in enumerate([("U1", "lab"), ("U2", "lab"), ("U1", "old")]):
            key = f"C1:10{i}.1"
            states[key] = dict(approval_messages=[dict(ts=[f"20{i}.1"], ids=["x"], owner="U1")])
            recorded[key] = dict(pending=[dict(id="x", owner=owner, scope=scope)], granted=[])
        state_file.write(approvals.STATE_FILE, recorded)
        with mock.patch.object(state_file, "read", wraps=state_file.read) as read:
            cards = list(pending_actions._cards(states, "U1", "C1", "lab", lambda _: "lab", False))
            read.assert_called_once_with(approvals.STATE_FILE)
        self.assertEqual(cards, [("200.1", "コマンドの実行")])
        self.assertEqual(state_file.read(approvals.STATE_FILE), recorded)

    def test_reply_usage_reads_the_last_confirmed_card_revision_in_this_thread(self):
        self.request("schedule_task", self.schedule)
        self.request("schedule_task", {"cron": "0 10 * * *"}, "100.2", "opus")
        scope = controls.scope(self.profile)
        context, _ = controls.prepare(self.folder, self.owner, "C1", "100.1", scope)
        env = {}
        with serve_tools(self.client, "C1", self.owner, {"U1"}, scope, self.folder, context, env):
            if not (self.folder / "reader.sock").is_socket():
                self.skipTest("ローカルソケットが必要です")
            key = env[request_tools.READER_KEY]
            result = request_tools._call(self.folder, context, "read_reply_usage", {}, key)
            row, = json.loads(result["content"][0]["text"])["replies"]
            self.assertEqual((row["message_ts"], row["model"]), ("200.1", config.MODELS["opus"]["id"]))
            with self.assertRaises(ValueError):
                request_tools._call(self.folder, context, "read_reply_usage", {"thread": "C2:100.2"}, key)
            for args in ({"owner": "U2"}, {"channel": "C2"}, {"offset": -1}):
                with self.assertRaises(ValueError):
                    request_tools._call(self.folder, context, "read_pending_actions", args, key)
            with mock.patch.object(profiles, "current", return_value=replace(self.profile, external=True)):
                self.assertTrue(request_tools._call(self.folder, context, "read_pending_actions", {}, key)["isError"])
        self.request("schedule_task", {"cron": "0 11 * * *", "include_answer": True}, "100.3")
        from src.usage import thread_usage

        current, = json.loads(thread_usage(self.KEY))["replies"]
        self.assertEqual(current["message_ts"], "200.2")

    def test_pending_list_follows_the_revised_proposal_and_skips_deleted_messages(self):
        args = self.experiment_args()
        self.request("propose_experiment", args)
        previous = threadstate.get(self.KEY)["experiment_cards"][self.owner]
        view = self.pending("100.2", revise={**args, "title": "別の条件で比較"})
        self.assertTrue(view["incomplete"])
        self.assertEqual(view["items"], [])
        next_card = threadstate.get(self.KEY)["experiment_cards"][self.owner]
        self.assertNotEqual(previous["token"], next_card["token"])
        self.assertEqual(len(self.pending("100.3")["items"]), 1)

        # リンク先だけを変え、同じ承認待ちカードで照合する。
        def read(lookup):
            self.client.chat_getPermalink.side_effect = lookup
            profile = profiles.current.return_value
            return json.loads(pending_actions.read(self.client, "C1", self.owner, controls.scope(profile),
                                                   profile, scope_for=lambda _: controls.scope(profile)))

        deleted = self.bot.SlackApiError("削除済み", {"error": "message_not_found"})
        self.assertEqual(read(deleted), {"items": [], "incomplete": False})
        base = "https://example.slack-gov.com/archives/C1/p2002"
        for query in ("?thread_ts=100.1&cid=C1", "?thread_ts=100.1&secret=hidden"):
            item, = read(lambda **kw: {"permalink": base + query})["items"]
            self.assertEqual(item["url"], base if "secret" in query else base + query)
        for url in ("https://example.invalid/archives/C1/p2002", "https://example.slack.com/archives/C2/p2002",
                    "https://example.slack.com/archives/C1/p9999", base + "00000", base + "?" + "x" * 2048):
            self.assertEqual(read(lambda **kw: {"permalink": url}), {"items": [], "incomplete": True})

    def test_pending_admin_sees_one_item_per_model_card_and_only_unanswered_improvements(self):
        from src import model_updates

        card = dict(details={"admin": "C1"}, ts="202.1", token="x", status="pending")
        threadstate.update(model_updates.KEY, cards={"C2": card, "C3": card, "C4": dict(card, status="applied", ts="203.1")})
        draft = dict(thread="C1:105.0", branch="draft", review={"digest": "new", "shown": True})
        threadstate.update(draft["thread"], feedback_card=dict(ts="205.0", token="x", branch="draft", digest="old"))
        with (mock.patch.object(config, "ADMIN_CHANNEL_ID", "C1"),
              mock.patch.object(controls.Improvements, "pending_cards", return_value=[("204.1", "pending")]),
              mock.patch.object(feedback, "pending", return_value=draft)):
            self.assertEqual(self.pending("100.1")["items"], [])
            with mock.patch.object(config, "ADMIN_USER_IDS", {self.owner}):
                view = self.pending("100.2")
                self.assertEqual(len(view["items"]), 2)
                self.assertIn("既定モデル", str(view))
                self.assertIn("改善", str(view))

    def connect_notion(self):
        research = self.research_profile()
        self.enterContext(mock.patch.multiple(config, RUNTIME_DIR=self.folder, NOTION_TOKENS={"U1": "example"}))
        self.enterContext(mock.patch.object(profiles, "from_info", return_value=research))
        return discover_notion(notion.account(), "論文DB")

    def test_notion_update_requires_the_original_owner_and_card_once(self):
        binding = self.connect_notion()
        args = {"database": binding.key, "page": "22222222-2222-4222-8222-222222222222",
                "properties": {"既読": True, "要確認": False, "件数": 0, "👩‍🔬 タグ": ["言語、画像", "評価\u00a0A"],
                               "期間": {"start": "2028-01-10", "end": "2028-01-13"},
                               "メモ\n• 列": '改行\n• 既読\n"確認"'}}
        with mock.patch.object(notion, "Notion", autospec=True) as connect:
            api = connect.return_value
            api.update.return_value = {"url": "https://www.notion.so/example"}
            self.request("propose_notion_change", args)
            self.client.chat_postMessage.assert_called_once()
            self.assertNotIn("応答", str(self.client.chat_postMessage.call_args))
            card = self.posted_card()
            body = card["blocks"][0]["text"]["text"]
            self.assertIn("対象ページ\nhttps://www.notion.so/" + args["page"].replace("-", ""), body)
            self.assertEqual(card["blocks"][0]["text"]["type"], "plain_text")
            self.assertEqual(body.split("\n\n")[2:], [
                "更新後の値", "• 既読\n　チェックを入れる", "• 要確認\n　チェックを外す", "• 件数\n　0",
                '• 👩‍🔬 タグ\n　選択　"言語、画像"、"評価\u00a0A"', "• 期間\n　2028-01-10 〜 2028-01-13",
                '• メモ\\n• 列\n　"改行\\n• 既読\\n\\"確認\\""'])
            self.assertEqual(card["blocks"][-1]["elements"][0]["text"]["text"], "ページを更新")
            for options in ({"owner": "U2"}, {"token": "invalid"}, {"channel": "C2"}):
                self.press(card, **options)
            self.press({**card, "ts": "300.3"})
            api.update.assert_not_called()
            self.press(card)
            self.press(card)
            api.update.assert_called_once_with(binding.source_id, page=args["page"], properties=args["properties"])
            self.assertIn("更新済み", self.client.chat_update.call_args.kwargs["text"])

    def test_notion_card_can_retry_only_before_the_update_is_sent(self):
        binding = self.connect_notion()
        self.request("propose_notion_change", {"database": binding.key, "page": "2" * 32, "properties": {"既読": True}})
        card = self.posted_card()
        api = self.enterContext(mock.patch.object(notion, "Notion", autospec=True)).return_value
        send = mock.Mock(side_effect=notion.NotionTemporaryError("送信後に応答が途切れました。"))
        api.update.side_effect = lambda *a, **kw: api.before_write() or send()
        info = self.client.conversations_info(channel="C1")
        for checks in ([TimeoutError()], [info, TimeoutError()]):
            with mock.patch.object(self.client, "conversations_info", side_effect=checks):
                self.press(card)
            notice = self.client.chat_postMessage.call_args.kwargs
            self.assertIn("同じボタン", notice["text"])
            self.assertEqual((notice["channel"], notice["thread_ts"]), ("C1", "100.1"))
            self.client.chat_update.assert_not_called()
            send.assert_not_called()
        self.press(card)
        self.press(card)
        send.assert_called_once()
        self.assertIn("送信後", self.client.chat_update.call_args.kwargs["text"])

    def test_notion_update_retries_only_the_display_and_rechecks_access(self):
        binding = self.connect_notion()
        api = self.enterContext(mock.patch.object(notion, "Notion", autospec=True)).return_value
        link = "https://www.notion.so/example"
        api.update.side_effect = lambda *args, **kw: api.before_write() or {"url": link}
        for i, revoke in enumerate((False, True), 1):
            self.request("propose_notion_change", {"database": binding.key, "page": "2" * 32,
                                                  "properties": {"既読": True}}, f"100.{i}")
            card = self.posted_card()
            update = self.client.chat_update
            update.reset_mock()
            update.side_effect = [TimeoutError(), {"ts": card["ts"], "channel": "C1"}]
            self.press(card)
            self.assertIn(link, update.call_args.kwargs["text"])
            self.assertNotIn("args", threadstate.get(self.KEY)["notion_cards"]["U1"]["values"])
            self.press(card, owner="U2")
            self.press(card, token="wrong")
            if revoke:
                config.NOTION_TOKENS.clear()
            self.press(card)
            self.press(card)
            self.assertEqual(update.call_count, 2)
            self.assertEqual(link in update.call_args.kwargs["text"], not revoke)
            self.assertEqual(api.update.call_count, i)

    def test_notion_change_and_schedule_cannot_be_approved_after_key_rotation(self):
        binding = self.connect_notion()
        self.request("schedule_task", {**self.schedule, "notion": "add:" + binding.key})
        schedule = self.posted_card()
        self.request("propose_notion_change", {"database": binding.key, "page": "2" * 32,
                                               "properties": {"既読": True}}, "100.2")
        change = self.posted_card()
        config.NOTION_TOKENS["U1"] = "replacement"
        with mock.patch.object(notion, "Notion", autospec=True) as connect:
            self.press(change)
            self.press(schedule)
            connect.return_value.update.assert_not_called()
            self.assertFalse(self.tasks())

    def test_notion_schedule_edits_preserve_grant_and_pending_removal(self):
        grant = "add:" + self.connect_notion().key
        job = self.register_schedule(notion=grant)
        self.assertIn("論文DB", str(self.posted_card()["blocks"]))
        self.assertEqual(job["notion"], grant)
        self.request("schedule_task", {"job_id": job["id"], "cron": "0 9 * * *"}, "100.2", "opus")
        self.press()
        self.assertEqual(self.tasks()[0]["notion"], grant)
        self.request("schedule_task", {"job_id": job["id"], "notion": "none"}, "100.3")
        card = self.posted_card()
        self.request("schedule_task", {"effort": "low"}, "100.4")
        self.assertEqual(self.runs[-1][2]["pending_schedule"]["notion"], "none")
        self.request("schedule_task", {"cron": "0 10 * * *", "task": "論文を2本紹介"}, "100.5")
        self.press({**card, **self.client.chat_update.call_args.kwargs})
        job, = self.tasks()
        self.assertEqual((job["notion"], job["cron"], job["effort"], job["task"]),
                         ("", "0 10 * * *", "low", "論文を2本紹介"))

    def test_read_only_tools_receive_scoped_experiment_details_on_demand(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        scope = controls.scope(research)
        self.client.auth_test.return_value = {"user_id": "UBOT", "bot_id": "B1"}
        self.client.conversations_history.return_value = {"messages": [{"user": "U1", "ts": "100.1", "text": "計測"}]}
        self.client.conversations_replies.return_value = {"messages": [{"user": "U1", "ts": "100.1", "text": "計測"}]}
        run = dict(owner=self.owner, channel="C1", scope=scope, question="精度の下限は93%", source_thread="C1:90.1")
        threadstate.update(self.KEY, experiment=run)
        context, _ = controls.prepare(self.folder, self.owner, "C1", "100.1", scope, research=True)
        tools = {t["name"] for t in request_tools._tools(context)}
        self.assertTrue({"read_thread", "search_slack", "read_research_guide"} <= tools)
        self.assertNotIn("propose_experiment", tools)
        self.assertNotIn("read_experiment_timings", tools)
        env = {}
        with serve_tools(self.client, "C1", self.owner, config.ALLOWED_USER_IDS, scope, self.folder, context, env):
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
            self.client.conversations_replies.return_value = {"messages": [
                {"ts": "100.1", "user": "U1", "text": "doi:10.1234/user"},
                {"ts": "100.2", "thread_ts": "100.1", "bot_id": "B1", "text": "https://doi.org/10.1234/bot"},
            ]}
            with mock.patch.object(profiles, "current", return_value=research) as current:
                def history(**args):
                    return request_tools._call(self.folder, context, "read_paper_history", args, key)

                data = json.loads(history()["content"][0]["text"])
                self.assertEqual(data["posts"][0]["ids"], ["doi:10.1234/bot"])
                self.assertEqual(self.client.conversations_replies.call_args.kwargs["ts"], "100.1")
                self.client.conversations_history.return_value = {"messages": [
                    {"ts": "80.1", "bot_id": "B1", "text": "前回の定期調査 PMID:5678"},
                ]}
                data = json.loads(history(scope="channel")["content"][0]["text"])
                self.assertEqual(data["posts"][0]["ids"], ["PMID:5678"])
                with self.assertRaises(ValueError):
                    history(thread="200.1")
                with self.assertRaises(ValueError):
                    history(scope="channel", channel="C2")
                current.return_value = None
                self.assertTrue(history()["isError"])
        self.assertNotIn(request_tools.READER_KEY, env)
        self.assertTrue(request_tools._call(self.folder, context, "read_thread", {"thread": self.KEY}, key)["isError"])
        context["experiments"] = True
        directory = self.folder / "timings"
        directory.mkdir()
        with (serve_tools(self.client, "C1", self.owner, config.ALLOWED_USER_IDS, scope, directory, context, env),
              mock.patch.object(profiles, "current", return_value=research) as current):
            key = env[request_tools.READER_KEY]
            timing = request_tools._call(directory, context, "read_experiment_timings", {}, key)
            self.assertEqual(json.loads(timing["content"][0]["text"]), [])  # 別の作業場の実験は含めない。
            current.return_value = replace(research, experiments=False)
            self.assertTrue(request_tools._call(directory, context, "read_experiment_timings", {}, key)["isError"])

    def test_only_owner_can_confirm_once_and_retry_only_the_display(self):
        task = "新しい論文を3本紹介する。\n・既出の論文は除く。\n・題名と出典を添える。"
        self.request("schedule_task", {**self.schedule, "task": task})
        self.client.chat_postMessage.assert_called_once()
        self.assertIn("いつもの集計", self.runs[0][0])
        text = self.posted_card()["blocks"][0]["text"]["text"]
        self.assertIn(task, text)
        self.assertIn("月〜金曜 8:00に配信予定（日本時間）\n・準備は10分前に開始", text)
        for kwargs in [{"owner": "U2"}, {"owner": "U9"}, {"thread": "101.1"}, {"channel": "C2"}, {"token": "wrong"}]:
            self.press(**kwargs)
        self.assertFalse(self.tasks())
        card = self.posted_card()
        update = self.client.chat_update
        update.side_effect = [SystemExit(), TimeoutError(), {"ok": True, "channel": "C1", "ts": card["ts"]}]
        with self.assertRaises(SystemExit):
            self.press(card)
        self.press(card)
        job, = self.tasks()
        self.assertEqual((job["task"], job["model"], job["timezone"], job["lead_minutes"]),
                         (task, "astra", "Asia/Tokyo", 10))
        shown = update.call_args
        self.assertIn("登録しました", shown.kwargs["text"])
        self.assertIn(task, shown.kwargs["text"])
        self.client.chat_postEphemeral.assert_not_called()
        self.assertIn("同じボタン", self.posted_card()["text"])
        self.press(card, owner="U2")
        self.press(card, token="wrong")
        self.assertEqual(update.call_count, 2)
        self.press(card)
        self.press(card)
        self.assertEqual(update.call_args_list, [shown, shown, shown])
        self.assertEqual(self.tasks(), [job])

    def test_new_schedules_follow_the_channel_except_for_explicit_fields(self):
        profile = profiles.load("research", {"work_dir": str(self.folder), "model": "sol"})
        self.enterContext(mock.patch.object(profiles, "current", return_value=profile))
        threadstate.update(self.KEY, model="sonnet", effort="low")
        threadstate.update(controls.model_updates.KEY, channels={
            "C1": dict(id="astra", base="sol", effort="high", base_effort="medium")})
        for i, (prefix, fields, expected) in enumerate([
            ("", {}, (None, None)),
            ("sol", {}, ("sol", None)),
            ("--low", {}, (None, "low")),
            ("astra high", {}, ("astra", "high")),
            ("astra high", {"model": "sonnet", "effort": "low"}, ("sonnet", "low")),
        ], 1):
            with self.subTest(prefix=prefix, expected=expected):
                task = f"集計 {i}"
                self.request("schedule_task", {**self.schedule, "task": task, **fields}, f"100.{i}", prefix)
                if i == 1:
                    self.assertIn("Astra（high）　チャンネルの既定", self.posted_card()["blocks"][0]["text"]["text"])
                self.press()
                job = next(row for row in self.tasks() if row["task"] == task)
                self.assertEqual((job["model"], job["effort"]), expected)
        self.request("schedule_task", {"job_id": job["id"], "model": "channel"}, "100.6")
        self.press()
        self.request("list_tasks", {}, "100.7")
        listed = {row["task"]: row for row in self.listed_tasks()}
        for task, effort in [("集計 1", "high"), ("集計 5", "low")]:
            row = listed[task]
            self.assertEqual((row["model"], row["effort"]), ("astra", effort))
            self.assertIn("model", row["channel_defaults"])

    def test_time_only_edits_preserve_channel_inheritance_before_and_after_approval(self):
        self.request("schedule_task", self.schedule, model="")
        self.request("schedule_task", {"cron": "0 9 * * *"}, "100.2", "sonnet low")
        self.press(self.client.chat_update.call_args.kwargs)
        job, = self.tasks()
        self.assertEqual((job["model"], job["effort"], job["cron"]), (None, None, "0 9 * * *"))
        self.request("schedule_task", {"job_id": job["id"], "cron": "0 10 * * *"}, "100.3", "opus high")
        self.press()
        edited, = self.tasks()
        self.assertEqual((edited["model"], edited["effort"], edited["cron"]), (None, None, "0 10 * * *"))

    def test_schedule_confirmation_waits_for_lookup_and_rejects_a_changed_workspace(self):
        self.request("schedule_task", self.schedule)
        card = self.posted_card()
        with mock.patch.object(profiles, "current", return_value=None):
            self.press(card)
        self.assertFalse(self.tasks())
        self.client.chat_postEphemeral.assert_not_called()
        self.assertIn("作業場を確認できません", self.posted_card()["text"])
        self.client.chat_update.assert_not_called()
        self.press(card)
        self.assertEqual(len(self.tasks()), 1)
        self.request("schedule_task", self.schedule, "100.2")
        with mock.patch.object(profiles, "current", return_value=replace(self.profile, work_dir=self.folder / "new")):
            self.press()
            self.assertIn("作業場", self.client.chat_update.call_args.kwargs["text"])
            self.request("list_tasks", {}, "100.3")
        self.assertEqual(self.runs[-1][2]["jobs"], [])
        self.assertEqual(len(self.tasks()), 1)

    def test_schedule_edit_pause_resume_and_delete_from_another_thread(self):
        job = self.register_schedule()["id"]
        original = self.posted_card()
        origin = "https://example.slack.com/archives/C1/p100100000"
        self.client.chat_getPermalink.return_value = {"channel": "C1", "permalink": origin}
        self.request("schedule_task", {"job_id": job, "cron": "0 10 * * 1"}, "101.2", "opus", thread="101.1")
        self.assertNotEqual(self.posted_card()["ts"], original["ts"])
        self.assertNotIn("next_due_at", self.runs[-1][2]["jobs"][0])
        listing, = self.listed_tasks()
        self.assertIn("next_due_at", listing)
        self.assertEqual(listing["thread_key"], self.KEY)
        self.assertEqual(self.posted_card()["thread_ts"], "101.1")
        self.assertIn(origin, str(self.posted_card()["blocks"]))
        self.client.chat_getPermalink.assert_called_with(channel="C1", message_ts="100.1")
        context, _ = controls.prepare(self.folder, "U1", "C1", "101.1", self.tasks()[0]["scope"])
        self.assertEqual(context["pending_schedule"]["job_id"], job)
        body = self.posted_card()["blocks"][0]["text"]["text"]
        self.assertEqual(body.count(self.schedule["task"]), 1)
        self.assertIn("これまでの時刻\n月〜金曜 8:00", body)
        self.assertIn("これからの時刻\n毎週月曜 10:00", body)
        self.assertIn("次回予定\n", body)
        self.assertNotIn("配信待ち", body)
        labels = [b["text"]["text"] for b in self.posted_card()["blocks"][-1]["elements"]]
        self.assertEqual(labels, ["予定を変更", "この案を見送る"])
        self.press(thread="100.1")
        self.press(thread="101.1", owner="U2")
        self.assertEqual(self.tasks()[0]["cron"], self.schedule["cron"])
        self.press(thread="101.1")
        edited, = self.tasks()
        self.assertEqual((edited["model"], edited["thread"], edited["cron"]), ("astra", "100.1", "0 10 * * 1"))
        self.assertIn("次回予定\n", self.client.chat_update.call_args.kwargs["text"])
        store = controls.store()
        for i, action in enumerate(("pause", "resume", "delete"), 3):
            if action != "resume":
                run = store.claim(self.tasks()[0]["next_at"])
                store.complete(run["run_id"], "{}", run["due_at"])
            if action == "delete":
                self.client.chat_getPermalink.side_effect = TimeoutError()
            self.request("manage_task", {"job_id": job, "action": action}, f"101.{i}", thread="101.1")
            self.assertEqual(self.client.chat_postMessage.call_count, i)
            self.assertIn("リンクを取得できません" if action == "delete" else origin, str(self.posted_card()["blocks"]))
            self.assertEqual("next_due_at" in self.listed_tasks()[0], action != "resume")
            body = self.posted_card()["blocks"][0]["text"]["text"]
            self.assertEqual("この結果は届きません" in body, action != "resume")
            self.press(thread="101.1")
            self.assertEqual([r["active"] for r in self.tasks()], [] if action == "delete" else [int(action == "resume")])
            if action != "resume":
                self.assertIsNone(store.take_ready(run["due_at"]))

    def test_unchanged_schedule_skips_confirmation_without_cancelling_a_report(self):
        job = self.register_schedule()
        store = controls.store()
        run = store.claim(job["next_at"])
        store.complete(run["run_id"], "{}", run["due_at"])
        same = {"job_id": job["id"], "cron": job["cron"]}
        self.request("schedule_task", same, "100.2")
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("すでに月〜金曜 8:00", notice["text"])
        self.assertNotIn("予定を変更", str(notice))
        self.request("schedule_task", {**same, "cron": "0 9 * * *"}, "100.3")
        pending = self.posted_card()
        self.request("schedule_task", {**same, "revise_pending": False}, "100.4")
        self.assertIn("U1", threadstate.get(self.KEY)["schedule_cards"])
        self.request("schedule_task", same, "100.5")
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], pending["ts"])
        self.assertNotIn("U1", threadstate.get(self.KEY)["schedule_cards"])
        self.press(pending)
        self.assertEqual(self.tasks()[0]["revision"], job["revision"])
        self.assertEqual(store.take_ready(run["due_at"])["run_id"], run["run_id"])

    def test_withdrawn_schedule_revision_updates_history_and_usage_only_after_confirmation(self):
        from src.usage import thread_usage

        job = self.register_schedule()
        change = {"job_id": job["id"], "cron": "0 9 * * *"}
        undo = {"job_id": job["id"], "cron": " 0  8 * * 1-5 "}
        for failed, ts in ((False, "101"), (True, "102")):
            self.request("schedule_task", change, ts + ".1", "astra")
            card = self.posted_card()
            update = mock.patch.object(self.client, "chat_update", side_effect=TimeoutError()) if failed else nullcontext()
            with update:
                self.request("schedule_task", undo, ts + ".2", "opus")
            latest = threadstate.get(self.KEY)["context"]["exchanges"][-1]["text"]
            replies = json.loads(thread_usage(self.KEY))["replies"]
            row, = [r for r in replies if r["message_ts"] == card["ts"]]
            if failed:
                self.assertIn("カードの表示を更新できません", latest)
                self.assertNotIn("すでに月", latest)
                self.assertEqual(row["model"], config.MODELS["astra"]["id"])
            else:
                self.assertIn("すでに月", latest)
                self.assertEqual(row["model"], config.MODELS["opus"]["id"])
            self.assertEqual(self.tasks()[0]["revision"], 1)

    def test_failed_answer_cannot_keep_an_old_schedule_approval_alive(self):
        from slack_sdk.errors import SlackApiError

        job = self.register_schedule()
        for index, cron in enumerate((job["cron"], "0 10 * * *"), 1):
            self.request("schedule_task", {"job_id": job["id"], "cron": "0 9 * * *"}, f"10{index}.1")
            old = self.posted_card()
            revised = {"job_id": job["id"], "cron": cron, "include_answer": True}
            failure = SlackApiError("rate limit", {"error": "ratelimited"})
            with mock.patch.object(self.client, "chat_postMessage", side_effect=failure):
                self.request("schedule_task", revised, f"10{index}.2")
            self.press(old)
            self.assertEqual(self.tasks()[0]["cron"], job["cron"])
            if cron != job["cron"]:
                self.press(self.client.chat_update.call_args.kwargs)
                self.assertEqual(self.tasks()[0]["cron"], cron)

    def test_admin_can_restore_weekly_and_change_only_its_timing(self):
        self.enterContext(mock.patch.multiple(config, ADMIN_CHANNEL_ID="C1", ADMIN_USER_IDS={"U1"}))
        profile = self.research_profile()
        store = controls.store()
        scope = controls.scope(profile)
        self.assertTrue(weekly_report.register(store, "C1", "U1", profile))
        weekly = jobs.weekly_id("C1")
        store.change(weekly, 1, "U1", "C1", "100.1", "delete", now=0)
        self.assertFalse(weekly_report.register(store, "C1", "U1", profile))
        with mock.patch.object(config, "SCHEDULE_TIMEZONE", "America/New_York"):
            self.request("schedule_task", {"restore_weekly": True})
        self.assertTrue(self.runs[-1][2]["weekly_report"])
        self.assertIn("チャンネルの新しい親投稿", str(self.posted_card()["blocks"]))
        self.assertFalse(self.tasks())
        self.request("schedule_task", {"cron": "0 18 * * 5"}, "100.2")
        self.press(self.client.chat_update.call_args.kwargs)
        job, = self.tasks()
        self.assertEqual((job["id"], job["thread"], job["cron"]), (weekly, "", "0 18 * * 5"))
        self.assertEqual(job["timezone"], "America/New_York")
        self.assertGreater(job["revision"], 1)
        self.assertIsNone(store.deleted_weekly("U1", "C1", scope))

        self.assertEqual((job["model"], job["effort"]), (None, None))
        self.request("schedule_task", {"job_id": weekly, "cron": "0 19 * * 5"}, "100.3")
        body = self.posted_card()["blocks"][0]["text"]["text"]
        listed, = self.listed_tasks()
        self.assertEqual(listed["task"], jobs.WEEKLY_TASK)
        self.assertNotIn("model", listed)
        self.assertIn(jobs.WEEKLY_TASK, body)
        self.assertNotIn("チャンネルの既定", body)
        for label in ("19:00", "18:00", "チャンネルの新しい親投稿"):
            self.assertIn(label, body)
        self.press()
        self.assertEqual(self.tasks()[0]["cron"], "0 19 * * 5")
        with self.assertRaisesRegex(ValueError, "配信時刻"):
            controls.preview(self.client, "C1:100.1", "U1", None, None, scope,
                             {**jobs.weekly_settings("UTC"), "job_id": weekly, "task": "研究名を載せる"},
                             {weekly: self.tasks()[0]})

    def test_schedule_edit_reconfirms_the_specific_delivery_prepared_after_preview(self):
        job = self.register_schedule(notion="add:" + self.connect_notion().key)
        self.request("schedule_task", {"job_id": job["id"], "cron": "0 10 * * *"}, "100.2")
        original = self.posted_card()
        store = controls.store()
        run = store.claim(job["next_at"])
        self.press(original)
        revised = self.client.chat_update.call_args.kwargs
        self.assertEqual(revised["ts"], original["ts"])
        body = revised["blocks"][0]["text"]["text"]
        self.assertIn("08:00（日本時間）の結果を準備中", body)
        self.assertIn("Notion に追加済みのページは残ります", body)
        self.assertIn("今回の配信を取り消して変更", revised["blocks"][-1]["elements"][0]["text"]["text"])
        store.complete(run["run_id"], "{}", run["due_at"])
        self.press(original)
        self.assertEqual(self.tasks()[0]["revision"], job["revision"])
        self.assertEqual(store.take_ready(run["due_at"])["run_id"], run["run_id"])
        store.finish(run["run_id"], "sent")

        # さらに次の回の結果が待っているとき、先ほどの確認で取り消してはいけない。
        later = store.claim(run["next_at"])
        store.complete(later["run_id"], "{}", later["due_at"])
        self.press(revised)
        self.assertTrue(store.current(later["run_id"]))
        self.assertIn("08:00（日本時間）の結果が配信待ち", self.client.chat_update.call_args.kwargs["text"])
        self.press(self.client.chat_update.call_args.kwargs)
        self.assertEqual(self.tasks()[0]["cron"], "0 10 * * *")
        self.assertIsNone(store.take_ready(later["due_at"]))

    def test_schedule_keeps_unspecified_settings_across_conversations(self):
        # 上限の800文字で、改行を含む書式だけの変更も新旧の全文を示す。
        before = "論文を紹介する。 既出は除く。".rjust(800, "前")
        after = before.replace(" ", "\n")
        original = self.register_schedule(timezone="UTC", effort="high", task=before, include_answer=True)
        answer, card = self.client.chat_postMessage.call_args_list
        self.assertIn("応答", answer.kwargs["text"])
        self.assertIn("登録", card.kwargs["text"])
        changes = {"job_id": original["id"], "task": after}
        self.request("schedule_task", changes, "100.2", "opus")
        body = self.posted_card()["blocks"][0]["text"]["text"]
        self.assertIn("これまでの作業内容\n" + before, body)
        self.assertIn("これからの作業内容\n" + after, body)
        self.assertLessEqual(len(body), 3000)
        self.assertEqual(self.tasks()[0]["task"], before)
        self.press()
        job, = self.tasks()
        self.assertEqual(job["task"], after)
        self.assertEqual((job["model"], job["effort"], job["timezone"], job["lead_minutes"]),
                         ("astra", "high", "UTC", 10))
        self.request("schedule_task", {"job_id": job["id"], "model": "gpt-6.2-sol", "effort": "medium",
                                       "cron": "0 10 * * 1"}, "100.3")
        self.assertEqual(self.tasks()[0]["model"], "astra")
        self.assertIn("gpt-6.2-sol（medium）", self.posted_card()["blocks"][0]["text"]["text"])
        self.enterContext(mock.patch.dict(config.MODELS["sol"], id="gpt-6.3-sol"))
        self.press()
        job, = self.tasks()
        self.assertEqual((job["model"], job["effort"], job["cron"], job["task"]),
                         ("gpt-6.2-sol", "medium", "0 10 * * 1", after))
        self.request("schedule_task", {"job_id": job["id"], "cron": "0 11 * * 1"}, "100.4")
        self.press()
        edited, = self.tasks()
        self.assertEqual((edited["model"], edited["cron"]), ("gpt-6.2-sol", "0 11 * * 1"))

    def test_pending_schedule_task_and_time_change_keeps_settings_until_confirmation(self):
        task = "論文を紹介する（対象は予測。手法は問わない）。出典を確認する。既出は除く。"
        grant = "add:" + self.connect_notion().key
        args = {**self.schedule, "task": "論文を3本紹介", "timezone": "UTC", "effort": "high", "notion": grant}
        self.request("schedule_task", args)
        original = self.posted_card()
        self.request("schedule_task", {"task": task, "cron": "0 9 * * 1-5"}, "100.2", "opus")
        revised = self.client.chat_update.call_args.kwargs
        self.assertEqual(revised["ts"], original["ts"])
        self.assertIn(task, revised["blocks"][0]["text"]["text"])
        self.client.chat_postMessage.assert_called_once()
        self.bot.StatusReporter.return_value.clear.assert_called_once()
        history = threadstate.get(self.KEY)["context"]["exchanges"][-1]["text"]
        self.assertIn("9:00", history)
        self.assertNotIn("応答", history)
        self.assertEqual(self.runs[-1][2]["pending_schedule"], {**args, "model": "astra"})
        self.press(original)
        self.assertFalse(self.tasks())
        self.press(revised)
        job, = self.tasks()
        self.assertEqual((job["task"], job["notion"]), (task, grant))
        self.assertEqual((job["cron"], job["timezone"], job["lead_minutes"], job["model"], job["effort"]),
                         ("0 9 * * 1-5", "UTC", 10, "astra", "high"))

    def test_pending_schedule_requires_same_owner_scope_and_current_revision(self):
        job = self.register_schedule()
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

    def test_schedule_update_timeout_cannot_register_the_previous_time(self):
        self.request("schedule_task", self.schedule)
        old = self.posted_card()
        self.client.chat_update.side_effect = TimeoutError("private")
        self.request("schedule_task", {**self.schedule, "cron": "0 10 * * 1"}, "100.2")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        notice = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("カードの表示を確認できませんでした", notice)
        self.assertNotIn("private", notice)
        self.press(old)
        self.press(self.client.chat_update.call_args.kwargs)
        self.assertFalse(self.tasks())

    def test_improvement_requires_admin_and_applies_to_both_models(self):
        rule = "実験ごとの表を先頭に置く。"
        args = {"kind": "instruction", "reason": "数字を比較したい", "instruction": rule}
        self.request("propose_improvement", args)
        card, reply = [c.kwargs for c in self.client.chat_postMessage.call_args_list]
        self.assertEqual(card["channel"], "C9")
        self.assertIn("<@U1>さんから改善要望が届きました", card["blocks"][0]["text"]["text"])
        self.assertEqual(card["blocks"][1]["text"]["text"], rule)
        self.assertNotIn("いつもの集計", str(card))
        self.assertEqual((reply["channel"], reply["thread_ts"]), ("C1", "100.1"))
        receipt = reply["blocks"][0]["text"]
        self.assertEqual(receipt, "改善要望として受け取り、管理チャンネルに送りました。\n\n**改善要望の内容**\n" + rule)
        self.assertIn(receipt, threadstate.get(self.KEY)["context"]["exchanges"][-1]["text"])
        self.request("propose_improvement", args, ts="100.15")
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        duplicate = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("確認待ち", duplicate)
        self.assertNotIn("送りました", duplicate)
        button = card["blocks"][-1]["elements"][0]
        self.assertEqual(button["action_id"], "improvement_source")
        for user in ("U1", "U9"):
            self.assertFalse(controls.improvements().instructions("C1"))
            body = {"user": {"id": user}, "channel": {"id": "C9"}, "message": {"ts": "200.1"}, "actions": [button]}
            self.bot.on_improvement(mock.Mock(), body, self.client)
        for ts, model in [("100.2", "opus"), ("100.3", "sol")]:
            self.request(None, {}, ts, model)
            self.assertIn(rule, self.runs[-1][1].prompt)
        self.assertFalse(controls.improvements().instructions("C2"))

    def test_same_request_can_propose_code_without_editing_or_adding_a_rule(self):
        with mock.patch.object(feedback, "start") as start:
            self.request("propose_improvement", {"kind": "code", "reason": "数字を比較したい", "include_answer": True,
                                                  "instruction": "集計表を並べ替えるボタンを追加する。"}, model="opus")
            start.assert_not_called()
        card, reply = [c.kwargs for c in self.client.chat_postMessage.call_args_list]
        self.assertEqual((card["channel"], reply["channel"]), ("C9", "C1"))
        self.assertIn("<@U1>", str(card))
        self.assertIn("集計表を並べ替えるボタンを追加する。\n\n応答", reply["text"])
        self.assertEqual([button["action_id"] for button in card["blocks"][-1]["elements"]],
                         ["improvement_code", "improvement_reject"])
        self.assertFalse(controls.improvements().instructions("C1"))

    def test_codex_can_finish_with_just_a_proposal_but_a_failed_turn_never_sends_it(self):
        args = dict(kind="instruction", reason="数値を比較したい。", instruction="単位をそろえる。")

        def stream(cmd, prompt, profile, env, receive):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            self.assertFalse(request_tools._call(directory, context, "propose_improvement", args)["isError"])
            receive({"type": event})
            return 0

        with mock.patch("src.codex.stream", stream), mock.patch("src.codex.CODEX_BIN", "/bin/true"):
            for event, ts in (("turn.failed", "100.1"), ("turn.completed", "100.2")):
                self.bot.on_mention({"user": self.owner, "channel": "C1", "ts": ts,
                                     "text": "<@BOT> sol 今後は単位をそろえてほしい"}, self.client)
        error, card, reply = [c.kwargs for c in self.client.chat_postMessage.call_args_list]
        self.assertEqual((error["channel"], card["channel"], reply["channel"]), ("C1", "C9", "C1"))
        self.assertNotIn("送りました", error["text"])
        self.assertIn("送りました", reply["text"])
        self.assertNotIn("取得できません", reply["text"])

    def research_profile(self):
        research = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(mock.patch.object(profiles, "current", return_value=research))
        self.enterContext(mock.patch.object(config, "ALLOWED_USER_IDS", {self.owner}))
        self.client.conversations_replies.return_value = {"messages": []}
        return research

    def experiment_args(self):
        self.research_profile()
        (self.folder / "compare.py").write_text("print(1)\n")
        return dict(title="二つの設定の精度を比較", command="python compare.py", gpu_index=-1,
                    start_message="精度の差を集計して、{eta}に報告するね。", report_seconds=180)

    def test_dismiss_while_model_is_busy_only_cancels_the_visible_experiment(self):
        args = self.experiment_args()
        self.request("propose_experiment", args)
        old = self.posted_card()
        with ThreadPoolExecutor(max_workers=1) as workers, self.bot.thread_lock(self.KEY):
            workers.submit(self.press, old, confirm=False).result(timeout=3)
            self.assertIn("取り消しました", self.client.chat_update.call_args.kwargs["text"])
            self.assertFalse(threadstate.get(self.KEY)["experiment_cards"])
        self.request("propose_experiment", {**args, "title": "別の実験"}, "100.2")
        self.press(old, confirm=False)
        current = threadstate.get(self.KEY)["experiment_cards"][self.owner]
        self.assertNotEqual(current["ts"], old["ts"])
        self.assertEqual(current["values"]["title"], "別の実験")
        self.client.chat_update.assert_called_once()

    def test_both_providers_post_a_single_experiment_card_and_can_revise_with_an_answer(self):
        args = {**self.experiment_args(), "title": "Hit@1を比較"}
        for index, model in enumerate(("astra", "opus"), 1):
            with self.subTest(model=model), mock.patch.object(self.bot.reply_records, "register") as register:
                ts = f"100.{index}"
                goal = "研究の問い " + ts
                (self.folder / "AGENTS.md").write_text(goal)
                self.request("propose_experiment", args, ts, model)
                self.assertIn(goal, self.runs[-1][0])
                self.assertEqual(threadstate.review_targets()["C1"]["owner"], self.owner)
                self.assertEqual(self.client.chat_postMessage.call_count, index)
                card = self.posted_card()
                self.assertEqual(card["text"], "実験案\n" + args["title"] + "\nCPUのみ")
                self.assertEqual([b["type"] for b in card["blocks"]], ["header", "section", "context", "actions"])
                self.assertEqual([b["text"]["text"] for b in card["blocks"][:2]], ["実験案", args["title"]])
                self.assertEqual([b["action_id"] for b in card["blocks"][-1]["elements"]],
                                 ["experiment_start", "experiment_dismiss"])
                register.assert_called_once_with("C1", "100.1", card["ts"], mock.ANY, updated_card=False)
                state = threadstate.get(self.KEY)
                self.assertEqual(state["experiment_cards"][self.owner]["values"]["title"], args["title"])
                self.assertEqual(state["turns"], {})
                self.assertIn(args["title"], state["context"]["exchanges"][-1]["text"])
                self.assertNotIn("応答", state["context"]["exchanges"][-1]["text"])
        self.client.chat_update.assert_called_once()
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], "200.1")
        self.assertEqual(len((self.folder / "usage.jsonl").read_text().splitlines()), 2)

        self.request("propose_experiment", {**args, "title": "別の条件で比較", "include_answer": True}, "100.3")
        answer, revised = (call.kwargs for call in self.client.chat_postMessage.call_args_list[2:])
        self.assertEqual([answer["thread_ts"], revised["thread_ts"]], ["100.1", "100.1"])
        self.assertEqual(answer["text"], "応答")
        self.assertIn("別の条件で比較", revised["text"])
        self.assertEqual(revised["blocks"][-1]["elements"][0]["action_id"], "experiment_start")
        self.assertEqual(threadstate.get(self.KEY)["experiment_cards"][self.owner]["ts"], "200.4")
        self.assertIn("差し替え済み", self.client.chat_update.call_args.kwargs["text"])

    def test_changed_experiment_invalidates_start_even_if_another_receipt_fails_first(self):
        args = self.experiment_args()
        self.request("propose_experiment", args)
        old = threadstate.get(self.KEY)["experiment_cards"][self.owner]
        requests = [dict(name="propose_experiment", arguments={**args, "gpu_index": 0}),
                    dict(name="propose_improvement", arguments={})]
        with (mock.patch.object(request_tools, "read_requests", return_value=requests),
              mock.patch.object(controls, "submit_admin", return_value="提案を送りました。"),
              mock.patch.object(self.bot.slack_delivery, "post_reply", side_effect=TimeoutError())):
            self.request(None, {}, ts="100.2")
        self.assertIsNone(controls.matching_card(self.KEY, self.owner, "experiment", old["ts"], old["token"]))

    def test_missing_script_does_not_send_a_premature_answer_or_create_a_card(self):
        args = {**self.experiment_args(), "command": "python missing.py"}
        self.request("propose_experiment", {**args, "include_answer": True})
        self.client.chat_postMessage.assert_called_once()
        notice = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("開始カードを作れませんでした", notice)
        self.assertNotIn("応答", notice)
        self.assertNotIn("応答", threadstate.get(self.KEY)["context"]["exchanges"][-1]["text"])
        self.assertNotIn("experiment_cards", threadstate.get(self.KEY))

        proposals = [dict(name="propose_experiment", arguments=args),
                     dict(name="set_thread_watch", arguments={"enabled": False})]
        with mock.patch.object(request_tools, "read_requests", return_value=proposals):
            self.request(None, {}, ts="100.2")
        self.assertTrue(threadstate.get(self.KEY)["mentions_only"])
        notice = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("@Research Agent", notice)
        self.assertIn("メンションされたときだけ", notice)
        self.assertNotIn("応答", notice)
        self.request("propose_experiment", args, ts="100.3")
        self.assertNotIn("メンションされたときだけ", self.client.chat_postMessage.call_args.kwargs["text"])
        proposals[-1]["arguments"]["enabled"] = True
        with mock.patch.object(request_tools, "read_requests", return_value=proposals):
            self.request(None, {}, ts="100.4")
        self.assertIn("自動返信を再開", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_paper_figure_alone_is_delivered_on_both_clis(self):
        from src import claude, codex

        profile = profiles.load("research", {"work_dir": str(self.folder), "experiments": False})
        profiles.current.return_value = profile
        target = controls.scope(profile)
        threadstate.update(self.KEY, experiment=dict(
            channel="C1", owner=self.owner, title="比較", scope=target, phase="sent", code=0,
            command="python train.py", figure={"code": "fig.subplots()", "source": "hash", "width_mm": 100}))
        self.client.conversations_replies.return_value = {"messages": []}
        self.enterContext(mock.patch.object(codex, "CODEX_BIN", "/bin/true"))
        self.enterContext(mock.patch.object(self.bot.Turn, "reader", return_value=nullcontext()))

        def stream(cmd, prompt, profile, env, receive):
            root = profile.request_dir
            context = json.loads((root / "context.json").read_text())
            tools = {t["name"] for t in request_tools._tools(context)}
            self.assertNotIn("propose_experiment", tools)
            self.assertIn("prepare_paper_figure", tools)
            self.assertIn("100 mm", prompt)
            request_tools._call(root, context, "prepare_paper_figure", size)
            if broken:
                (root / "figure.json").write_text("{")
            receive(event)
            return code

        for i, (cli, name, event) in enumerate((
            (claude, "opus", {"type": "result", "subtype": "success", "result": ""}),
            (codex, "astra", {"type": "turn.completed"}),
        ), 1):
            size = {} if name == "opus" else {"width_mm": 85}
            prompt = "論文用に出して" if not size else "幅85mmで出して"
            for code, broken in ((0, False), (1, False), (0, True)):
                with (mock.patch.object(cli, "stream", stream),
                      mock.patch.object(self.bot.experiments, "publish_figure") as publish):
                    self.client.chat_postMessage.reset_mock()
                    self.bot.on_mention({"user": self.owner, "channel": "C1", "thread_ts": "100.1",
                                         "ts": f"11{i}.{2 if broken else code}", "text": f"<@BOT> {name} {prompt}"}, self.client)
                    if code or broken:
                        publish.assert_not_called()
                        if broken:
                            self.assertIn("作図の指定", self.client.chat_postMessage.call_args.kwargs["text"])
                    else:
                        publish.assert_called_once_with(self.client, self.KEY, self.owner, target, size)
                        self.client.chat_postMessage.assert_not_called()
        # 本文の再開では図を送り直さない。本文の送信中に研究先が変われば図も止める。
        for ts, moved in (("113.1", False), ("113.2", True)):
            def refuse(**kwargs):
                if moved:
                    profiles.current.return_value = None
                raise ConnectionRefusedError()

            with mock.patch.object(self.bot.experiments, "publish_figure") as publish:
                with mock.patch.object(self.client, "chat_postMessage", side_effect=refuse):
                    self.request("prepare_paper_figure", size, ts)
                pending = threadstate.get(self.KEY)["replies"][ts]
                with mock.patch("time.time", return_value=pending["retry_at"] + 1):
                    self.bot.retry_replies(self.client)
                if moved:
                    publish.assert_not_called()
                else:
                    publish.assert_called_once_with(self.client, self.KEY, self.owner, target, size)
            sent = threadstate.get(self.KEY)["deliveries"][ts]["status"]
            self.assertEqual(sent, "access_changed" if moved else "sent")
        profiles.current.return_value = profile
        self.owner = "U2"
        self.request(None, {}, "100.3")
        self.assertFalse(self.runs[-1][2]["paper"])
        self.assertNotIn("prepare_paper_figure", {t["name"] for t in request_tools._tools(self.runs[-1][2])})

    def test_invalid_experiment_does_not_hide_answer_before_valid_schedule(self):
        experiment = {**self.experiment_args(), "command": "python -c pass"}
        proposals = [dict(name="propose_experiment", arguments=experiment),
                     dict(name="schedule_task", arguments={**self.schedule, "timezone": "Asia/Tokyo",
                                                          "include_answer": True})]
        with mock.patch.object(request_tools, "read_requests", return_value=proposals):
            self.request(None, {})
        error, reply, card = [c.kwargs for c in self.client.chat_postMessage.call_args_list]
        self.assertIn("開始カードを作れませんでした", error["text"])
        self.assertEqual(reply["text"], "応答")
        self.assertIn("登録", card["text"])
        self.assertEqual(threadstate.get(self.KEY)["context"]["exchanges"][-1]["text"].count("応答"), 1)

    def test_card_delivery_timeout_does_not_retry_or_report_success(self):
        args = self.experiment_args()
        self.client.chat_postMessage.side_effect = [TimeoutError("private"), {"ts": "200.2"}]
        self.request("propose_experiment", args)
        attempt, notice = [c.kwargs for c in self.client.chat_postMessage.call_args_list]
        self.assertEqual(attempt["text"], "実験案\n" + args["title"] + "\nCPUのみ")
        self.assertIn("確認できませんでした", notice["text"])
        self.assertNotIn("private", notice["text"])
        self.assertNotIn("experiment_cards", threadstate.get(self.KEY))

        # 先に出す本文の受領が不明な場合も、後続の予定で同じ本文を繰り返さない。
        proposals = [dict(name="propose_experiment", arguments={**args, "include_answer": True}),
                     dict(name="schedule_task", arguments={**self.schedule, "timezone": "Asia/Tokyo",
                                                          "include_answer": True})]
        posted = self.client.chat_postMessage
        posted.reset_mock()
        posted.side_effect = [TimeoutError(), {"ts": "201.2"}, {"ts": "201.3"}]
        self.client.auth_test.return_value = {"bot_id": "B1"}
        with mock.patch.object(request_tools, "read_requests", return_value=proposals):
            self.request(None, {}, "100.2")
        texts = [c.kwargs["text"] for c in posted.call_args_list]
        self.assertEqual(texts.count("応答"), 1)
        self.assertIn("登録", texts[-1])
        pending = threadstate.get(self.KEY)["replies"]["100.2"]
        body = dict(posted.call_args_list[0].kwargs, bot_id="B1", ts="201.1")
        self.client.conversations_replies.side_effect = [
            {"messages": [dict(body, thread_ts="100.9"), dict(body, bot_id="B2")]}, {"messages": [body]}]
        with mock.patch("time.time", return_value=pending["retry_at"] + 1):
            self.bot.retry_replies(self.client)
        pending = threadstate.get(self.KEY)["replies"]["100.2"]
        with mock.patch("time.time", return_value=pending["retry_at"] + 1):
            self.bot.retry_replies(self.client)
            self.bot.retry_replies(self.client)
        state = threadstate.get(self.KEY)
        self.assertNotIn("replies", state)
        self.assertEqual(state["deliveries"]["100.2"]["status"], "sent")
        for text in ("応答", args["title"], self.schedule["task"]):
            self.assertEqual(state["context"]["exchanges"][-1]["text"].count(text), 1)
        self.assertEqual(posted.call_count, 3)
        self.assertEqual(list(self.bot.reply_records.posts(self.folder, "C1")), [("100.1", "201.1", pending["reply_id"])])

        # 1枚目の送信中に利用権限を失ったら、2枚目とその通知を出さない。
        posted.reset_mock()

        def revoke(**kwargs):
            if kwargs["text"].startswith("実験案"):
                config.ALLOWED_USER_IDS.clear()
            return {"ts": f"210.{posted.call_count}"}

        posted.side_effect = revoke
        proposals[0]["arguments"]["include_answer"] = True
        with mock.patch.object(request_tools, "read_requests", return_value=proposals):
            self.request(None, {}, "100.3", thread="100.3")
        self.assertEqual(posted.call_count, 2)
        state = threadstate.get("C1:100.3")
        self.assertTrue(state.get("experiment_cards"))
        self.assertEqual(state["deliveries"]["100.3"]["status"], "access_changed")
        self.assertNotIn("schedule_cards", state)
        self.assertNotIn("replies", state)

    def test_reconnect_with_a_card_rechecks_access_and_only_retries_unsent_text(self):
        for i, revoked in enumerate((False, True), 1):
            ts = f"110.{i}"
            key = f"C1:{ts}"
            posted = self.client.chat_postMessage
            posted.reset_mock()
            posted.side_effect = [ConnectionRefusedError(), {"ts": f"201.{i}"}, {"ts": f"202.{i}"}]
            self.request("schedule_task", {**self.schedule, "include_answer": True}, ts, thread=ts)
            pending = threadstate.get(key)["replies"][ts]
            self.assertNotIn("receipt", pending)
            allowed = set() if revoked else config.ALLOWED_USER_IDS
            with mock.patch.object(config, "ALLOWED_USER_IDS", allowed), mock.patch("time.time", return_value=pending["retry_at"] + 1):
                self.bot.retry_replies(self.client)
                self.bot.retry_replies(self.client)
            texts = [c.kwargs["text"] for c in posted.call_args_list]
            self.assertEqual(texts[1:], ["この定期実行を登録しますか？"] + ([] if revoked else ["応答"]))
            self.assertTrue(all(c.kwargs["thread_ts"] == ts for c in posted.call_args_list))
            self.assertEqual(threadstate.get(key)["deliveries"][ts]["status"], "access_changed" if revoked else "sent")
            self.assertEqual(len(self.runs), i)
            self.assertEqual(controls.store().list(self.owner, "C1", ts), [])

        # 本文の送信中に作業場が変わったら、送達の成否にかかわらずカードも再送も止める。
        for ts, failed in (("111.1", False), ("111.2", True)):
            def move(**kwargs):
                profiles.current.return_value = None
                if failed:
                    raise ConnectionRefusedError()
                return {"ts": "201.3"}

            with mock.patch.object(self.client, "chat_postMessage", side_effect=move) as send:
                self.request("schedule_task", {**self.schedule, "include_answer": True}, ts, thread=ts)
                profiles.current.return_value = self.profile
                with mock.patch("time.time", return_value=time.time() + 3600):
                    self.bot.retry_replies(self.client)
                send.assert_called_once()
                self.assertEqual(send.call_args.kwargs["text"], "応答")
            state = threadstate.get(f"C1:{ts}")
            self.assertEqual(state["deliveries"][ts]["status"], "access_changed")
            self.assertNotIn("schedule_cards", state)
            self.assertNotIn("replies", state)
            self.assertFalse(state.get("context", {}).get("exchanges"))

        # 本文は送信済み。カードの処理中に中断し、再開前に依頼者の利用権限がなくなる。
        posted.reset_mock()
        posted.side_effect = [{"ts": "203.1"}, KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.request("schedule_task", {**self.schedule, "include_answer": True})
        self.assertTrue(threadstate.get(self.KEY)["replies"]["100.1"]["body_sent"])
        with mock.patch.object(config, "ALLOWED_USER_IDS", {"U2"}):
            self.bot.retry_replies(self.client)
        state = threadstate.get(self.KEY)
        self.assertEqual(state["deliveries"]["100.1"]["status"], "access_changed")
        self.assertNotIn("replies", state)
        self.assertFalse(state.get("context", {}).get("exchanges"))
        self.assertEqual(posted.call_count, 2)

    def test_admin_can_request_a_known_model_without_enabling_research_tools(self):
        updates = controls.model_updates
        with (mock.patch.multiple(config, ADMIN_CHANNEL_ID="C1", ADMIN_MODEL="astra"),
              mock.patch.dict(config.MODELS),
              mock.patch.object(profiles, "current", return_value=self.profile),
              mock.patch.object(profiles, "from_info", return_value=self.profile),
              mock.patch.object(updates.model_catalog, "discover", return_value={}),
              mock.patch.object(updates, "_available", return_value=True) as check):
            self.request("propose_default_model", {"model": "Sol", "pending_message": "確認待ちです。",
                                                   "approved_message": "承認されました。ここでも次の依頼から使えます。"})
            _, _, context = self.runs[-1]
            self.assertIn("propose_default_model", {t["name"] for t in request_tools._tools(context)})
            self.assertFalse(context["experiments"])
            check.assert_called_once_with(config.MODELS["sol"], "medium")
            self.client.chat_postMessage.assert_called_once()
            card = self.client.chat_postMessage.call_args_list[0].kwargs
            self.assertEqual(card["channel"], "C1")
            self.assertEqual(updates.defaults_for("C1", self.profile), ("astra", "medium"))
            updates.respond(self.client, {
                "user": {"id": "U9"}, "channel": {"id": "C1"}, "message": {"ts": "200.1"},
                "actions": [card["blocks"][-1]["elements"][0]],
            })
            self.assertEqual(updates.defaults_for("C1", self.profile), (config.MODELS["sol"]["id"], "medium"))

    def test_default_effort_uses_the_channel_model_in_existing_and_new_threads(self):
        research = profiles.load("research", {"work_dir": str(self.folder), "model": "opus"})
        self.client.conversations_replies.return_value = {"messages": []}
        threadstate.update("C1:150.1", model="sol")
        with (mock.patch.object(profiles, "current", return_value=research),
              mock.patch.object(config, "ALLOWED_USER_IDS", {self.owner}),
              mock.patch.object(controls.model_updates, "_available", return_value=True) as check):
            self.request("propose_default_model", {"effort": "high", "pending_message": "管理者に確認中です。",
                                                   "approved_message": "承認されました！ここでも次の依頼から使えます。"})
            check.assert_called_once_with(config.MODELS["opus"], "high")
            card, reply = [post.kwargs for post in self.client.chat_postMessage.call_args_list]
            self.assertEqual((card["channel"], reply["channel"]), ("C9", "C1"))
            self.assertNotIn("承認されました", str(card))
            self.assertIn("すべてのスレッド", card["text"])
            self.assertEqual(reply["text"], "管理者に確認中です。\nOpus（high）")
            self.client.conversations_replies.return_value = {"messages": [{"ts": "100.1"}]}
            controls.model_updates.respond(self.client, {
                "user": {"id": "U9"}, "channel": {"id": "C9"}, "message": {"ts": "200.1"},
                "actions": [card["blocks"][-1]["elements"][0]],
            })
            notice = self.client.chat_postMessage.call_args.kwargs
            self.assertEqual((notice["channel"], notice["thread_ts"]), ("C1", "100.1"))
            self.assertEqual(notice["text"], "承認されました！ここでも次の依頼から使えます。\nOpus（high）")
            self.client.conversations_replies.return_value = {"messages": []}
            with (mock.patch.object(self.bot, "run_claude", return_value=("応答", None, False)) as claude_run,
                  mock.patch.object(self.bot, "run_codex", return_value=("応答", None, False)) as codex_run):
                for thread, prompt in (("100.1", "続き"), ("150.1", "続き"), ("200.1", "新しい依頼"),
                                       ("300.1", "sol 新しい依頼"), ("400.1", "sol low 新しい依頼")):
                    self.bot.on_mention({"user": self.owner, "channel": "C1", "thread_ts": thread,
                                         "ts": thread + "5", "text": f"<@BOT> {prompt}"}, self.client)
                self.assertEqual([(call.args[2], call.args[3].effort) for call in claude_run.call_args_list],
                                 [("opus", "high")] * 3)
                self.assertEqual([call.args[3].effort for call in codex_run.call_args_list], ["high", "low"])

    def test_experiment_context_requires_matching_channel_workspace_and_access(self):
        run = dict(channel="C1", owner=self.owner, scope="lab", title="比較", command="python compare.py", code=0)
        context = self.bot.experiments.context
        allowed = {self.owner}
        self.assertIn("python compare.py", context(self.KEY, run, self.owner, allowed, "lab"))
        for key, members, target in (("C2:100.1", allowed, "lab"), (self.KEY, set(), "lab"),
                                     (self.KEY, allowed, "other")):
            self.assertEqual(context(key, run, self.owner, members, target), "")
