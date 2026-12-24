"""実際の時間や Slack に依存せず、定期実行の競合・停止・移行と登録経路を確認する。"""

import json
import os
import shlex
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from support import AssistantTestCase

from research_agent.application.ports import ModelResult
from research_agent.application.schedule import Job, run_due
from research_agent.domain.schedule import Delivery, Schedule, review_id
from research_agent.infrastructure.cli import guard, health, runner
from research_agent.infrastructure.entrypoints import channel_jobs, nightly, schedule
from research_agent.infrastructure.settings.contracts import EXPERIMENT_WRAPPER
from research_agent.infrastructure.slack import channels, schedules
from research_agent.infrastructure.storage import approvals, experiments, memory, profiles, research, sessions, threadstate, traces
from research_agent.infrastructure.storage.jobs import Jobs


def immediate(action):
    action()


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "jobs.sqlite3"
        self.store = Jobs(self.path)
        self.store.initialize()

    def history(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT job_id, slot, status, error FROM job_runs ORDER BY rowid").fetchall()

    def test_daily_weekly_and_clock_changes(self):
        monday = datetime(2026, 12, 14, 8)
        self.assertEqual(Schedule("08:00").latest(monday), monday)
        self.assertEqual(Schedule("08:00", "月").latest(monday - timedelta(minutes=1)), monday - timedelta(days=7))
        self.assertEqual(Schedule("08:00", "月").latest(monday + timedelta(days=6)), monday)
        for at, weekday in [("24:00", None), ("08:60", None), ("08:00", "X")]:
            with self.assertRaises(ValueError):
                Schedule(at, weekday)
        seen = []
        jobs = [Job("daily", Schedule("08:00"), seen.append), Job("weekly", Schedule("08:00", "月"), seen.append)]
        for now in [monday, monday, monday - timedelta(days=1), monday + timedelta(days=3), monday + timedelta(days=15)]:
            run_due(jobs, now, self.store, immediate)
        self.assertEqual(seen, [monday, monday, monday + timedelta(days=3), monday + timedelta(days=15), monday + timedelta(days=14)])

    def test_concurrent_claims_and_uncertain_outcome_after_restart(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            claimed = list(pool.map(lambda _: self.store.claim("job", "2026-12-14T08:00"), range(12)))
        self.assertEqual(sum(claimed), 1)
        self.assertFalse(self.store.claim("job", "2026-12-15T08:00"))
        recovery = Jobs(self.path)
        recovery.initialize()
        self.assertFalse(recovery.claim("job", "2026-12-14T08:00"))
        self.assertEqual(self.history()[0][2], "unknown")
        self.assertTrue(recovery.claim("job", "2026-12-15T08:00"))

    def test_migrate_without_claiming_delivery_of_legacy_success(self):
        path = self.path.with_suffix(".legacy")
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE job_runs(job_id TEXT,slot TEXT,status TEXT,started REAL,finished REAL,error TEXT,PRIMARY KEY(job_id,slot))")
            db.execute("INSERT INTO job_runs VALUES('old','2026-12-14T08:00','success',0,0,NULL)")
        store = Jobs(path)
        store.initialize()
        store.initialize()
        self.assertEqual(store.last_result("old")[1], "success")
        for kind in Delivery:
            self.assertTrue(store.claim(kind, "2026-12-15T08:00"))
            store.finish(kind, "2026-12-15T08:00", None, kind)
            self.assertEqual(store.last_results()[kind][1], kind)
        self.assertEqual(store.unresolved(0), {"failed": 1, "unknown": 1})

    def test_failures_do_not_block_other_jobs_or_repeat(self):
        now = datetime(2026, 12, 14, 8)
        ok, failure = mock.Mock(return_value=None), mock.Mock(side_effect=TimeoutError("not for logs"))
        jobs = [Job("fail", Schedule("08:00"), failure), Job("ok", Schedule("08:00"), ok)]
        with self.assertLogs("research_agent.application.schedule", "WARNING") as logs:
            for _ in range(2):
                run_due(jobs, now, self.store, immediate)
        ok.assert_called_once_with(now)
        failure.assert_called_once_with(now)
        self.assertNotIn("not for logs", str(logs.output))
        self.assertEqual(self.history(), [("fail", "2026-12-14T08:00", "failed", "TimeoutError"), ("ok", "2026-12-14T08:00", "success", None)])

    def test_unreadable_database_is_never_replaced(self):
        path = self.store.path.with_name("damaged.sqlite3")
        original = b"unreadable" * 100
        path.write_bytes(original)
        with self.assertRaises(sqlite3.DatabaseError):
            Jobs(path).initialize()
        self.assertEqual(path.read_bytes(), original)

    @mock.patch.object(nightly, "targets", return_value={"nightly_review:test": None})
    def test_migration_keeps_previous_day_and_only_catches_up_latest(self, targets):
        now = datetime(2026, 12, 15, 12)
        with (mock.patch.object(schedule, "store", self.store), mock.patch.object(research, "last_night", return_value="2026-12-15"),
              mock.patch.object(nightly, "run_once", return_value=0) as review):
            jobs = schedule.initialize(None, now)
            schedule.tick(None, jobs, now, immediate)
            review.assert_not_called()
            later = now + timedelta(days=4)
            jobs = schedule.initialize(None, later)
            schedule.tick(None, jobs, later, immediate)
            schedule.tick(None, jobs, later, immediate)
            review.assert_called_once_with(None, "2026-12-19", "nightly_review:test")

    @mock.patch.object(nightly, "targets", return_value={"nightly_review:test": None})
    def test_builtin_can_be_moved_or_disabled(self, targets):
        config = self.path.with_suffix(".toml")
        config.write_text('[nightly_review]\nat="10:30"\nweekday="月"\n')
        now = datetime(2026, 12, 14, 10, 29)
        with (mock.patch.object(schedule, "store", self.store), mock.patch.object(schedule, "JOBS_FILE", config),
              mock.patch.object(research, "last_night", return_value=""), mock.patch.object(nightly, "run_once", return_value=0) as review):
            jobs = schedule.initialize(None, now)
            schedule.tick(None, jobs, now, immediate)
            review.assert_not_called()
            schedule.tick(None, jobs, now + timedelta(minutes=1), immediate)
            review.assert_called_once_with(None, "2026-12-14", "nightly_review:test")
            config.write_text("[nightly_review]\nenabled=false\n")
            self.assertEqual(schedule.initialize(None, now), [])

    def test_scoped_migration_preserves_override_and_never_replays_unknown_slot(self):
        now = datetime(2026, 12, 15, 3)
        ids = ("nightly_review:a", "nightly_review:b")
        config = self.path.with_suffix(".toml")
        config.write_text('[nightly_review]\nat="00:00"\n')
        self.enterContext(mock.patch.object(schedule, "JOBS_FILE", config))
        self.store.set_builtin("nightly_review", Schedule("02:00"), False, now - timedelta(days=1))
        self.store.claim("nightly_review", "2026-12-15T02:00")
        with (mock.patch.object(schedule, "store", self.store), mock.patch.object(nightly, "targets", return_value=dict.fromkeys(ids)),
              mock.patch.object(nightly, "run_once", return_value=Delivery.SILENT) as run):
            jobs = schedule.initialize(None, now)
            self.assertEqual(self.store.last_result("nightly_review")[1], "unknown")
            for k in ids:
                self.assertEqual(schedule.active[k], Schedule("02:00"))
                self.assertEqual(self.store.last_result(k), ("2026-12-15T02:00", "baseline"))
            schedule.tick(None, jobs, now, immediate)
            run.assert_not_called()
            self.store.set_builtin(ids[0], Schedule("05:00"), True, now)
            jobs = schedule.initialize(None, now)
            schedule.tick(None, jobs, now + timedelta(days=1), immediate)
            run.assert_called_once_with(None, "2026-12-16", ids[1])
            self.assertEqual(schedule.paused[ids[0]], Schedule("05:00"))
            self.assertEqual(self.store.outcomes(now.date(), (now + timedelta(days=2)).date()), {"unknown": 1, "silent": 1})

    def test_operations_distinguishes_migration_from_first_run(self):
        self.store.seed("nightly_review", datetime(2026, 12, 15))
        with mock.patch.object(research, "last_night", return_value="2026-12-15"), mock.patch.object(experiments, "load", return_value={}):
            self.assertIn("旧版での確認日 2026-12-15", channel_jobs.operations.summary(self.store))
            self.store.claim("nightly_review", "2026-12-16T00:00")
            self.store.finish("nightly_review", "2026-12-16T00:00", None)
            self.assertIn("2026-12-16T00:00 処理完了・配信未確認", channel_jobs.operations.summary(self.store))


class ChannelJobTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.store = Jobs(self.folder / "jobs.sqlite3")
        self.store.initialize()
        self.profile.work_dir.mkdir()
        profiles.CHANNELS_FILE.write_text(f'[lab]\nprofile="research"\nmodel="sol"\nwork_dir="{self.profile.work_dir}"\n')
        self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
        self.profile = profiles.load("research", dict(profiles.entries())["lab"])
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.org/thread"}
        for module, attr, value in ((schedule, "store", self.store), (research, "RUNTIME_DIR", self.folder),
                                    (channels, "ALLOWED_USER_IDS", {"U1", "U2"}), (self.assistant, "ALLOWED_USER_IDS", {"U1", "U2"}),
                                    (self.assistant, "seen_events", self.assistant.RecentEvents(ttl=86400))):
            patch = mock.patch.object(module, attr, value)
            patch.start()
            self.addCleanup(patch.stop)

    def mention(self, text, ts="900.1", user="U1", slack_channel="C1", *, answer=None, **action):
        response = ModelResult(answer or "[[job]]" + json.dumps(action, ensure_ascii=False))
        with mock.patch.object(runner, "run", return_value=response) as run:
            self.assistant.on_mention({"channel": slack_channel, "ts": ts, "user": user, "text": f"<@BOT> {text}"}, self.client)
            if run.called:
                profile = run.call_args.args[0].profile
                self.assertIn("agent-help jobs" if profile.is_research else "[[job]]", profile.prompt)
                self.assertEqual("[[job]]" in profile.prompt, not profile.is_research)

    def test_schedule_time_is_separate_even_when_an_action_fails(self):
        self.mention("毎朝", action="create", at="08:00", task="要約", weekday=None)
        self.mention("時刻変更", ts="901.1", action="update", at="80:00", id="bad")
        success, failure = self._read("traces.jsonl")
        for record in (success, failure):
            self.assertIn("schedule", record["stages_ms"])
            self.assertEqual(sum(record["stages_ms"].values()), record["duration_ms"])
        self.assertEqual(failure["failure_stage"], "schedule")

    def test_research_overview_is_scoped_and_shared_by_jobs(self):
        (self.profile.work_dir / "RESEARCH.md").write_text("## 今の問い\n室内実験\n## 未解決の課題\n測定精度")
        self.mention("研究の現在地は？", answer="[[tool]]overview")
        self.assertNotIn("室内実験", str((self.posts(), self.blocks)))
        actions, = [block["elements"] for block in self.blocks if block["type"] == "actions"]
        self.assertEqual([a["action_id"] for a in actions], ["research_latest", "research_details"])
        self.assertNotIn(str(self.profile.work_dir), str(actions))
        body = {"channel": {"id": "C1"}, "trigger_id": "t", "user": {"id": "U2"}, "actions": actions}
        self.client.views_open.return_value = {"view": {"id": "V1"}}

        def open_view():
            with mock.patch.object(runner, "run") as model:
                self.assistant.on_dashboard_button(mock.Mock(), body, self.client)
                model.assert_not_called()
            return str(self.client.views_update.call_args.kwargs["view"])

        self.assertIn("室内実験", open_view())
        (self.profile.work_dir / "RESEARCH.md").write_text("## 今の問い\n新しい問い\n## 次の判断\n測定精度")
        self.assertIn("新しい問い", open_view())
        self.assertIn("測定精度", open_view())
        body["actions"] = actions[1:]
        self.assertIn("実験の詳細", open_view())
        body["actions"] = [{**actions[0], "value": "old-workspace"}]
        self.assertIn("開けません", open_view())
        body["actions"] = actions
        self.client.files_upload_v2.assert_not_called()
        self.mention("毎週", "910.1", action="create", weekday="月", at="08:00", task="研究レポートを送る")
        job, = self.store.registered()
        with mock.patch.object(runner, "run_scheduled", return_value=ModelResult("[[tool]]overview")) as run:
            self.assertEqual(channel_jobs.execute(self.client, self.store, job, datetime.now()), Delivery.DELIVERED)
            self.assertIn("[[tool]]overview", run.call_args.args[2].prompt)
            self.assertNotIn("測定精度", self.posts()[-1])
            self.assertIn("research_latest", str(self.blocks))
            slot = datetime.now().isoformat(timespec="minutes")
            self.assertTrue(self.store.claim(job.id, slot))
            self.store.finish(job.id, slot, None, Delivery.DELIVERED)
            note = self.profile.work_dir / "RESEARCH.md"
            os.utime(note, (1, 1))
            before = self.posts()
            self.assertEqual(channel_jobs.execute(self.client, self.store, job, datetime.now()), Delivery.SILENT)
            self.assertEqual(self.posts(), before)
            note.touch()
            self.assertEqual(channel_jobs.execute(self.client, self.store, job, datetime.now()), Delivery.SILENT)
            note.write_text(note.read_text().replace("新しい問い", "絞り込んだ問い"))
            self.assertEqual(channel_jobs.execute(self.client, self.store, job, datetime.now()), Delivery.DELIVERED)
            self.assertIn("研究メモが更新されました", self.posts()[-1])
        profiles.CHANNELS_FILE.write_text(profiles.CHANNELS_FILE.read_text() + f'[second]\nwork_dir="{self.profile.work_dir}"\n')
        self.mention("研究レポート", "920.1", answer="[[tool]]overview")
        self.assertIn("開けません", open_view())
        self.assertNotIn("測定精度", open_view())
        self.client.files_upload_v2.assert_not_called()
        self.assertEqual(self._read("traces.jsonl")[-1]["failure_stage"], "tool")

    def test_only_the_owner_sees_pending_operations_and_their_previous_view(self):
        from research_agent.infrastructure.slack import overview

        note = self.profile.work_dir / "RESEARCH.md"
        note.write_text("## 今の問い\n測定方法")
        key = overview.scope("C1", self.profile.work_dir)
        actions = overview.buttons(key)[0]["elements"]
        self.client.views_open.return_value = {"view": {"id": "V1"}}
        item = approvals.request("C1:100.1", "private command", "上限変更")
        with mock.patch.dict(os.environ, AGENT_APPROVAL_DIR="/another"):
            approvals.request("C1:100.1", "hidden", "別の作業場")
        threadstate.update("C1:100.1", approval_messages=[{"ids": [item], "ts": ["201.1"], "full": True}])

        def open_view(user):
            body = {"channel": {"id": "C1"}, "trigger_id": "t", "user": {"id": user}, "actions": actions}
            channel_jobs.operations.open_dashboard(self.client, self.store, body)
            return str(self.client.views_update.call_args.kwargs["view"])

        first = open_view("U1")
        self.assertIn("上限変更", first)
        self.assertIn("承認依頼を開く", first)
        self.assertNotIn("private command", first)
        self.assertNotIn("別の作業場", first)
        note.write_text("## 今の問い\n対象群")
        other = open_view("U2")
        self.assertNotIn("前回開いて", other)
        self.assertNotIn("上限変更", other)
        approvals.withdraw("C1:100.1")
        with mock.patch.object(self.client, "views_update", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
            open_view("U1")
        updated = open_view("U1")
        self.assertIn("前回開いてからの変更", updated)
        self.assertIn("研究メモ", updated)
        self.assertNotIn("上限変更", updated)
        self.assertNotIn("前回開いて", open_view("U1"))
        for p in (self.folder / "overviews").iterdir():
            self.assertNotIn("対象群", p.read_text())

    def test_scheduled_overview_waits_for_delivery_and_uses_current_preferences(self):
        note = self.profile.work_dir / "RESEARCH.md"
        note.write_text("## 今の問い\n初期値")
        self.mention("毎週", "910.1", action="create", weekday="月", at="08:00", task="研究レポートを送る")
        job, = self.store.registered()
        path = memory.location(self.folder, "C1", self.profile.work_dir)
        memory.answer('agent-memory --remember "図には凡例を付ける"', path)
        with mock.patch.object(channel_jobs, "RUNTIME_DIR", self.folder), mock.patch.object(
                runner, "run_scheduled", return_value=ModelResult("[[tool]]overview")) as run:
            def deliver():
                return channel_jobs.execute(self.client, self.store, job, datetime.now())
            self.assertEqual(deliver(), Delivery.DELIVERED)
            self.assertIn("図には凡例を付ける", run.call_args.args[0])
            memory.answer('agent-memory --replace "図には凡例を付ける" "軸に単位を書く"', path)
            self.assertEqual(deliver(), Delivery.SILENT)
            self.assertIn("軸に単位を書く", run.call_args.args[0])
            self.assertNotIn("図には凡例を付ける", run.call_args.args[0])
            note.write_text("## 今の問い\n測定方法")
            with mock.patch.object(channel_jobs.replies, "reply", side_effect=TimeoutError()):
                self.assertEqual(deliver(), Delivery.UNKNOWN)
            self.assertEqual(deliver(), Delivery.DELIVERED)
            self.assertEqual(deliver(), Delivery.SILENT)

    def test_canvas_requires_explicit_channel_and_falls_back_without_scope(self):
        self.client.auth_test.return_value = mock.Mock(headers={"x-oauth-scopes": "files:read"})
        with mock.patch.object(channel_jobs.canvas, "DIRECTORY", self.folder / "canvases"):
            for setting in ("C2", "C1"):
                profile = profiles.load("research", {**dict(profiles.entries())["lab"], "research_canvas": setting})
                profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{profile.work_dir}"\nresearch_canvas="{setting}"\n')
                text, blocks = channel_jobs.read_tool(self.client, self.store, "C1", "U1", profile, {}, channel_jobs.OVERVIEW, "")
                self.assertEqual("canvases:write" in text, setting == "C1")
                self.assertIn("research_latest", str(blocks))
            self.client.canvases_create.assert_not_called()
            self.client.auth_test.assert_called_once()
            profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{profile.work_dir}"\n')
            with self.assertRaises(PermissionError):
                channel_jobs.read_tool(self.client, self.store, "C1", "U1", profile, {}, channel_jobs.OVERVIEW, "")

    def test_citations_open_only_the_matching_records_and_follow_corrections(self):
        work = self.profile.work_dir
        path = work / "EXPERIMENTS.md"
        header = '<!-- research-agent:C1:local:target -->'
        path.write_text(f"{header}\n## 比較A\n- 比較条件：基準と新手法\n- 結果：誤差が減った\n- 主な数値：MAE=4\n"
                        + "".join(f"<!-- research-agent:C1:local:t{i} -->\n## 別の実験\nMAE=100\n" for i in range(14)))
        self.mention("根拠は？", answer="改善しました。[比較A](EXPERIMENTS.md#C1:local:target)")
        action = self.blocks[-1]["elements"][0]
        self.assertEqual(action["text"]["text"], "根拠を見る")
        self.assertNotIn("target", str(action))
        self.client.views_open.return_value = {"view": {"id": "V1"}}

        def show():
            self.assistant.on_dashboard_button(mock.Mock(), {"channel": {"id": "C1"}, "trigger_id": "t",
                                               "user": {"id": "U1"}, "actions": [action]}, self.client)
            return str(self.client.views_update.call_args.kwargs["view"])

        page = show()
        for value in ("比較A", "基準と新手法", "誤差が減った", "MAE=4"):
            self.assertIn(value, page)
        self.assertNotIn("別の実験", page)
        path.write_text(path.read_text().replace("MAE=4", "MAE=4\n<!-- correction -->\n訂正版\nMAE=6"))
        page = show()
        self.assertIn("訂正あり", page)
        self.assertIn("MAE=6", page)
        self.assertNotIn("MAE=4", page)
        self.assertNotIn("誤差が減った", page)
        path.write_text("")
        self.assertIn("元の実験記録を確認できない", show())
        self.mention("他の例", "901.1", answer="例 `[比較A](EXPERIMENTS.md#C1:local:target)` [別](EXPERIMENTS.md#C2:local:other) [論文](https://example.org)")
        self.assertFalse(self.blocks)

    def test_overview_rechecks_membership_and_rejects_destination(self):
        self.mention("研究レポート", "920.1", answer="[[tool]]overview C2")
        self.client.files_upload_v2.assert_not_called()
        with mock.patch.object(channels, "current_entry", side_effect=[dict(profiles.entries())["lab"], None]), self.assertRaises(PermissionError):
            channel_jobs.read_tool(self.client, self.store, "C1", "U1", self.profile, {}, "[[tool]]overview", "")

    def test_scheduled_and_interactive_research_receive_the_same_compact_notes(self):
        (self.profile.work_dir / "RESEARCH.md").write_text("## 今の問い\n比較条件\n## 詳細\n" + "記録" * 3000)
        self.mention("毎日報告", action="create", weekday=None, at="08:00", task="比較を報告")
        job, = self.store.registered()
        notes = research.Notes(self.profile, "C1", "U1").conversation_context()
        with mock.patch.object(runner, "run_scheduled", return_value=ModelResult("%%NO_REPLY%%")) as run:
            self.assertEqual(channel_jobs.execute(self.client, self.store, job, datetime.now()), Delivery.SILENT)
        prompt, _, profile = run.call_args.args
        self.assertEqual(prompt, job.task + "\n\n" + research.prompt_context(notes))
        self.assertNotIn("agent-help jobs", profile.prompt)
        self.assertNotIn("[[tool]]request", profile.prompt)
        self.assertNotIn("[[tool]]history", profile.prompt)

    def test_personal_schedule_pauses_and_resumes_without_backfill(self):
        self.mention("登録", action="create", weekday="月", at="08:00", task="要約")
        job, = self.store.registered()
        self.mention(f"{job.id} 停止", "901.1", action="pause", id=job.id)
        self.mention("予定", "902.1", action="list")
        self.assertIn("停止中", self.posts()[-1])
        self.store.initialize()
        paused, = self.store.registered()
        self.assertTrue(paused.paused)
        with mock.patch.object(channel_jobs, "execute", return_value=Delivery.SILENT) as run:
            schedule.tick(self.client, [], datetime.now() + timedelta(days=10), immediate)
            run.assert_not_called()
            self.mention(f"{job.id} 変更", "903.1", action="update", id=job.id, at="09:00")
            self.assertTrue(self.store.registered()[0].paused)
            self.mention(f"{job.id} 再開", "904.1", user="U2", action="resume", id=job.id)
            self.assertTrue(self.store.registered()[0].paused)
            self.mention(f"{job.id} 再開", "905.1", action="resume", id=job.id)
            resumed, = self.store.registered()
            self.assertFalse(resumed.paused)
            self.assertEqual(resumed.schedule, Schedule("09:00", "月"))
            schedule.tick(self.client, [], resumed.created, immediate)
            run.assert_not_called()
            schedule.tick(self.client, [], resumed.schedule.next_after(resumed.created), immediate)
            run.assert_called_once()

    def test_new_settings_register_review_and_dashboard_without_resetting_running_jobs(self):
        now = datetime(2026, 12, 17, 10)
        self.enterContext(mock.patch.object(schedule, "defaults", {}))
        self.enterContext(mock.patch.object(schedule, "paused", {}))
        profiles.CHANNELS_FILE.write_text("")
        schedule.initialize(self.client, now)
        self.assertEqual(set(schedule.active), {"release_check"})
        self.store.claim("existing", "2026-12-17T09:00")
        profiles.CHANNELS_FILE.write_text(f'[lab]\nprofile="research"\nwork_dir="{self.profile.work_dir}"\noperations=true\n')
        jobs = schedule.configure(self.client, now)
        key = review_id(str(self.profile.work_dir.resolve()))
        self.assertEqual(set(schedule.active), {key, "usage_dashboard", "release_check"})
        schedule.tick(self.client, jobs, now, immediate)
        self.assertEqual(self.store.last_result("existing")[1], "running")
        self.assertEqual(self.store.last_result(key)[1], "baseline")
        profiles.CHANNELS_FILE.write_text("")
        self.assertEqual(nightly.run_once(self.client, "2026-12-18", key), Delivery.NO_TARGET)
        schedule.configure(self.client, now)
        self.assertEqual(set(schedule.active), {"release_check"})

    def test_research_schedule_is_bound_to_current_owner_and_workspace(self):
        self.enterContext(mock.patch.object(profiles, "ALLOWED_USER_IDS", {"U1", "U2"}))
        self.enterContext(mock.patch.object(schedule, "defaults", {}))
        self.enterContext(mock.patch.object(schedule, "paused", {}))
        self.enterContext(mock.patch.object(self.assistant.builtin_jobs, "ADMIN_IDS", set()))
        first = review_id(str(self.profile.work_dir.resolve()))
        other = review_id(str(self.folder / "elsewhere"))
        config = profiles.CHANNELS_FILE.read_text() + 'research_owner="U1"\n'
        config += f'[second]\nprofile="research"\nwork_dir="{self.folder}/elsewhere"\nresearch_owner="U2"\n'
        profiles.CHANNELS_FILE.write_text(config)
        schedule.configure(self.client, datetime.now())
        self.mention("2時に", action="update", id="nightly_review", at="02:00")
        key = self.blocks[0]["elements"][0]["value"]
        self.assertIn("この研究", self.posts()[-1])
        body = {"channel": {"id": "C1"}, "user": {"id": "U1"}, "message": {"ts": "300.1", "thread_ts": "900.1"},
                "actions": [{"action_id": "builtin_approve", "value": key}]}
        profiles.CHANNELS_FILE.write_text(config.replace('research_owner="U1"', 'research_owner="U2"'))
        self.assistant.on_builtin_button(mock.Mock(), body, self.client)
        self.assertFalse(self.store.overrides())
        profiles.CHANNELS_FILE.write_text(config)
        self.assistant.on_builtin_button(mock.Mock(), body, self.client)
        self.assertEqual(schedule.active[first], Schedule("02:00"))
        self.assertEqual(schedule.active[other], Schedule("00:00"))
        self.mention("一覧", "901.1", action="list")
        self.assertEqual(self.posts()[-1].count("研究メモの棚卸し"), 1)
        self.assertIn("02:00", self.posts()[-1])
        self.mention("棚卸しを止めて", "902.1", user="U2", action="pause", id="nightly_review")
        self.assertFalse(self.blocks)
        self.assertIn(first, schedule.active)
        self.mention("他の研究を止めて", "903.1", action="pause", id=other)
        self.assertFalse(self.blocks)
        self.assertIn(other, schedule.active)

    def test_feedback_is_available_outside_operations(self):
        self.mention("要望を出したい", answer='[[tool]]feedback {"kind":"feature","title":"表示","body":"見やすくしたい"}')
        self.client.chat_postEphemeral.assert_called_once()
        self.assertIn("まだ公開されていません", self.posts()[-1])

    def test_explanation_with_literal_markers_is_not_an_action(self):
        text = "例は `[[job]]` と `[[tool]]gpu` です。"
        self.mention("使い方は？", answer=text)
        self.assertEqual(self.posts(), [text])
        self.assertFalse(self.store.registered())

    def test_issue_status_and_watch_from_research_thread(self):
        with (mock.patch.object(schedule, "active", {"release_check": Schedule("09:00")}),
              mock.patch.object(self.assistant.feedback, "_get", side_effect=[{"number": 12, "state": "open"}, []])):
            self.mention("#12 の導入通知を希望", answer="[[tool]]issue watch 12")
        self.assertEqual(self.store.watches(), [(12, "C1", "900.1", "U1")])
        self.assertIn("このスレッド", self.posts()[-1])

    def test_ask_for_time_and_ignore_examples(self):
        self.mention("毎朝まとめて", answer="毎朝、何時にまとめますか？")
        self.mention("定期登録 毎日 08:00 は書き方の例です", "901.1", answer="分かりました。")
        self.assertEqual(self.posts(), ["毎朝、何時にまとめますか？", "分かりました。"])
        self.assertFalse(self.store.registered())

    def test_dashboard_now_in_thread_without_personal_jobs_or_schedule_changes(self):
        profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{self.profile.work_dir}"\noperations=true\n')
        self.profile = profiles.load("research", {"work_dir": str(self.profile.work_dir), "operations": True})
        self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
        self.store.seed("usage_dashboard", datetime(2026, 12, 14, 8))
        before = self.store.latest()
        event = {"channel": "C1", "ts": "901.1", "thread_ts": "900.1", "user": "U1",
                 "text": "<@BOT> いつもの毎週月曜に定期実行するダッシュボードを今お願いします"}
        directive = '[[tool]]usage_dashboard'
        with mock.patch.object(schedule, "active", {"usage_dashboard": Schedule("08:00", "月")}), \
                mock.patch.object(runner, "run", return_value=ModelResult(directive)) as run:
            self.assistant.on_mention(event, self.client)
            instructions = run.call_args.args[0].profile.prompt
            self.assertNotIn("毎週月曜 08:00", instructions)
            self.assertIn(directive, instructions)
            self.client.files_upload_v2.assert_not_called()
            self.assertIn("途中集計", self.posts()[-1])
            self.assertEqual(self.blocks[-1]["elements"][0]["action_id"], "usage_latest")
            self.mention("予定一覧", "902.1", action="list")
            self.assertIn("利用ダッシュボード　毎週月曜 08:00", self.posts()[-1])
        self.assertEqual(self.store.latest(), before)
        self.assertFalse(self.store.registered())

    def test_dashboard_now_rejects_wrong_scope_or_extra_parameters(self):
        with mock.patch.object(schedule, "active", {"usage_dashboard": Schedule("08:00", "月")}):
            self.mention("今すぐ", answer="[[tool]]usage_dashboard")
            self.profile.operations = True
            self.mention("取り消し済み", "901.1", answer="[[tool]]usage_dashboard")
            self.mention("送信先指定不可", "902.1", answer="[[tool]]usage_dashboard C2")
            self.mention("棚卸し不可", "903.1", action="run", id="nightly_review")
        self.client.files_upload_v2.assert_not_called()
        self.assertFalse(self.store.registered())

    def test_operations_reads_counts_only_when_requested(self):
        now = time.time()
        experiments.STATE_FILE.write_text(json.dumps({
            "C9:1:1": {"status": "running", "name": "private-data"},
            f"C9:2:{now}": {"status": "failed", "exit_code": None, "notified": True},
            f"C9:3:{now}": {"status": "failed", "exit_code": 1},
            "C9:4:1": {"status": "failed", "exit_code": None},
        }))
        self.store.claim("nightly_review", "2026-12-14T00:00")
        self.store.finish("nightly_review", "2026-12-14T00:00", "private-data")
        profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{self.profile.work_dir}"\noperations=true\n')
        self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
        standard = self.profile
        for i, flag in enumerate((False, "true", True)):
            self.profile = profiles.load("research", {"work_dir": str(self.profile.work_dir), "operations": flag})
            self.assertEqual(self.profile.settings, standard.settings)
            with mock.patch.object(runner, "run", return_value=ModelResult("回答")) as run:
                self.assistant.on_mention({"channel": "C1", "ts": f"90{i}.1", "user": "U1", "text": "<@BOT> 運用状況は？"}, self.client)
                prompt = run.call_args.args[0].profile.prompt
                self.assertNotIn("private-data", prompt)
                self.assertNotIn("実行中 1 件", prompt)
                self.assertNotIn("[[tool]]status", prompt)
                self.assertEqual("agent-help operations" in prompt, flag is True)
        with mock.patch.object(runner, "read_only", return_value="1件が実行中です。") as interpret:
            self.mention("運用状況は？", "904.1", answer="[[tool]]status")
            data = json.loads(interpret.call_args.args[0])
            self.assertEqual(data["question"], "運用状況は？")
            for text in ("実行中 1 件", "中断 1 件", "失敗 1 件", "2026-12-14T00:00 失敗"):
                self.assertIn(text, data["data"]["summary"])
            self.assertNotIn("private-data", str(data))
            self.assertEqual(self.posts()[-1], "1件が実行中です。")

    def test_normal_turn_does_not_read_jobs_or_operations(self):
        self.profile.operations = True
        with (mock.patch.object(traces, "records") as records, mock.patch.object(self.store, "registered") as jobs,
              mock.patch.object(channel_jobs.operations, "summary") as summary,
              mock.patch.object(channel_jobs.schedules, "builtins") as builtins,
              mock.patch.object(runner, "read_only") as interpret):
            self.mention("こんにちは", answer="こんにちは。")
            self.mention("毎朝まとめて", "901.1", answer="毎朝、何時にまとめますか？")
            self.mention("毎朝8時にお願い", "902.1", action="create", weekday=None, at="08:00", task="要約")
            for call in (records, jobs, summary, builtins, interpret):
                call.assert_not_called()

    def test_listing_reads_latest_results_once_including_builtins(self):
        for index in range(3):
            self.mention("予約", ts=f"80{index}.1", action="create", at=f"07:3{index}", weekday=None, task="要約")
        job = self.store.registered()[0]
        self.store.seed(job.id, datetime(2026, 12, 13, 8))
        self.assertTrue(self.store.claim(job.id, "2026-12-14T08:00"))
        self.store.finish(job.id, "2026-12-14T08:00", "error")
        with mock.patch.object(self.store, "_db", wraps=self.store._db) as db:
            text = schedules.listing(self.client, self.store, {"usage_dashboard": Schedule("08:00", "月")}, channel="C1", owner="U1")
            self.assertEqual(db.call_count, 2)
        self.assertIn("前回 2026-12-14 08:00 失敗", text)
        self.assertEqual(text.count("まだ実行していません"), 3)

    def test_explicit_job_id_skips_selection_without_trusting_inferred_ids(self):
        self.mention("登録", action="create", weekday=None, at="08:00", task="要約")
        job, = self.store.registered()
        with mock.patch.object(runner, "interpret") as select:
            for i, question in enumerate(("解除", f"{job.id}a を解除", f"{job.id} と 0123456789ab を解除")):
                self.mention(question, f"91{i}.1", action="cancel", id=job.id)
                self.assertTrue(self.store.current(job))
            self.mention(f"予定 {job.id} を月曜9時に", "920.1", action="update", id=job.id, at="09:00", weekday="月")
            self.assertEqual(self.store.registered()[0].schedule, Schedule("09:00", "月"))
            self.mention(f"{job.id}を解除", "921.1", action="cancel", id=job.id)
            self.assertFalse(self.store.registered())
            select.assert_not_called()

    def test_on_demand_job_selection_is_scoped_and_rechecks_the_snapshot(self):
        self.mention("登録", action="create", weekday=None, at="08:00", task="対象")
        job, = self.store.registered()
        self.mention("他の人", "901.1", "U2", action="create", weekday=None, at="11:00", task="非公開")
        change = '[[job]]' + json.dumps({"action": "update", "id": job.id, "at": "09:00"})
        answers = [change, "どの予定を変更しますか？", '[[job]]' + json.dumps({"action": "cancel", "id": job.id}),
                   "[[tool]]gpu", change]
        candidates = []

        def execute(prompt, resume, model, profile, on_event, env):
            event = {"tool_name": "Bash", "tool_input": {"command": "agent-help jobs update"}}
            with mock.patch.dict(os.environ, env):
                reply = guard.pre_tool_use(event, profile.guard_file, env["AGENT_THREAD"], work=profile.work_dir)
                cmd = reply["hookSpecificOutput"]["updatedInput"]["command"]
                candidates.append(json.loads(shlex.split(cmd)[-1]))
            if len(answers) == 1:
                self.store.change(self.store.registered("C1", "U1")[0], None)
            return ModelResult(answers.pop(0), "session")

        def ask(i):
            self.assistant.on_mention({"channel": "C1", "ts": f"90{i}.1", "thread_ts": "900.1",
                                       "user": "U1", "text": "<@BOT> 朝の予定を9時に"}, self.client)

        (self.folder / "state").mkdir(exist_ok=True)
        (self.folder / "state/jobs.sqlite3").symlink_to(self.store.path)
        with (mock.patch.object(guard.approvals, "RUNTIME_DIR", self.folder),
              mock.patch.object(runner, "run_codex", side_effect=execute),
              mock.patch.object(runner, "run_claude", side_effect=execute),
              mock.patch.object(runner, "interpret") as select):
            ask(2)
            self.assertEqual(candidates, [[{"id": job.id, "at": "08:00", "weekday": None, "paused": False, "task": "対象"}]])
            updated, = self.store.registered("C1", "U1")
            self.assertEqual(updated.schedule.at, "09:00")
            ask(3)
            self.assertEqual(self.posts()[-1], "どの予定を変更しますか？")
            for i in (4, 5):
                ask(i)
                self.assertEqual(self._read("traces.jsonl")[-1]["outcome"], "failed")
                self.assertTrue(self.store.current(updated))
            ask(6)
            self.assertIn("すでに変更", self.posts()[-1])
            select.assert_not_called()

    def enable_operations(self):
        profiles.CHANNELS_FILE.write_text(profiles.CHANNELS_FILE.read_text() + "operations=true\n")
        self.profile.operations = True

    def test_environment_uses_effective_permissions_and_existing_checks(self):
        self.enable_operations()
        with (mock.patch.object(health, "gpu", return_value="測定対象外") as gpu,
              mock.patch.object(health, "logins", return_value={"Codex": "未導入"}),
              mock.patch.object(runner, "interpret", return_value="確認しました。") as interpret):
            self.mention("ここで実験できる？", answer="[[tool]]environment")
            data = interpret.call_args.args[2]
            self.assertTrue(data["研究用"])
            self.assertTrue(data["ホストで直接実行"])
            self.assertEqual(data["Codex"], "未導入")
            self.assertNotIn(str(self.folder), str(data))
            gpu.assert_called_once_with()
            self.profile = profiles.load("custom", {"work_dir": str(self.profile.work_dir), "operations": True})
            self.mention("ここでは？", "901.1", answer="[[tool]]environment")
            self.assertFalse(interpret.call_args.args[2]["ホストで直接実行"])

    def test_activity_is_scoped_and_excludes_the_question_itself(self):
        self.enable_operations()
        turns = {"1": {"user": "U1", "prompt": "private"}, "2": {"user": "U2"}}
        threadstate.update("C1:1", turns=turns)
        threadstate.update("C11:1", turns=turns)
        experiments.STATE_FILE.write_text(json.dumps({
            "C1:1:1": {"user": "U1", "status": "running", "name": "private"},
            "C1:1:2": {"user": "U2", "status": "running"},
            "C1:1:4": {"user": "U1", "status": "pending"},
            "C11:1:3": {"user": "U1", "status": "pending"},
        }))
        with mock.patch.object(runner, "interpret", return_value="1件です。") as interpret:
            self.mention("進行中は？", answer="[[tool]]activity")
            data = interpret.call_args.args[2]
            self.assertEqual(list(data.values()), [1, 0, 1, 1])
            self.assertEqual(data["本人の実験（起動未確認）"], 1)
            self.assertNotIn("private", str(data))

    def test_diagnosis_shares_only_scoped_measurements(self):
        self.enable_operations()
        with mock.patch.object(runner, "run", return_value=ModelResult("private", failed=True, failure_kind="auth")):
            self.assistant.on_mention({"channel": "C1", "ts": "800.1", "user": "U1", "text": "<@BOT> private"}, self.client)
        record, = self._read("traces.jsonl")
        self.assertNotIn("U1", str(record))
        run = {**record["runs"][0], "tools": {"Read": 2, "private": 3}, "tokens": {"input": 1, "output": 2, "cache": 3, "private": 99}}
        traces.append({**record, "runs": [run], "pending_approvals": 42, "private": "private"})
        for extra in ({"channel_owner": "other"}, {"thread": "other"}, {"approval": "approved"}, {"background": True},
                      {"channel_owner": None}, {"runs": [None]}):
            traces.append({**record, **extra})
        with (mock.patch.object(runner, "run", return_value=ModelResult("[[tool]]request")),
              mock.patch.object(runner, "interpret", return_value="認証を確認してください。") as interpret):
            self.assistant.on_mention({"channel": "C1", "thread_ts": "800.1", "ts": "801.1",
                                       "user": "U1", "text": "<@BOT> さっきの失敗は？"}, self.client)
            data = interpret.call_args.args[2]
            latest, previous = data["本人の直近の依頼（新しい順）"]
            self.assertEqual(previous["失敗箇所"], "model")
            self.assertEqual(latest["モデル実行"][0]["分類"], "auth")
            self.assertEqual(latest["モデル実行"][0]["トークン"], {"input": 1, "output": 2, "cache": 3})
            self.assertEqual(latest["モデル実行"][0]["ツール回数"], {"Read": 2})
            for secret in ("private", "pending_approvals", record["channel_owner"], record["thread"]):
                self.assertNotIn(secret, str(data))
            self.mention("直近は？", "802.1", user="U2", answer="[[tool]]request")
            self.assertEqual(interpret.call_args.args[2]["本人の直近の依頼（新しい順）"], [])
            self.mention("直近は？", "803.1", slack_channel="C2", answer="[[tool]]request")
            self.assertEqual(interpret.call_args.args[2]["本人の直近の依頼（新しい順）"], [])
            self.mention("直近は？", "804.1", answer="[[tool]]request")
            self.assertEqual(len(interpret.call_args.args[2]["本人の直近の依頼（新しい順）"]), 3)

    def test_history_excludes_unrelated_jobs_baselines_and_error_text(self):
        self.enable_operations()
        for i, (user, channel) in enumerate((("U1", "C1"), ("U2", "C1"), ("U1", "C2"))):
            self.mention("予約", f"80{i}.1", user, channel, action="create", at="09:00", weekday=None, task="private-task")
        mine, = self.store.registered("C1", "U1")
        now = datetime.now()
        self.store.seed("usage_dashboard", now - timedelta(days=10))
        slot = (now - timedelta(days=7)).isoformat(timespec="minutes")
        for key in ("nightly_review", "usage_dashboard", *(job.id for job in self.store.registered())):
            self.store.claim(key, (now - timedelta(days=14)).isoformat(timespec="minutes"))
            self.store.finish(key, (now - timedelta(days=14)).isoformat(timespec="minutes"), None)
            self.store.claim(key, slot)
            self.store.finish(key, slot, "private-error" if key == mine.id else None)
        with (mock.patch.object(schedule, "active", {"usage_dashboard": Schedule("08:00", "月")}),
              mock.patch.object(runner, "interpret", return_value="確認しました。") as interpret):
            self.mention("先週のダッシュボードは？", answer="[[tool]]job_history")
            rows, = interpret.call_args.args[2].values()
            self.assertCountEqual(rows, [("利用ダッシュボード", slot, "処理完了・配信未確認"), (mine.id, slot, "失敗")])

    def test_personal_tools_cannot_be_scheduled_or_delivered_after_revocation(self):
        self.enable_operations()
        self.mention("予約", action="create", at="08:00", weekday=None, task="状況")
        job, = self.store.registered()
        with (mock.patch.object(runner, "run_scheduled", return_value=ModelResult("[[tool]]request")) as run,
              mock.patch.object(traces, "records") as records):
            with self.assertRaises(PermissionError):
                channel_jobs.execute(self.client, self.store, job, datetime.now())
            self.assertNotIn("[[tool]]request", run.call_args.args[2].prompt)
            records.assert_not_called()

        def revoke(*args, **kwargs):
            profiles.CHANNELS_FILE.write_text("")
            return "private"

        with mock.patch.object(runner, "interpret", side_effect=revoke):
            self.mention("直近は？", "901.1", answer="[[tool]]request")
        self.assertNotIn("private", self.posts()[-1])
        self.assertEqual(self._read("traces.jsonl")[-1]["failure_stage"], "tool")

    def test_personal_job_does_not_publish_review_materials(self):
        self.mention("毎朝まとめる", action="create", at="08:00", weekday=None, task="振り返り")
        job, = self.store.registered()
        with (mock.patch.object(runner, "run_scheduled", return_value=ModelResult("[[review]] private")),
              mock.patch.object(channel_jobs.replies, "reply") as reply, self.assertRaises(ValueError)):
            channel_jobs.execute(self.client, self.store, job, datetime.now())
        reply.assert_not_called()

    def test_scheduled_status_is_read_on_demand_and_charged_once(self):
        profiles.CHANNELS_FILE.write_text(profiles.CHANNELS_FILE.read_text() + "operations=true\n")
        self.profile.operations = True
        self.mention("毎朝サーバーを確認", action="create", at="08:00", weekday=None, task="サーバーの状態は？")
        job, = self.store.registered()
        with (mock.patch.object(runner, "run_scheduled", return_value=ModelResult("[[tool]]status")),
              mock.patch.object(runner, "read_only", return_value="現在の状況です。") as interpret):
            channel_jobs.execute(self.client, self.store, job, datetime.now())
        interpret.assert_called_once()
        self.assertEqual(self.posts()[-1], "現在の状況です。")
        self.assertTrue(self._read("traces.jsonl")[-1]["background"])

    def test_status_cannot_trigger_changes_or_run_outside_operations(self):
        with mock.patch.object(runner, "read_only", return_value='[[job]]{"action":"list"}') as interpret:
            self.mention("運用", answer="[[tool]]status")
            interpret.assert_not_called()
            self.profile.operations = True
            profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{self.profile.work_dir}"\noperations=true\n')
            self.mention("運用", "901.1", answer="[[tool]]status")
            interpret.assert_called_once()
            self.assertNotIn("[[job]]", self.posts()[-1])
            self.assertEqual(self._read("traces.jsonl")[-1]["failure_stage"], "tool")

    def test_gpu_status_includes_owners_in_operations_channel(self):
        with mock.patch.object(health, "gpu", return_value="example GPU") as gpu:
            self.mention("誰が使用中？", ts="801.1", answer="[[tool]]gpu")
            gpu.assert_not_called()
            self.profile.operations = True
            profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{self.profile.work_dir}"\noperations=true\n')
            self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
            self.mention("GPUの稼働状況", ts="802.1", answer="[[tool]]gpu")
            gpu.assert_called_once_with(owners=True)
            self.assertIn("example GPU", self.posts()[-1])
            self.mention("GPU", ts="804.1", answer="[[tool]]gpu 1")
            self.assertEqual(gpu.call_count, 1)

    def test_inventory_uses_slack_channel_links_and_hides_other_channels_tasks(self):
        self.mention("予約", ts="800.1", action="create", at="07:30", weekday=None, task="secret-task")
        self.mention("全体", ts="801.1", answer="[[tool]]inventory")
        self.assertNotIn("07:30", self.posts()[-1])
        profiles.CHANNELS_FILE.write_text('[ops]\nprofile="research"\noperations=true\n[lab]\nprofile="research"\nnightly_review=false\n')
        self.profile.operations = True
        self.client.conversations_info.return_value = {"channel": {"name": "ops", "is_member": True}}
        self.client.users_conversations.return_value = {"channels": [
            {"id": "C1", "name": "lab", "is_private": True}, {"id": "C2", "name": "ops", "is_private": False}]}
        self.mention("全体", ts="802.1", slack_channel="C2", user="U2", answer="[[tool]]inventory")
        text = self.posts()[-1]
        for value in ("07:30", "次回", "棚卸し 無効", "<#C2>", "<#C1>"):
            self.assertIn(value, text)
        for value in ("secret-task", "U1", "lab", str(self.folder)):
            self.assertNotIn(value, text)
        self.assertEqual(self.store.count_registered(), 1)

    def test_tools_cannot_write_jobs_or_override_destination(self):
        profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{self.profile.work_dir}"\noperations=true\n')
        self.profile.operations = True
        with mock.patch.object(health, "gpu") as gpu:
            self.mention("不正な形式", "770.1", action="gpu")
            self.mention("確認", "771.1", answer='[[tool]]gpu\n[[job]]{"action":"create","at":"07:30","weekday":null,"task":"test"}')
            self.mention("確認", "772.1", answer="[[tool]]inventory C2")
            self.mention("確認", "773.1", answer="[[tool]]usage_dashboard")
            gpu.assert_not_called()
        self.client.users_conversations.assert_not_called()
        self.client.files_upload_v2.assert_not_called()
        self.assertEqual(self.store.count_registered(), 0)

    def test_scheduled_cli_uses_same_read_tool_without_account_names(self):
        profiles.CHANNELS_FILE.write_text(profiles.CHANNELS_FILE.read_text() + "operations=true\n")
        self.profile.operations = True
        self.mention("毎朝GPUを確認", action="create", at="08:00", weekday=None, task="GPUの負荷は？")
        job, = self.store.registered()
        with (mock.patch.object(runner, "run_scheduled", return_value=ModelResult("[[tool]]gpu")) as run,
              mock.patch.object(health, "gpu", return_value="GPU 0 85%") as gpu):
            channel_jobs.execute(self.client, self.store, job, datetime.now())
            self.assertIn("[[tool]]gpu", run.call_args.args[2].prompt)
            self.assertIn("GPU 0 85%", self.posts()[-1])
            gpu.assert_called_once_with(owners=False)
            run.return_value = ModelResult('[[job]]{"action":"list"}')
            with self.assertRaises(ValueError):
                channel_jobs.execute(self.client, self.store, job, datetime.now())

    def test_both_cli_use_the_same_tool_and_permission_check(self):
        profiles.CHANNELS_FILE.write_text(profiles.CHANNELS_FILE.read_text() + "operations=true\n")
        self.profile.operations = True
        with (mock.patch.object(runner, "run_codex", return_value=ModelResult("[[tool]]gpu")) as codex,
              mock.patch.object(runner, "run_claude", return_value=ModelResult("[[tool]]gpu")) as claude,
              mock.patch.object(health, "gpu", return_value="GPU 0 85%") as gpu):
            for ts, model in (("701.1", "sol"), ("702.1", "opus")):
                self.assistant.on_mention({"channel": "C1", "ts": ts, "user": "U1", "text": f"<@BOT> {model} GPUは？"}, self.client)
                self.assertIn("GPU 0 85%", self.posts()[-1])
            for invocation in (claude, codex):
                profile = invocation.call_args.args[3]
                self.assertIn("agent-help operations", profile.prompt)
                self.assertNotIn("[[tool]]gpu", profile.prompt)
                event = {"tool_name": "Bash", "tool_input": {"command": "agent-help operations"}}
                reply = guard.pre_tool_use(event, profile.guard_file, "C1:701.1")
                self.assertIn("[[tool]]gpu", reply["hookSpecificOutput"]["updatedInput"]["command"])
            self.assertEqual(gpu.call_count, 2)
            self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": False}}
            self.mention("GPUは？", "703.1", answer="[[tool]]gpu")
            self.assertEqual(gpu.call_count, 2)

    def test_scheduled_operations_rechecks_flag_before_delivery(self):
        settings = profiles.CHANNELS_FILE.read_text()
        profiles.CHANNELS_FILE.write_text(settings + "operations=true\n")
        self.mention("毎朝8時に運用状況を教えて", action="create", weekday=None, at="08:00", task="運用状況")
        job, = self.store.registered()

        def disable(prompt, model, profile):
            self.assertNotIn("利用者が登録した定期実行は 1 件", profile.prompt)
            self.assertIn("[[tool]]status", profile.prompt)
            profiles.CHANNELS_FILE.write_text(settings)
            return ModelResult("運用状況")

        with mock.patch.object(runner, "run_scheduled", side_effect=disable), mock.patch.object(channel_jobs.replies, "reply") as reply:
            with self.assertRaises(PermissionError):
                channel_jobs.execute(self.client, self.store, job, datetime.now())
            reply.assert_not_called()

    def test_update_scoped_to_owner_and_reject_stale_writes(self):
        self.mention("毎朝8時にまとめて", action="create", weekday=None, at="08:00", task="要約")
        job, = self.store.registered()
        self.mention(f"{job.id} を毎日9時に変更して", "901.1", "U2", action="update", id=job.id, at="09:00", weekday=None)
        self.assertTrue(self.store.current(job))
        self.mention(f"{job.id} を毎日9時に変更して", "902.1", action="update", id=job.id, at="09:00", weekday=None)
        new, = self.store.registered()
        self.assertEqual((new.schedule.at, new.task, new.id), ("09:00", "要約", job.id))
        self.assertFalse(self.store.change(job, None))
        with mock.patch.object(runner, "run_scheduled") as execute:
            channel_jobs.execute(self.client,self.store,job,datetime.now())
            execute.assert_not_called()

    def test_rejected_changes_do_not_get_success_reactions(self):
        self.mention("登録", action="create", weekday=None, at="08:00", task="要約")
        job, = self.store.registered()
        self.client.reactions_add.reset_mock()
        self.mention("不完全", "901.1", action="create", task="要約")
        self.mention(f"{job.id} を解除", "902.1", "U2", action="cancel", id=job.id)
        with mock.patch.object(self.store, "change", return_value=False):
            self.mention(f"{job.id} を解除", "903.1", action="cancel", id=job.id)
        with mock.patch.object(self.store, "register", return_value=False):
            self.mention("登録", "904.1", action="create", weekday=None, at="08:00", task="要約")
        self.assertTrue(self.store.current(job))
        records = self._read("traces.jsonl")
        self.assertEqual(records[0]["outcome"], "success")
        self.assertEqual([(r["outcome"], r["failure_stage"]) for r in records[1:]], [("failed", "schedule")] * 4)
        self.assertNotIn("white_check_mark", [c.kwargs["name"] for c in self.client.reactions_add.call_args_list])

    def test_invalid_metadata_and_incomplete_time_do_not_register(self):
        for i, extra in enumerate(({}, {"at":"11:00", "owner":"U2"}, {"at":"08:30", "channel":"C2"}, {"at":"8:10"}, {"at":None})):
            self.mention("設定して", f"{800+i}.1", action="create", weekday=None, task="概要", **extra)
        self.assertFalse(self.store.registered())

    def test_registration_scopes_cancel_and_prevents_replayed_events(self):
        self.mention("毎週月曜の朝8時に進捗を教えて", action="create", weekday="月", at="08:00", task="進捗を教えて")
        job, = self.store.registered()
        self.assertEqual(job.schedule, Schedule("08:00", "月"))
        self.assertIsNone(job.model)
        self.assertIsNone(job.effort)
        self.assertIn("次回", self.posts()[0])
        self.mention("予定を見せて", "901.1", action="list")
        self.assertIn("進捗を教えて", self.posts()[-1])
        self.assertTrue(self.store.claim(job.id, "2026-12-14T08:00"))
        self.store.finish(job.id, "2026-12-14T08:00", "TimeoutError")
        self.mention("予定は？", "901.2", action="list")
        self.assertIn("前回 2026-12-14 08:00 失敗", self.posts()[-1])
        self.mention("予定は？", "902.1", "U2", action="list")
        self.assertNotIn("進捗", self.posts()[-1])
        for i, (user, channel) in enumerate([("U2", "C1"), ("U1", "C2"), ("U9", "C1")]):
            self.mention(f"{job.id} を止めて", f"91{i}.1", user, channel, action="cancel", id=job.id)
            self.assertTrue(self.store.current(job))
        self.mention(f"{job.id} を止めて", "920.1", action="cancel", id=job.id)
        self.assertFalse(self.store.register(job))
        self.assertEqual(self.store.registered(), [])
        self.assertFalse(self.runs())

    def test_new_context_on_both_providers_no_backfill_and_no_reply(self):
        self.mention("毎朝8時に進捗をまとめて", action="create", weekday=None, at="08:00", task="進捗をまとめて")
        self.mention("opus 毎朝8時に新着があれば教えて", "901.1", action="create", weekday=None, at="08:00", task="新着があれば教えて")
        now = datetime.now()
        tomorrow = (now + timedelta(days=1)).replace(hour=8, minute=0)
        with (mock.patch.object(runner, "run_codex", return_value=ModelResult("進捗です")) as sol,
              mock.patch.object(runner, "run_claude", return_value=ModelResult("%%NO_REPLY%%")) as opus,
              mock.patch.object(channel_jobs.replies, "reply") as reply):
            schedule.tick(self.client, [], now, immediate)
            sol.assert_not_called()
            opus.assert_not_called()
            for _ in range(2):
                schedule.tick(self.client, [], tomorrow, immediate)
            for cli in (sol, opus):
                cli.assert_called_once()
                _, session, _, profile, _, env = cli.call_args.args
                self.assertIsNone(session)
                self.assertEqual(env, {"AGENT_THREAD": ""})
                self.assertEqual(profile.role, "scheduled")
                self.assertEqual(profile.guard_file, profiles.ACCESS_DIR / "research.guard.toml")
                self.assertIn("%%NO_REPLY%%", profile.prompt)
                self.assertIn("U1", profile.prompt)
            reply.assert_called_once_with(self.client, "C1", None, "進捗です", blocks=())
        self.assertIsNotNone(sessions.registered_backend("C1:900.1"))

    def test_check_identity_workspace_and_cancellation_before_delivery(self):
        self.mention("毎日8時に概要をまとめて", action="create", weekday=None, at="08:00", task="概要")
        job, = self.store.registered()
        now = datetime.now()
        with mock.patch.object(runner, "run_scheduled") as execute:
            with mock.patch.object(channels, "ALLOWED_USER_IDS", set()), self.assertRaises(PermissionError):
                channel_jobs.execute(self.client, self.store, job, now)
            self.client.conversations_info.return_value = {"channel": {"name": "other", "is_member": True}}
            with self.assertRaises(PermissionError):
                channel_jobs.execute(self.client, self.store, job, now)
            self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
            original = profiles.CHANNELS_FILE.read_text()
            profiles.CHANNELS_FILE.write_text(original.replace(str(self.profile.work_dir), str(self.folder / "other")))
            with self.assertRaises(PermissionError):
                channel_jobs.execute(self.client, self.store, job, now)
            profiles.CHANNELS_FILE.write_text(original)
            execute.assert_not_called()

            def cancel(*args):
                self.store.change(job, None)
                return ModelResult("解除後には投稿しない")

            execute.side_effect = cancel
            channel_jobs.execute(self.client, self.store, job, now)
            self.assertEqual(len(self.posts()), 1)

    def test_invalid_time_is_rejected_and_no_approval_is_borrowed(self):
        self.mention("毎日25時30分にテスト", action="create", at="25:30", weekday=None, task="テスト")
        self.assertFalse(self.store.registered())
        self.assertFalse(self.runs())
        rules = guard.load_rules(profiles.ACCESS_DIR / "research.guard.toml")
        self.assertEqual(guard.decide("cat runtime/state/jobs.sqlite3", rules, "C1:100.1")[0], "deny")
        for command in ("git push", f"nohup setsid -f /bin/sh {EXPERIMENT_WRAPPER} /tmp/result.json -- python train.py"):
            self.assertEqual(guard.decide(command, rules, "")[0], "deny")


class BuiltinTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.store = schedule.store
        self.profile.operations = True
        self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
        profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{self.profile.work_dir}"\noperations=true\n')
        self.enterContext(mock.patch.object(channels, "ALLOWED_USER_IDS", {"U1", "U2"}))
        self.enterContext(mock.patch.object(self.assistant.builtin_jobs, "ADMIN_IDS", {"U1", "U2"}))
        self.enterContext(mock.patch.object(self.assistant.builtin_jobs, "_pending", {}))
        self.enterContext(mock.patch.object(schedule, "defaults", {"usage_dashboard": Schedule("08:00", "月")}))
        self.enterContext(mock.patch.object(schedule, "paused", {}))
        schedule.refresh()

    def ask(self, ts):
        event = {"channel": "C1", "ts": ts, "thread_ts": "100.1", "user": "U1", "user_message": True}
        self.dispatch.run_turn(self.client, event, "週報の予定", "opus")

    def propose(self, action, ts="200.1", **fields):
        text = "[[job]]" + json.dumps({"id": "usage_dashboard", "action": action, **fields})
        with mock.patch.object(runner, "run", return_value=ModelResult(text)):
            self.ask(ts)
        if self.blocks:
            return self.blocks[0]["elements"][0]["value"]

    def decide(self, key, user="U1", channel="C1", thread="100.1", action="builtin_approve"):
        body = {"channel": {"id": channel}, "user": {"id": user}, "message": {"ts": "300.1", "thread_ts": thread},
                "actions": [{"action_id": action, "value": key}]}
        self.assistant.on_builtin_button(mock.Mock(), body, self.client)

    def test_only_operations_admin_can_request_changes(self):
        self.profile.operations = False
        self.assertIsNone(self.propose("pause"))
        self.profile.operations = True
        with mock.patch.object(self.assistant.builtin_jobs, "ADMIN_IDS", set()):
            self.assertIsNone(self.propose("pause", "201.1"))
        self.assertIsNone(self.propose("update", "202.1", at="25:00"))
        self.assertIsNone(self.propose("pause", "203.1", channel="C2"))
        self.assertFalse(self.store.overrides())

    def test_authorization_expiry_rejection_and_consumption(self):
        first = self.propose("pause")
        self.assertIsNotNone(first)
        self.decide(first, user="U2")
        self.decide(first, thread="199.1")
        self.decide(first, channel="C2")
        profiles.CHANNELS_FILE.write_text("")
        self.decide(first)
        profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{self.profile.work_dir}"\noperations=true\n')
        self.decide(first, action="builtin_reject")
        self.decide(first)
        expired = self.propose("pause", "201.1")
        with mock.patch.object(time, "monotonic", return_value=time.monotonic() + 605):
            self.decide(expired)
        self.assertFalse(self.store.overrides())

    def test_approval_preserves_weekday_and_supersedes_other_buttons(self):
        old = self.propose("pause")
        key = self.propose("update", "201.1", at="12:30")
        self.assertIn("毎週月曜 12:30", self.posts()[-1])
        with mock.patch.object(self.store, "set_builtin", wraps=self.store.set_builtin) as write:
            self.decide(key)
            self.decide(key)
            self.decide(old)
            write.assert_called_once()
        self.assertEqual(schedule.active["usage_dashboard"], Schedule("12:30", "月"))
        self.decide(self.propose("pause", "202.1"))
        self.assertFalse(schedule.active)
        self.store.initialize()
        schedule.refresh()
        self.assertIn("usage_dashboard", schedule.paused)
        self.decide(self.propose("resume", "203.1"))
        self.assertEqual(schedule.active["usage_dashboard"], Schedule("12:30", "月"))
        self.decide(self.propose("reset", "204.1"))
        self.assertEqual(schedule.active, schedule.defaults)

    def test_paused_or_moved_slots_cannot_run_from_queue(self):
        now = datetime(2026, 12, 14, 8)
        run = mock.Mock(return_value=Delivery.SILENT)
        job = Job("usage_dashboard", Schedule("08:00", "月"), run)
        queue = []
        schedule.tick(None, [job], now, queue.append)
        self.store.set_builtin(job.id, None, True, now)
        schedule.refresh()
        queue.pop()()
        run.assert_not_called()
        self.store.set_builtin(job.id, Schedule("07:00", "月"), False, now)
        schedule.refresh()
        schedule.tick(None, [job], now, immediate)
        run.assert_not_called()
        later = now + timedelta(days=7)
        for _ in range(2):
            schedule.tick(None, [job], later, immediate)
        run.assert_called_once_with(later.replace(hour=7))

    def test_research_listing_excludes_operational_outcomes(self):
        self.profile.operations = False
        self.store.claim("usage_dashboard", "2026-12-14T08:00")
        self.store.finish("usage_dashboard", "2026-12-14T08:00", "failed")
        with mock.patch.object(runner, "run", return_value=ModelResult('[[job]]{"action":"list"}')):
            self.ask("200.1")
        self.assertIn("利用ダッシュボード", self.posts()[-1])
        self.assertNotIn("失敗", self.posts()[-1])
