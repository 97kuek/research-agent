"""実際の予定と利用量の記録を一時フォルダに置き、CLI と Slack だけを差し替える。"""

import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest import mock
from uuid import uuid4

from slack_sdk.errors import SlackApiError

from bot_case import config, discover_notion, require_local_socket
from src import controls, notion, profiles, prompts, request_tools, scheduler, sessions
from src import threadstate, weekly_report, workspace
from src.turn import serve_tools
from src.prompts import render
from src.isolated import run_once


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
    def test_fixed_model_runs_and_is_logged_with_the_selected_version_after_an_alias_update(self):
        fixed = "gpt-6.2-sol"
        self.store.save(**{**self.params, "model": fixed}, job_id=self.job["id"], revision=1)
        self.turn.side_effect = run_once
        with (mock.patch.dict(config.MODELS["sol"], id="gpt-6.3-sol"),
              mock.patch("src.isolated.codex.run_codex", return_value=("集計結果", None, False)) as cli):
            self.prepare()
        self.assertEqual(cli.call_args.args[2], fixed)
        self.assertEqual(json.loads((self.root / "usage.jsonl").read_text())["model"], fixed)

    def weekly_channels(self, *channels):
        self.store.change(self.job["id"], 1, "U1", "C1", "100.1", "delete", self.start)
        self.enterContext(mock.patch.multiple(config, ADMIN_CHANNEL_ID="C9", ADMIN_USER_IDS={"U1"}))
        self.lookup.side_effect = lambda info: profiles.load("default") if info["id"] == "C9" else self.profile
        for channel in channels:
            self.store.remember_inviter(channel, "U1", self.params["scope"])

    def test_weekly_totals_go_only_to_admin_and_details_stay_in_the_original_research(self):
        require_local_socket(self.root)
        self.weekly_channels("C1", "C3")
        scope = self.params["scope"]
        # C2 は旧版の研究で、招待者の情報が棚卸しにだけ残っている。
        threadstate.update("_research_review:C2", owner="U1", scope=scope)
        self.client.conversations_info.side_effect = lambda channel: {
            "channel": dict(self.info, id=channel, is_ext_shared=channel == "C3" or self.info["is_ext_shared"])}
        with mock.patch.object(weekly_report.time, "time", return_value=self.start):
            weekly_report.sync(self.client, self.store, refresh=True)
            self.assertEqual(self.store.weekly_owner("C2", scope), "U1")
            with (mock.patch.object(threadstate, "review_targets") as targets,
                  mock.patch.object(self.store, "weekly_sources", wraps=self.store.weekly_sources) as sources):
                weekly_report.sync(self.client, self.store)
                sources.assert_called_once_with("C9")
                targets.assert_not_called()
            self.client.conversations_info.assert_called_once_with(channel="C9")
        job, = self.store.list("U1", "C9")
        due = job["next_at"]
        self.assertEqual(job["cron"], "0 19 * * 5")
        path = self.root / "usage.jsonl"
        self.assertFalse(path.exists())
        scheduler.execute(self.client, self.store, self.store.claim(due))
        self.assertIsNone(self.store.take_ready(due))
        job, = self.store.list("U1", "C9")
        self.assertEqual((job["last_status"], job["next_at"]), ("skipped", due + 7 * 86400))
        due = job["next_at"]
        # 最後の発言者が退室しても、招待者の有効な研究は集計する。
        threadstate.update("_research_review:C1", owner="U2", scope=scope)
        for i, (channel, when, scope_id, code) in enumerate([
            ("C1", due - 7 * 86400, scope, 0), ("C1", due - 5, scope, 1),
            ("C2", due - 10, scope, 0), ("C1", due - 30, "other", 0), ("C1", due, scope, 0),
            ("C3", due - 5, scope, 0),
        ]):
            threadstate.update(f"{channel}:1.{i}", experiment=dict(channel=channel, id=str(i), title=f"確認{i}",
                               owner="U1", scope=scope_id, ended=when, code=code, permalink=f"https://test/{i}"))
        with controls.improvements()._db(write=True) as db:
            for i, (state, source) in enumerate([("all", "C2"), ("source", "C1"), ("source", "C2"),
                                                 ("undo", "C1"), ("code", "C1"), ("source", "C3")]):
                db.execute("""INSERT INTO improvements (id,admin,source,reason,instruction,reviewed,state)
                              VALUES (?,'C9',?,'確認',?,?,?)""", (str(i), source, f"変更{i}", due - 10, state))
        stamp = datetime.fromtimestamp(due - 10).astimezone().isoformat()
        events = [dict(reply_id=str(i), channel=channel, model=model, success=True, timestamp=stamp)
                  for i, (channel, model) in enumerate([("C1", "gpt-6.2-sol"), ("C2", "gpt-6.2-sol"),
                                                       ("C2", "study-name"), ("C3", "claude-opus-5-5")])]
        path.write_text("".join(json.dumps(event) + "\n" for event in events + events))
        with mock.patch.object(weekly_report.time, "time", return_value=due):
            for channel, target in [("C1", scope), ("C9", job["scope"])]:
                folder = self.root / channel
                folder.mkdir()
                context, _ = controls.prepare(folder, "U1", channel, "100.3", target, research=channel == "C1")
                env = {}
                with prompts.track(), serve_tools(self.client, channel, "U1", {"U1"}, target, folder, context, env):
                    def read():
                        return request_tools._call(folder, context, "read_usage_report", {}, env[request_tools.READER_KEY])
                    manual = read()
                    self.assertFalse(manual["isError"])
                    self.assertTrue(context["weekly_read"])
                    self.assertEqual("turns.toml#weekly_format" in prompts.versions(), channel == "C1")
                    self.info["is_ext_shared"] = True
                    self.assertTrue(read()["isError"])
                    self.info["is_ext_shared"] = False
                reply = manual["content"][0]["text"]
                if channel == "C1":
                    self.assertIn(render("weekly_format").strip(), reply)
                    data = json.loads(reply.splitlines()[-1])
                    self.assertEqual(data["終了した実験"], {"合計": 2, "成功": 1, "失敗": 1})
                    self.assertEqual({r["リンク"] for r in data["実験"]}, {"https://test/0", "https://test/1"})
                    self.assertEqual(data["今週反映した改善"], ["変更0", "変更1"])
                    self.assertEqual(data["使用したモデル"], [{"モデル": "Sol 6.2", "回数": 1}])
            self.assertFalse(self.store.list("U1", "C1"))
            self.assertNotIn("weekly_report", controls.prepare(self.root, "U2", "C1", "100.3", scope, research=True)[0])
            scheduler.execute(self.client, self.store, self.store.claim(due))
        self.turn.assert_not_called()
        self.assertIsNone(self.store.claim(due))
        with mock.patch.object(sessions, "register", wraps=sessions.register,
                               side_effect=[sqlite3.OperationalError("busy"), mock.DEFAULT]):
            self.deliver(self.store.take_ready(due))
        self.post.assert_called_once()
        _, channel, thread, text = self.post.call_args.args
        self.assertEqual((channel, thread, text), ("C9", None, reply))
        self.assertTrue(sessions.is_registered("C9:200.1"))
        self.upload.assert_not_called()
        self.assertIn("3件（成功 2件、失敗 1件）", text)
        self.assertIn("反映した改善　3件", text)
        self.assertIn("Sol 6.2　2回", text)
        for hidden in ("C1", "C2", "確認", "変更", "https", "study-name", "Opus", "U1"):
            self.assertNotIn(hidden, text)
        self.assertEqual(self.store.list("U1", "C9")[0]["last_status"], "sent")

    def test_weekly_rechecks_admin_and_retries_only_transient_source_errors(self):
        self.weekly_channels("C1", "C2")
        problem = TimeoutError()

        def info(channel):
            if channel == "C2":
                raise problem
            return {"channel": dict(self.info, id=channel)}

        self.client.conversations_info.side_effect = info
        with mock.patch.object(weekly_report.time, "time", return_value=self.start):
            weekly_report.sync(self.client, self.store)
        old, = self.store.list("U1", "C9")
        config.ALLOWED_USER_IDS = {"U1", "U2"}
        config.ADMIN_USER_IDS = {"U2"}
        weekly_report.sync(self.client, self.store)
        self.assertFalse(self.store.list("U1", "C9"))
        job, = self.store.list("U2", "C9")
        self.assertEqual((job["next_at"], job["revision"]), (old["next_at"], old["revision"] + 1))
        due = job["next_at"]
        stamp = datetime.fromtimestamp(due - 1).astimezone().isoformat()
        items = [dict(channel="C1", model=model, timestamp=stamp, reply_id=str(i), success=True)
                 for i, model in enumerate(("gpt-6.2-sol", None))]
        (self.root / "usage.jsonl").write_text("".join(json.dumps(item) + "\n" for item in items))

        with mock.patch.object(scheduler.time, "time", return_value=due), self.assertLogs(scheduler.log):
            scheduler.execute(self.client, self.store, self.store.claim(due))
        self.assertIsNone(self.store.claim(due + 29))
        self.assertIsNone(self.store.take_ready(due))
        problem = SlackApiError("旧研究", {"error": "channel_not_found"})
        scheduler.execute(self.client, self.store, self.store.claim(due + 30))
        self.deliver(self.store.take_ready(due + 30))
        self.post.assert_called_once()
        text = self.post.call_args.args[-1]
        for part in ("参照できた研究", "集計できた分", "Sol 6.2　1回"):
            self.assertIn(part, text)
        self.assertNotIn("旧研究", text)
        self.turn.assert_not_called()
        with (mock.patch.object(self.store, "weekly_sources", side_effect=sqlite3.OperationalError("internal")),
              self.assertLogs(scheduler.log) as logs):
            scheduler._check(weekly_report.sync, self.client, self.store)
        self.assertIn("weekly_report.sync failed (OperationalError)", logs.output[0])
        self.assertNotIn("internal", logs.output[0])

    def test_fresh_sessions_and_outboxes_never_follow_a_workspace_change(self):
        key = sessions.thread_key("C1", "100.1")
        sessions.save(key, "manual-session", "codex")
        threadstate.update(key, model="astra", effort="medium", brief="対話の内容")
        run = self.prepare()
        prompt, profile, _, _ = self.turn.call_args.args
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
        self.assertNotEqual(self.turn.call_args.args[1].edit_dir, outbox)
        self.lookup.return_value = replace(self.profile, work_dir=self.root / "other")
        self.deliver(self.store.take_ready(self.due + 86400))
        self.post.assert_called_once()
        self.upload.assert_called_once()

    def test_scheduled_paper_history_defaults_to_delivery_thread_and_rechecks_channel_access(self):
        run = self.store.claim(self.start)
        self.client.conversations_replies.return_value = {"messages": [
            dict(ts="101.1", thread_ts="100.1", text="前回 <https://arxiv.org/abs/2401.12345>", bot_id="B1")
        ]}
        env = {}
        reads = []
        with scheduler._scheduled_tools(self.client, self.store, run, self.profile, env, guide_reads=reads) as profile:
            root = profile.request_dir
            context = json.loads((root / "context.json").read_text())
            self.assertEqual({t["name"] for t in request_tools._tools(context)},
                             {"read_research_guide", "read_paper_history"})
            self.assertIn("literature-review", profile.prompt)
            self.assertNotIn("research-evaluation", profile.prompt)
            if not (root / "reader.sock").is_socket():
                self.skipTest("ローカルソケットを作成できない環境")

            for topic in ("literature-review", "research-evaluation"):
                request_tools._call(root, context, "read_research_guide", {"topic": topic}, env[request_tools.READER_KEY])
            self.assertEqual([(item["skill"], item["success"]) for item in reads], [("literature-review", True), (None, False)])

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
        def fail(prompt, profile, usage, env):
            outbox = profile.edit_dir
            outbox.mkdir(parents=True)
            (outbox / "draft.txt").write_text("作成中")
            return "処理に失敗しました。", None, True

        self.turn.side_effect = fail
        self.deliver(self.prepare_delivery())
        self.upload.assert_not_called()
        self.assertEqual(self.saved(), ("failed", None))
        outbox = self.turn.call_args.args[1].edit_dir
        self.assertEqual((outbox / "held" / "draft.txt").read_text(), "作成中")

    def test_revoked_owner_cannot_start(self):
        config.ALLOWED_USER_IDS.clear()
        run = self.prepare()
        self.turn.assert_not_called()
        self.client.conversations_info.assert_not_called()
        self.assertFalse(self.store.current(run["run_id"]))
        self.assertIsNone(self.store.take_ready(self.due))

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
        self.assertEqual(self.store.list("U1", "C1")[0]["last_status"], "sending")
        with self.assertRaises(scheduler.jobs.PendingDelivery):
            self.store.change(self.job["id"], 1, "U1", "C1", "100.1", "delete", self.due, cancel_due_at=self.due)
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
            stop = threading.Event()
            self.enterContext(mock.patch.object(stop, "wait", side_effect=StopIteration))
            retry = mock.Mock()
            scheduler.start(self.client, retry, stop=stop)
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

    def test_release_finishes_claimed_work_and_leaves_the_result_for_the_next_worker(self):
        stop = threading.Event()

        def finish(*args):
            stop.set()
            return "引き継ぐ結果", None, False

        self.turn.side_effect = finish
        with (mock.patch.object(scheduler, "time") as clock,
              mock.patch.object(scheduler.experiments, "poll"),
              mock.patch.object(config, "ADMIN_CHANNEL_ID", "")):
            clock.time.return_value = self.start
            clock.monotonic.return_value = 100
            drain = scheduler.start(self.client, mock.Mock(), stop=stop)
            started = stop.wait(5)
            stop.set()
            drain()
        self.assertTrue(started)
        self.store.recover()
        self.deliver(self.store.take_ready(self.due))
        self.assertEqual(self.post.call_args.args[3], "引き継ぐ結果")
        self.turn.assert_called_once()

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


_READ = {"find_notion_targets", "search_notion", "read_notion", "read_research_guide", "read_paper_history"}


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

        def run(prompt, profile, usage, env):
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
        self.assertFalse(self.turn.call_args.args[1].request_dir.exists())

    def test_read_only_schedule_cannot_write_even_with_writable_binding(self):
        notes = discover_notion(notion.account(), "議事録")
        self.api.schema.return_value = {"properties": {"論文名": "title"}}
        self.schedule("read:" + self.papers.key)

        def check(tools, call):
            self.assertEqual(tools, _READ)
            self.assertFalse(call("find_notion_targets")["isError"])
            with self.assertRaises(ValueError):
                call("find_notion_targets", kind="database")
            with self.assertRaises(ValueError):
                call("find_notion_targets", database=notes.key)
            self.assertFalse(call("search_notion", query="比較")["isError"])
            with self.assertRaises(ValueError):
                call("add_notion_page", properties={"題名": "例"})
            with self.assertRaises(ValueError):
                call("search_notion", database=notes.key, query="別の資料")

        self.exercise(check)
        self.assertNotIn("add_notion_page", self.turn.call_args.args[1].prompt)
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

    def test_access_changed_before_or_during_notion_verification_blocks_delivery(self):
        self.schedule("read:" + self.papers.key)
        ready = self.prepare_delivery()
        self.info["is_ext_shared"] = True
        self.assert_delivery_blocked(ready)
        self.api.schema.assert_not_called()
        changes = {"Slack": lambda _: self.info.update(is_ext_shared=True),
                   "Notion": lambda _: config.NOTION_TOKENS.clear()}
        for day, (name, change) in enumerate(changes.items(), 1):
            with self.subTest(revoked=name):
                self.info["is_ext_shared"] = False
                self.api.schema.reset_mock()
                self.api.schema.side_effect = change
                offset = day * 86400
                self.prepare(offset)
                self.assert_delivery_blocked(self.store.take_ready(self.due + offset))
                self.api.schema.assert_called_once_with(self.papers.source_id)
