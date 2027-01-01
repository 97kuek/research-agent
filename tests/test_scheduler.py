"""実際の予定と利用量の記録を一時フォルダに置き、CLI と Slack だけを差し替える。"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest import mock
from uuid import uuid4

from slack_sdk.errors import SlackApiError

from bot_case import config, discover_notion
from src import controls, notion, profiles, request_tools, scheduler, sessions, skill_settings
from src import threadstate, weekly_report, workspace
from src.turn import serve_tools
from src.prompts import render


class SchedulerCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(threadstate, "THREADS_FILE", self.root / "threads.sqlite3"))
        self.enterContext(mock.patch.object(config, "ALLOWED_USER_IDS", {"U1"}))
        work = self.root / "work"
        work.mkdir()
        self.profile = profiles.load("research", dict(work_dir=str(work), model="opus", effort="low"))
        self.lookup = self.enterContext(mock.patch.object(profiles, "from_info", return_value=self.profile))
        self.client = mock.Mock(spec=["conversations_info", "auth_test", "conversations_replies", "conversations_history"])
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.return_value = {"messages": []}
        self.info = {"id": "C1", "is_member": True, "is_archived": False, "is_ext_shared": False}
        self.client.conversations_info.return_value = {"channel": self.info}
        self.turn = self.enterContext(mock.patch("src.isolated.run_once", autospec=True,
                                                 return_value=("集計結果", "job-session", False)))
        self.post = self.enterContext(mock.patch("src.slack_delivery.post_reply", return_value="200.1"))
        self.upload = self.enterContext(mock.patch("src.slack_delivery.upload_outbox"))
        self.store = controls.store()
        self.params = dict(
            owner="U1", channel="C1", thread="100.1", task="昨日の売上を商品別に集計して",
            cron="0 8 * * *", timezone="Asia/Tokyo", lead_minutes=15, model="sol", effort="high",
            scope=controls.scope(self.profile), now=datetime.fromisoformat("2026-02-10T06:00:00+09:00").timestamp(),
        )
        self.job = self.store.save(**self.params)
        self.due = self.job["next_at"]
        self.start = self.due - 15 * 60

    def prepare(self, offset=0):
        run = self.store.claim(self.start + offset)
        with mock.patch.object(scheduler, "time") as clock:
            clock.time.return_value = self.start + offset + 5
            scheduler.execute(self.client, self.store, run)
        return run

    def deliver(self, ready):
        scheduler.deliver(self.client, self.store, ready)

    def prepare_delivery(self):
        self.prepare()
        self.turn.assert_called_once()
        return self.store.take_ready(self.due)

    def assert_delivery_blocked(self, ready):
        self.deliver(ready)
        self.post.assert_not_called()
        self.upload.assert_not_called()


class SchedulerTest(SchedulerCase):
    def test_only_idle_standard_weekly_delivery_is_skipped_and_next_week_still_runs(self):
        self.store.change(self.job["id"], 1, "U1", "C1", "100.1", "delete", self.start)
        with mock.patch.object(weekly_report.time, "time", return_value=self.start):
            weekly_report.register(self.store, "C1", "U1", self.profile)
        job, = self.store.list("U1", "C1", "")
        due = job["next_at"]
        path = self.root / "usage.jsonl"
        event = dict(reply_id="a", channel="C2", model="opus", success=True,
                     timestamp=datetime.fromtimestamp(due - 10).astimezone().isoformat())
        path.write_text(json.dumps(event) + "\n")
        with mock.patch.object(weekly_report.time, "time", return_value=due):
            run = self.store.claim(due)
            with (mock.patch.object(scheduler, "Usage") as usage,
                  mock.patch.object(scheduler.memory, "prepare") as memories):
                scheduler.execute(self.client, self.store, run)
            usage.assert_not_called()
            memories.assert_not_called()
            self.turn.assert_not_called()
            self.assertIsNone(self.store.take_ready(due))
            self.assertIn("利用レポート", weekly_report.on_demand(self.store, "U1", "C1", job["scope"]))
            for change in (dict(task="今週の進捗を報告"), dict(cron="0 8 * * 5"), dict(model="opus")):
                with self.subTest(change=change):
                    self.assertTrue(weekly_report.materials(run | change, scheduled=True))
            with mock.patch.object(controls.Improvements, "applied_since", return_value=["集計方法を変更"]):
                self.assertIn("集計方法を変更", weekly_report.materials(run, scheduled=True))
            experiment = dict(channel="C1", id="e", title="再測定", owner="U1", scope=job["scope"], ended=due - 1, code=1)
            with mock.patch.object(threadstate, "experiments", return_value={"C1:1.2": experiment}):
                self.assertIn("再測定", weekly_report.materials(run, scheduled=True))
            path.unlink()
            self.assertIn("利用記録を確認できません", weekly_report.materials(run, scheduled=True))
        next_job, = self.store.list("U1", "C1", "")
        self.assertEqual(next_job["last_status"], "skipped")
        next_due = next_job["next_at"]
        self.assertEqual(next_due, due + 7 * 86400)
        event.update(channel="C1", timestamp=datetime.fromtimestamp(next_due - 10).astimezone().isoformat())
        path.write_text(json.dumps(event) + "\n")
        with mock.patch.object(weekly_report.time, "time", return_value=next_due):
            scheduler.execute(self.client, self.store, self.store.claim(next_due))
        self.turn.assert_called_once()
        # 一時的なロックが解けたらスレッドの登録だけをやり直す。
        with mock.patch.object(sessions, "register", wraps=sessions.register,
                               side_effect=[sqlite3.OperationalError("busy"), mock.DEFAULT]):
            self.deliver(self.store.take_ready(next_due))
        self.assertTrue(sessions.is_registered("C1:200.1"))
        self.post.assert_called_once()
        self.upload.assert_called_once()
        self.assertEqual(self.store.list("U1", "C1", "")[0]["last_status"], "sent")

    def test_weekly_report_uses_only_this_research_and_posts_a_new_thread(self):
        self.store.change(self.job["id"], 1, "U1", "C1", "100.1", "delete", self.start)
        scope = self.params["scope"]
        threadstate.update("_research_review:C1", scope=scope, owner="U1")
        with mock.patch.object(weekly_report.time, "time", return_value=self.start):
            weekly_report.sync(self.client, self.store)
        job, = self.store.list("U1", "C1", "100.2")
        self.assertEqual((job["model"], job["effort"]), (None, None))
        threadstate.update(scheduler.model_updates.KEY, channels={
            "C1": dict(id="astra", base="opus", effort="high", base_effort="low")})
        due = job["next_at"]
        for i, (channel, when, scope_id, code) in enumerate([
            ("C1", due - 7 * 86400, scope, 0), ("C1", due - 5, scope, 1),
            ("C2", due - 10, scope, 0), ("C1", due - 30, "other", 0), ("C1", due, scope, 0)
        ]):
            threadstate.update(f"{channel}:1.{i}", experiment=dict(channel=channel, id=str(i), title=f"確認{i}",
                               owner="U1", scope=scope_id, ended=when, code=code, permalink=f"https://test/{i}"))
        self.enterContext(mock.patch.multiple(config, ADMIN_CHANNEL_ID="C9", ADMIN_USER_IDS={"U1"}))
        with controls.improvements()._db(write=True) as db:
            for i, (state, source) in enumerate([("all", "C2"), ("source", "C1"), ("source", "C2"),
                                                 ("undo", "C1"), ("code", "C1")]):
                db.execute("""INSERT INTO improvements (id,admin,source,reason,instruction,reviewed,state)
                              VALUES (?,'C9',?,'確認',?,?,?)""", (str(i), source, f"変更{i}", due - 10, state))
        models = [("gpt-6.2-sol", 3), ("gpt-6.3-astra", 2), ("claude-opus-5-5", 1), ("gpt-6-luna", 1)]
        self.enterContext(mock.patch.object(weekly_report.usage_report, "weekly_models", return_value=models))
        with mock.patch.object(weekly_report.time, "time", return_value=due):
            context, _ = controls.prepare(self.root, "U1", "C1", "100.3", scope, research=True)
            env = {}
            with serve_tools(self.client, "C1", "U1", {"U1"}, scope, self.root, context, env):
                def read():
                    return request_tools._call(self.root, context, "read_usage_report", {}, env[request_tools.READER_KEY])
                manual = read()
                self.assertFalse(manual["isError"])
                self.assertTrue(context["weekly_read"])
                self.info["is_ext_shared"] = True
                self.assertTrue(read()["isError"])
                self.info["is_ext_shared"] = False
            self.assertEqual(self.store.list("U1", "C1", "100.3"), [job])
            self.assertNotIn("weekly_report", controls.prepare(self.root, "U2", "C1", "100.3", scope, research=True)[0])
            self.assertNotIn("weekly_report", controls.prepare(self.root, "U1", "C1", "100.3", scope,
                                                               external=True, research=True)[0])
            scheduler.execute(self.client, self.store, self.store.claim(due))
        prompt = self.turn.call_args.args[0]
        self.assertEqual((self.turn.call_args.args[1], self.turn.call_args.args[2].effort), ("astra", "high"))
        reply = manual["content"][0]["text"]
        self.assertNotIn("Tips", job["task"])
        self.assertIn(render("weekly_format").strip(), reply)
        self.assertIn(job["task"], reply)
        self.assertEqual(reply[reply.index(job["task"]):], prompt[prompt.index(job["task"]):])
        data = json.loads(prompt.splitlines()[-1])
        self.assertEqual(data["終了した実験"], {"合計": 2, "成功": 1, "失敗": 1})
        self.assertEqual({r["リンク"] for r in data["実験"]}, {"https://test/0", "https://test/1"})
        self.assertNotIn("更新のあったスキル", data)
        self.assertEqual(data["今週反映した改善"], ["変更0", "変更1"])
        self.assertEqual(data["使用したモデル"], [
            {"モデル": "Sol 6.2", "回数": 3}, {"モデル": "Astra 6.3", "回数": 2},
            {"モデル": "Opus 5.5", "回数": 1}, {"モデル": "Luna 6", "回数": 1},
        ])
        self.assertNotIn("削減時間", prompt)
        self.assertIsNone(self.turn.call_args.args[2].request_dir)
        self.deliver(self.store.take_ready(due))
        self.assertIsNone(self.post.call_args.args[2])
        self.assertTrue(sessions.is_registered("C1:200.1"))
        self.assertEqual(self.upload.call_args.args[2], "200.1")
        self.assertTrue(json.loads((self.root / "usage.jsonl").read_text())["weekly"])

    def test_each_run_uses_a_fresh_session_and_outbox(self):
        key = sessions.thread_key("C1", "100.1")
        sessions.save(key, "manual-session", "codex")
        threadstate.update(key, model="astra", effort="medium", brief="対話の内容")
        run = self.prepare()
        prompt, _, profile, _, _ = self.turn.call_args.args
        self.assertTrue(profile.transient)
        self.assertNotIn("対話の内容", prompt + profile.prompt)
        self.assertNotIn("read_research_guide", prompt)
        self.assertNotIn("論文", prompt)
        self.assertFalse(profile.request_dir.exists())
        self.client.conversations_replies.assert_not_called()
        outbox = workspace.outbox_dir(self.profile.work_dir, f"job-{run['run_id']}")
        self.assertEqual(profile.edit_dir, outbox)

        def check_files(*args, can_share):
            self.post.assert_called_once()
            self.assertTrue(can_share())
            with mock.patch.object(scheduler.memory, "check", side_effect=PermissionError):
                self.assertFalse(can_share())
            self.info["is_ext_shared"] = True
            self.assertFalse(can_share())

        self.upload.side_effect = check_files
        self.deliver(self.store.take_ready(self.due))
        self.info["is_ext_shared"] = False
        self.post.assert_called_once_with(self.client, "C1", "100.1", "集計結果", metadata=mock.ANY,
                                          reply_id=mock.ANY, footer=mock.ANY)
        self.upload.assert_called_once_with(self.client, "C1", "100.1", outbox, can_share=mock.ANY)
        self.assertEqual(sessions.get(key)["codex"]["id"], "manual-session")
        self.prepare(offset=86400)
        self.assertNotEqual(self.turn.call_args.args[2].edit_dir, outbox)

    def test_scheduled_paper_history_defaults_to_delivery_thread_and_rechecks_channel_access(self):
        run = self.store.claim(self.start)
        self.client.conversations_replies.return_value = {"messages": [
            dict(ts="101.1", thread_ts="100.1", text="前回 <https://arxiv.org/abs/2401.12345>", bot_id="B1")
        ]}
        env = {}
        with scheduler._scheduled_tools(self.client, self.store, run, self.profile, env) as profile:
            root = profile.request_dir
            context = json.loads((root / "context.json").read_text())
            self.assertEqual({t["name"] for t in request_tools._tools(context)},
                             {"read_research_guide", "read_paper_history"})
            if not (root / "reader.sock").is_socket():
                self.skipTest("ローカルソケットを作成できない環境")

            def read(**options):
                return request_tools._call(root, context, "read_paper_history", options, env[request_tools.READER_KEY])

            with self.assertRaises(ValueError):
                read(thread="200.2")
            self.assertEqual(json.loads(read()["content"][0]["text"])["posts"][0]["ids"], ["arXiv:2401.12345"])
            self.client.conversations_history.return_value = {"messages": [
                dict(ts="99.1", bot_id="B1", text="手動で紹介 PMID:1234"),
            ]}
            history = json.loads(read(scope="channel")["content"][0]["text"])
            self.assertEqual(history["posts"][0]["ids"], ["PMID:1234"])
            self.info["is_ext_shared"] = True
            with self.assertLogs("src.request_tools", level="WARNING"):
                self.assertTrue(read(scope="channel")["isError"])
            self.client.conversations_history.assert_called_once_with(channel="C1", limit=100)
            self.client.conversations_replies.assert_called_once_with(channel="C1", ts="100.1", limit=100)

    def test_failed_turn_holds_partial_attachment(self):
        def fail(*args):
            outbox = args[2].edit_dir
            outbox.mkdir(parents=True)
            (outbox / "draft.txt").write_text("作成中")
            return "処理に失敗しました。", None, True

        self.turn.side_effect = fail
        self.deliver(self.prepare_delivery())
        self.upload.assert_not_called()
        self.assertEqual(self.saved(), ("failed", None))
        outbox = self.turn.call_args.args[2].edit_dir
        self.assertEqual((outbox / "held" / "draft.txt").read_text(), "作成中")

    def test_revoked_owner_cannot_start(self):
        config.ALLOWED_USER_IDS.clear()
        run = self.prepare()
        self.turn.assert_not_called()
        self.client.conversations_info.assert_not_called()
        self.assertFalse(self.store.current(run["run_id"]))
        self.assertIsNone(self.store.take_ready(self.due))

    def test_workspace_changed_after_preparation(self):
        ready = self.prepare_delivery()
        self.lookup.return_value = replace(self.profile, work_dir=self.root / "other")
        self.assert_delivery_blocked(ready)

    def test_internal_result_is_withheld_when_channel_becomes_shared(self):
        ready = self.prepare_delivery()
        self.info["is_ext_shared"] = True
        self.assert_delivery_blocked(ready)
        self.assertEqual(self.saved(), ("access_changed", None))

    def defer_delivery(self, at):
        with mock.patch.object(scheduler.time, "time", return_value=at), self.assertLogs(scheduler.log, "WARNING"):
            self.deliver(self.store.take_ready(at))

    def saved(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute("SELECT status, result FROM runs WHERE job_id=?", (self.job["id"],)).fetchone()

    def test_preflight_outage_retries_only_delivery_across_restart(self):
        run = self.prepare()
        self.client.conversations_info.side_effect = TimeoutError()
        self.defer_delivery(self.due)
        self.post.assert_not_called()
        self.store = controls.store()
        self.store.recover()
        self.client.conversations_info.side_effect = None
        self.deliver(self.store.take_ready(self.due + 30))
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:], ("C1", "100.1", "集計結果"))
        self.upload.assert_called_once()
        self.assertEqual(self.saved(), ("sent", None))
        self.assertFalse(self.store.current(run["run_id"]))

    def test_preparation_waits_for_slack_across_restart_and_rechecks_access(self):
        self.client.conversations_info.side_effect = TimeoutError()
        with self.assertLogs(scheduler.log, "WARNING"):
            run = self.prepare()
        self.turn.assert_not_called()
        self.assertEqual(self.saved()[0], "waiting")
        self.store = controls.store()
        self.store.recover()
        self.assertIsNone(self.store.claim(self.start + 34))
        self.client.conversations_info.side_effect = None
        retry = self.prepare(offset=35)
        self.assertEqual((retry["run_id"], retry["due_at"]), (run["run_id"], self.due))
        self.turn.assert_called_once()
        self.deliver(self.store.take_ready(self.due))
        self.post.assert_called_once()

        self.client.conversations_info.side_effect = TimeoutError()
        with self.assertLogs(scheduler.log, "WARNING"):
            self.prepare(offset=86400)
        self.client.conversations_info.side_effect = None
        self.info["is_member"] = False
        self.prepare(offset=86435)
        self.turn.assert_called_once()
        self.assertIsNone(self.store.take_ready(self.due + 86400))

    def interrupt_delivery(self, operation):
        ready = self.prepare_delivery()
        operation.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.deliver(ready)
        self.store.recover()
        operation.side_effect = None

    def test_crash_before_post_then_revocation(self):
        self.interrupt_delivery(self.client.conversations_info)
        self.info["is_member"] = False
        self.assert_delivery_blocked(self.store.take_ready(self.due))
        self.assertEqual(self.saved(), ("access_changed", None))

    def test_rate_limit_only_retries_the_missing_part(self):
        head = "a" * config.SLACK_CHUNK
        self.turn.return_value = (head + "続き", None, False)
        self.prepare()
        self.post.side_effect = ["200.1", SlackApiError("rate limit", {"error": "ratelimited"}), "200.2"]
        self.defer_delivery(self.due)
        self.assertEqual(json.loads(self.saved()[1])["text"], "続き")
        self.upload.assert_not_called()
        self.store.recover()
        self.deliver(self.store.take_ready(self.due + 30))
        self.assertEqual([c.args[3] for c in self.post.call_args_list], [head, "続き", "続き"])
        self.assertNotIn("footer", self.post.call_args_list[0].kwargs)
        self.assertEqual(self.post.call_args_list[1].kwargs["footer"], self.post.call_args_list[2].kwargs["footer"])
        self.client.conversations_replies.assert_not_called()
        self.upload.assert_called_once()
        self.turn.assert_called_once()

    def test_restart_after_post_only_confirms_own_receipt_then_uploads(self):
        self.interrupt_delivery(self.post)
        self.defer_delivery(self.due)
        message = {"metadata": self.post.call_args.kwargs["metadata"], "bot_id": "B1", "thread_ts": "100.1",
                   "ts": "201.1"}
        self.client.conversations_replies.return_value = {"messages": [message]}
        with mock.patch("src.reply_records.register") as register:
            self.deliver(self.store.take_ready(self.due + 30))
        register.assert_called_once_with("C1", "100.1", "201.1", self.post.call_args.kwargs["reply_id"])
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.upload.assert_called_once()
        self.assertEqual(self.saved(), ("sent", None))

    def test_interrupted_attachment_never_replays_text_or_file(self):
        self.interrupt_delivery(self.upload)
        self.assertIsNone(self.store.take_ready(self.due + 900))
        self.assertEqual(self.saved(), ("interrupted", None))

    def delivery_loop(self, at):
        # 実際の配信ループを最初の待機まで同期的に動かす。
        with mock.patch.object(scheduler.threading, "Thread") as workers, mock.patch.object(scheduler, "time") as clock:
            clock.time.return_value = at
            clock.monotonic.return_value = 100
            clock.sleep.side_effect = StopIteration
            retry = mock.Mock()
            scheduler.start(self.client, retry)
            worker = next(c.kwargs for c in workers.call_args_list if c.kwargs["name"] == "reply-retry")
            with self.assertRaises(StopIteration):
                worker["target"]()
            retry.assert_called_once_with(self.client)
            delivery = next(c.kwargs for c in workers.call_args_list if c.kwargs["name"] == "schedule-delivery")
            with self.assertLogs(scheduler.log, level="ERROR"), self.assertRaises(StopIteration):
                delivery["target"](*delivery["args"])

    def test_experiment_poll_failure_does_not_block_scheduled_delivery(self):
        self.prepare()
        with mock.patch.object(scheduler.experiments, "poll", side_effect=OSError()):
            self.delivery_loop(self.due)
        self.post.assert_called_once()
        self.assertEqual(self.saved(), ("sent", None))

    def test_unconfirmed_delivery_checks_history_without_reposting(self):
        # 参照した共有事項が有効なら、受領不明の本文を照合用に残す。
        target = self.params["scope"]
        refs = {"team": "T1", "shared": [["m1", 1]]}
        memories = scheduler.memory.Context("C1", "U1", target, shared=True, refs=refs)
        store = mock.Mock()
        store.visible.return_value = [], [{"id": "m1", "version": 1}]
        self.enterContext(mock.patch.object(scheduler.memory, "access", return_value=(store, "T1", target)))
        with mock.patch.object(scheduler.memory, "prepare", return_value=memories):
            run = self.prepare()
        self.post.side_effect = TimeoutError("投稿の成否が不明")
        for offset in (0, 30, 150):
            self.defer_delivery(self.due + offset)
        self.assertEqual(self.client.conversations_replies.call_count, 3)
        self.delivery_loop(self.due + 630)
        self.post.assert_called_once()
        self.upload.assert_not_called()
        self.assertEqual(self.client.conversations_replies.call_count, 4)
        status, retained = self.saved()
        self.assertEqual(status, "unconfirmed")
        self.assertEqual(json.loads(retained)["text"], "集計結果")
        self.assertEqual(json.loads(retained)["memory"], refs)
        self.assertFalse(self.store.current(run["run_id"]))
        restarted = controls.store()
        restarted.recover()
        self.assertIsNone(restarted.take_ready(self.due + 3600))
        self.assertIsNone(restarted.claim(self.due))


_READ = {"notion_schema", "search_notion", "read_notion", "read_research_guide", "read_paper_history"}


class ScheduledNotionTest(SchedulerCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(config, RUNTIME_DIR=self.root, ENV_FILE=self.root / ".env",
                                               NOTION_TOKENS={"U1": "fake"}))
        self.api = self.enterContext(mock.patch.object(notion, "Notion")).return_value
        self.api.create.return_value = {"created": True}
        self.api.search.return_value = {"items": []}
        self.papers = discover_notion(notion.account(), "論文")

    def schedule(self, permission, *, cancel_due_at=None):
        self.job = self.store.save(**self.params, notion=permission,
                                   job_id=self.job["id"], revision=self.job["revision"], cancel_due_at=cancel_due_at)

    def exercise(self, check):
        # テスト中の失敗が CLI の失敗として処理されないよう、実行が終わってから報告する。
        failures = []

        def run(*args):
            profile, env = args[2], args[4]
            try:
                directory = profile.request_dir
                self.assertIsNotNone(directory)
                context = json.loads((directory / "context.json").read_text())
                self.assertEqual(list(context["notion"]), [self.papers.key])
                self.assertNotIn("notion_search", context)
                self.assertNotIn("fake", repr(context) + repr(env))
                tools = {item["name"] for item in request_tools._tools(context)}
                if not (directory / "reader.sock").is_socket():
                    self.skipTest("ローカルソケットを作成できない環境")

                def call(name, **options):
                    if name in request_tools.NOTION_TOOLS:
                        options = {"database": self.papers.key, **options}
                    return request_tools._call(directory, context, name, options, env[request_tools.READER_KEY])

                check(tools, call)
            except Exception as exc:
                failures.append(exc)
            return self.turn.return_value

        self.turn.side_effect = run
        self.prepare()
        self.turn.assert_called_once()
        if failures:
            raise failures[0]
        self.assertFalse(self.turn.call_args.args[2].request_dir.exists())

    def test_read_only_schedule_cannot_write_even_with_writable_binding(self):
        notes = discover_notion(notion.account(), "議事録")
        self.schedule("read:" + self.papers.key)

        def check(tools, call):
            self.assertEqual(tools, _READ)
            self.assertFalse(call("search_notion", query="比較")["isError"])
            with self.assertRaises(ValueError):
                call("add_notion_page", properties={"題名": "例"})
            with self.assertRaises(ValueError):
                call("search_notion", database=notes.key, query="別の資料")

        self.exercise(check)
        self.assertNotIn("add_notion_page", self.turn.call_args.args[2].prompt)
        self.api.search.assert_called_once_with(self.papers.source_id, query="比較")
        self.api.create.assert_not_called()

    def test_add_schedule_cannot_update_and_loses_access_after_edit(self):
        self.schedule("add:" + self.papers.key)
        props = {"題名": "比較", "DOI": "10.0000/example"}

        def check(tools, call):
            self.assertEqual(tools, _READ | {"add_notion_page"})
            with self.assertRaises(ValueError):
                call("add_notion_page", properties=props, page=str(uuid4()))
            self.assertFalse(call("add_notion_page", properties=props, unique_by="DOI")["isError"])
            self.schedule("read:" + self.papers.key, cancel_due_at=self.due)
            denied = call("add_notion_page", properties=props)
            self.assertTrue(denied["isError"])
            self.assertIn("書き込んでいません", denied["content"][0]["text"])

        self.exercise(check)
        self.api.create.assert_called_once_with(self.papers.source_id, properties=props, unique_by="DOI")
        self.api.update.assert_not_called()
        self.assertIsNone(self.store.take_ready(self.due))

    def test_scheduled_research_uses_owners_skill_settings_without_granting_notion_access(self):
        self.schedule("add:" + self.papers.key)
        self.enterContext(mock.patch.object(scheduler.memory, "workspace_id", return_value="T1"))
        for owner, model in (("U1", "opus"), ("U2", "sonnet")):
            skill_settings.manage(owner, dict(action="set", skill="literature-review", model=model, effort="medium"),
                                  {"research": True})
        child_tools = set()

        def research(task, resume, model, profile, on_event, env):
            ctx = json.loads((profile.request_dir / "context.json").read_text())
            child_tools.update(t["name"] for t in request_tools._tools(ctx))
            return "論文は2本です。", None, False

        def check(tools, call):
            self.assertIn("add_notion_page", tools)
            reply = call("run_skill", skill="literature-review", task="今週の新着論文は？")
            self.assertEqual(reply["content"][0]["text"], "論文は2本です。")

        memories = scheduler.memory.Context("C1", "U1", self.params["scope"], style=["個人の返信設定"])
        with (mock.patch.object(scheduler.memory, "prepare", return_value=memories),
              mock.patch("src.claude.run_claude", side_effect=research) as child,
              mock.patch("src.codex.run_codex") as other):
            self.exercise(check)
        other.assert_not_called()
        child.assert_called_once()
        _, resume, model, worker, *_ = child.call_args.args
        self.assertEqual((resume, model, worker.effort), (None, "opus", "medium"))
        self.assertEqual(child_tools, {"read_research_guide", "read_paper_history"})
        parent = self.turn.call_args.args[2]
        self.assertIn("個人の返信設定", parent.turn_hint)
        self.assertNotIn("個人の返信設定", worker.turn_hint)
        self.assertEqual(worker.edit_dir, parent.edit_dir)
        self.assertIn(str(worker.edit_dir), worker.turn_hint)
        self.api.create.assert_not_called()

    def test_revocation_before_execution(self):
        self.schedule("read:" + self.papers.key)
        config.NOTION_TOKENS.clear()
        self.prepare()
        self.turn.assert_not_called()
        self.assertFalse(self.api.method_calls)

    def test_each_notion_operation_checks_slack_once_and_rechecks_before_writing(self):
        self.schedule("add:" + self.papers.key)
        run = self.store.claim(self.start)
        with (mock.patch.object(request_tools, "serve_reader") as serve,
              scheduler._scheduled_tools(self.client, self.store, run, self.profile, {})):
            call = serve.call_args.args[-1]
            call("search_notion", {"database": self.papers.key, "query": "比較"})
            self.client.conversations_info.assert_called_once_with(channel="C1")
            self.client.conversations_info.reset_mock()

            def revoke(*args, **kwargs):
                self.schedule("read:" + self.papers.key, cancel_due_at=self.due)
                self.api.before_write()

            self.api.create.side_effect = revoke
            with self.assertRaisesRegex(notion.NotionError, "書き込んでいません"):
                call("add_notion_page", {"database": self.papers.key, "properties": {"題名": "比較"}})
            self.assertEqual(self.client.conversations_info.call_count, 2)

    def test_delivery_rechecks_notion_without_repeating_the_task(self):
        self.schedule("read:" + self.papers.key)
        self.prepare()
        self.api.schema.side_effect = [notion.NotionTemporaryError("一時障害"), notion.NotionError("共有解除")]
        with mock.patch.object(scheduler.time, "time", return_value=self.due):
            self.deliver(self.store.take_ready(self.due))
        self.post.assert_not_called()
        self.assert_delivery_blocked(self.store.take_ready(self.due + 30))
        self.api.schema.assert_called_with(self.papers.source_id)
        self.turn.assert_called_once()

    def test_access_changed_during_notion_verification_blocks_delivery(self):
        self.schedule("read:" + self.papers.key)
        changes = {"Slack": lambda _: self.info.update(is_ext_shared=True),
                   "Notion": lambda _: config.NOTION_TOKENS.clear()}
        for day, (name, change) in enumerate(changes.items()):
            with self.subTest(revoked=name):
                self.info["is_ext_shared"] = False
                self.api.schema.reset_mock()
                self.api.schema.side_effect = change
                offset = day * 86400
                self.prepare(offset)
                self.assert_delivery_blocked(self.store.take_ready(self.due + offset))
                self.api.schema.assert_called_once_with(self.papers.source_id)

    def test_external_sharing_enabled_after_preparation_blocks_delivery(self):
        self.schedule("read:" + self.papers.key)
        ready = self.prepare_delivery()
        self.info["is_ext_shared"] = True
        self.assert_delivery_blocked(ready)
