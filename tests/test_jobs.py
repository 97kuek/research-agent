"""定期処理の登録・実行・配信を、固定時刻と一時 DB で確かめる。"""

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path

from src.jobs import REVIEW_JOB, Store, describe, next_time


def at(iso):
    return datetime.fromisoformat(iso).timestamp()


class ScheduleTest(unittest.TestCase):
    def test_describe(self):
        for cron, text in [
            ("0 8 * * *", "毎日 8:00"), ("0 8 * * 1-5", "月〜金曜 8:00"),
            ("0 9 * * 1", "毎週月曜 9:00"), ("5 13 1 * *", "毎月1日 13:05"),
            ("*/15 * * * *", "15分ごと"), ("* * * * *", "毎分"),
            ("0 */2 * * *", "0:00から2時間ごと"), ("15 */6 * * *", "0:15から6時間ごと"),
            ("0 8,18 * * 1-5", "月〜金曜 8:00・18:00"),
            ("15 */5 * * *", "15 */5 * * *"), ("0 18 1 * 1", "0 18 1 * 1"),
        ]:
            with self.subTest(cron=cron):
                self.assertEqual(describe(cron), text)

    def test_zone_and_weekend(self):
        friday = at("2026-03-06T08:00:00-05:00")
        monday = at("2026-03-09T08:00:00-04:00")
        self.assertEqual(next_time("0 8 * * 1-5", "America/New_York", 10, friday), monday)

    def test_reject_invalid_cron_timezone_and_lead(self):
        for cron in ("", "@daily", "0 8 * * mon", "* * * * * *", "*/0 * * * *", "*,3 * * * *",
                     "0 8,42 * * 3", "0 8 * * 8", "0 8 31 2 *", "0 8 * * 1;echo"):
            with self.subTest(cron=cron), self.assertRaises(ValueError):
                next_time(cron, "UTC", 0, 0)
        for tz, lead in [("Unknown/City", 0), ("UTC", -1), ("UTC", 0.5), ("UTC", True)]:
            with self.subTest(tz=tz, lead=lead), self.assertRaises(ValueError):
                next_time("0 8 * * *", tz, lead, 0)

    def test_old_schedule_table_migrates_with_no_notion_access(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "older.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE jobs(
                id TEXT PRIMARY KEY, revision INTEGER, active INTEGER, owner TEXT, channel TEXT, thread TEXT,
                task TEXT, cron TEXT, timezone TEXT, lead_minutes INTEGER, model TEXT, effort TEXT, scope TEXT,
                next_at REAL)""")
            db.execute("""INSERT INTO jobs VALUES('old',1,1,'U1','C1','100.1','集計','0 8 * * *','UTC',
                                                   0,'opus','high','study',123)""")
        for _ in range(2):
            row, = Store(path).list("U1", "C1", "100.1")
            self.assertEqual((row["task"], row["next_at"], row["notion"]), ("集計", 123, ""))


class RatingReviewTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.db"
        self.store = Store(self.path)
        self.midnight = at("2026-01-10T00:00:00+09:00")
        self.settings = dict(owner="U1", channel="C1", timezone="Asia/Tokyo")
        self.store.sync_rating_review(**self.settings, now=self.midnight - 60)

    def test_restart_preserves_missed_midnight_and_next_run(self):
        self.assertIsNone(self.store.claim(self.midnight - 1))
        store = Store(self.path)
        store.recover()
        store.sync_rating_review(**self.settings, now=self.midnight + 30)
        run = store.claim(self.midnight + 30)
        self.assertEqual((run["id"], run["revision"], run["due_at"]), (REVIEW_JOB, 1, self.midnight))
        self.assertEqual((run["model"], run["effort"], run["lead_minutes"]), (None, None, 0))
        self.assertEqual(store.list("U1", "C1", "100.1"), [])
        with self.assertRaises(ValueError):
            store.change(REVIEW_JOB, 1, "U1", "C1", run["thread"], "delete", self.midnight)
        store.finish(run["run_id"], "sent")
        self.assertIsNone(store.claim(self.midnight + 60))
        self.assertEqual(store.claim(self.midnight + 86400)["revision"], 1)

    def test_changed_settings_invalidate_old_run_without_losing_history(self):
        run = self.store.claim(self.midnight)
        for field, value in (("channel", "C2"), ("owner", "U2"), ("timezone", "UTC")):
            self.settings[field] = value
            self.store.sync_rating_review(**self.settings, now=self.midnight + 1)
            self.assertFalse(self.store.current(run["run_id"]))
        self.store.finish(run["run_id"], "access_changed")
        due = at("2026-01-10T00:00:00Z")
        self.assertIsNone(self.store.claim(due - 1))
        new = self.store.claim(due)
        self.assertEqual((new["channel"], new["owner"], new["revision"]), ("C2", "U2", 4))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT status FROM runs ORDER BY revision").fetchall(),
                             [("access_changed",), ("running",)])

    def test_missing_admin_disables_review_until_reconfigured(self):
        due = self.midnight
        for field in ("owner", "channel"):
            with self.subTest(field=field):
                self.store.sync_rating_review(**{**self.settings, field: ""}, now=due - 30)
                self.assertIsNone(self.store.claim(due))
                self.store.sync_rating_review(**self.settings, now=due + 10)
                due += 86400
        self.assertEqual(self.store.claim(due)["revision"], 5)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "private" / "jobs.db"
        self.store = Store(self.path)
        self.identity = ("U1", "C1", "100.1")
        self.params = dict(
            owner="U1", channel="C1", thread="100.1", task="論文を調べる", cron="0 8 * * *",
            timezone="Asia/Tokyo", lead_minutes=15, model="sol", effort="high", scope="workspace",
            now=at("2026-01-10T06:00:00+09:00"),
        )
        self.job = self.store.save(**self.params)
        self.due = at("2026-01-10T08:00:00+09:00")
        self.start = self.due - 900

    def change(self, action, job=None, now=None):
        job = job or self.job
        return self.store.change(job["id"], job["revision"], *self.identity, action, now or self.start)

    def prepare(self):
        run_id = self.store.claim(self.start)["run_id"]
        self.store.complete(run_id, "{}", self.start)
        return run_id

    def test_prepare_early_and_deliver_once(self):
        self.assertEqual(self.job["next_at"], self.due)
        self.assertEqual(self.store.list(*self.identity), [self.job])
        self.assertIsNone(self.store.claim(self.start - 1))
        run = self.store.claim(self.start)
        self.assertEqual(run["due_at"], self.due)
        self.assertEqual(run["next_at"], self.due + 86400)
        self.assertTrue(self.store.current(run["run_id"]))
        self.store.complete(run["run_id"], '{"text":"準備完了"}', self.start + 1)
        self.store.complete(run["run_id"], "duplicate", self.start + 2)
        self.assertIsNone(self.store.take_ready(self.due - 1))
        ready = self.store.take_ready(self.due)
        self.assertEqual(ready, {**run, "result": '{"text":"準備完了"}'})
        self.assertIsNone(self.store.take_ready(self.due))
        self.assertTrue(self.store.current(run["run_id"]))
        self.store.finish(run["run_id"], "sent")
        self.assertFalse(self.store.current(run["run_id"]))
        self.assertIsNone(self.store.claim(self.due))

    def test_late_registration_prepares_immediately(self):
        job = self.store.save(**{**self.params, "job_id": self.job["id"], "revision": 1, "now": self.due - 10})
        self.assertEqual(job["next_at"], self.due)
        self.assertEqual(self.store.claim(self.due - 9)["due_at"], self.due)

    def test_long_lead_does_not_skip_next_delivery(self):
        job = self.store.save(**{**self.params, "job_id": self.job["id"], "revision": 1, "cron": "* * * * *"})
        run = self.store.claim(self.params["now"])
        self.assertEqual(run["due_at"], job["next_at"])
        self.assertEqual(run["next_at"], job["next_at"] + 60)

    def test_edit_pause_resume_delete_and_stale_revision(self):
        prepared = self.prepare()
        paused = self.change("pause")
        self.assertFalse(paused["active"])
        self.assertFalse(self.store.current(prepared))
        self.assertIsNone(self.store.take_ready(self.due))
        with self.assertRaises(ValueError):
            self.change("resume")
        params = {**self.params, "job_id": paused["id"], "revision": paused["revision"], "task": "比較する"}
        updated = self.store.save(**params)
        self.assertFalse(updated["active"])
        self.assertEqual(updated["task"], "比較する")
        with self.assertRaises(ValueError):
            self.store.save(**params)
        self.assertIsNone(self.store.claim(self.due + 1))
        resumed = self.change("resume", updated, self.due + 1)
        self.assertTrue(resumed["active"])
        self.assertEqual(resumed["next_at"], self.due + 86400)
        self.assertFalse(self.change("delete", resumed)["active"])
        self.assertEqual(self.store.list(*self.identity), [])
        with self.assertRaises(ValueError):
            self.change("resume", resumed)

    def test_all_identity_fields_must_match(self):
        for field in ("owner", "channel", "thread"):
            params = {**self.params, field: "different"}
            identity = [params[k] for k in ("owner", "channel", "thread")]
            with self.subTest(field=field):
                self.assertEqual(self.store.list(*identity), [])
                with self.assertRaises(ValueError):
                    self.store.change(self.job["id"], 1, *identity, "delete", self.start)
                with self.assertRaises(ValueError):
                    self.store.save(**params, job_id=self.job["id"], revision=1)
        self.assertEqual(self.store.list(*self.identity), [self.job])

    def test_skip_backlog_and_never_overlap(self):
        now = self.due + 20 * 86400 + 28
        run = self.store.claim(now)
        self.assertEqual(run["due_at"], now - 28)
        self.assertIsNone(self.store.claim(now + 86400))
        self.store.complete(run["run_id"], "{}", now)
        self.assertIsNone(self.store.claim(now + 86400))
        self.store.take_ready(now)
        self.assertIsNone(self.store.claim(now + 86400))
        self.store.finish(run["run_id"], "failed")
        self.assertIsNone(self.store.claim(now))
        self.assertNotEqual(self.store.claim(now + 86400)["run_id"], run["run_id"])

    def test_edit_during_preparation_discards_output_and_blocks_overlap(self):
        run = self.store.claim(self.start)
        self.store.save(**self.params, job_id=self.job["id"], revision=1)
        self.assertFalse(self.store.current(run["run_id"]))
        self.assertIsNone(self.store.claim(self.start))
        self.store.complete(run["run_id"], "{}", self.start)
        self.assertIsNone(self.store.take_ready(self.due))
        self.assertEqual(self.store.claim(self.due)["revision"], 2)

    def test_resuming_an_active_job_does_not_repeat_prepared_work(self):
        prepared = self.prepare()
        with self.assertRaisesRegex(ValueError, "稼働中"):
            self.change("resume", now=self.start + 10)
        self.assertIsNone(self.store.claim(self.start + 10))
        self.assertEqual(self.store.take_ready(self.due)["run_id"], prepared)

    def test_recovery_keeps_ready_and_does_not_repeat_interrupted_work(self):
        first = self.store.claim(self.start)
        self.store.save(**self.params)
        prepared = self.prepare()
        store = Store(self.path)
        store.recover()
        self.assertFalse(store.current(first["run_id"]))
        self.assertIsNone(store.claim(self.due))
        self.assertEqual(store.take_ready(self.due)["run_id"], prepared)
        store.recover()
        self.assertEqual(store.take_ready(self.due)["run_id"], prepared)
        # 照合の仕組みがなかった旧版が送信中に停止した記録に戻す。
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE runs SET result='{}' WHERE run_id=?", (prepared,))
        store.recover()
        self.assertIsNone(store.take_ready(self.due))
        self.assertFalse(store.current(prepared))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT status FROM runs").fetchall(), [("interrupted",)] * 2)

    def test_schedule_edit_during_delivery_cannot_requeue_or_block_next_revision(self):
        prepared = self.prepare()
        self.store.take_ready(self.due)
        self.store.save(**self.params, job_id=self.job["id"], revision=1)
        self.assertFalse(self.store.save_delivery(prepared, "{}", retry=True))
        self.assertIsNone(self.store.take_ready(self.due))
        self.assertEqual(self.store.claim(self.due)["revision"], 2)

    def test_retry_delay_does_not_block_another_schedule_and_pause_cancels_delivery(self):
        first = self.prepare()
        self.store.take_ready(self.due)
        self.store.save_delivery(first, json.dumps({"retry_at": self.due + 30}), retry=True)
        self.store.save(**self.params)
        second = self.prepare()
        self.assertEqual(self.store.take_ready(self.due)["run_id"], second)
        self.change("pause")
        self.assertIsNone(self.store.take_ready(self.due + 30))

    def test_competing_workers_claim_and_send_only_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            run, = filter(None, pool.map(self.store.claim, [self.start] * 4))
            self.store.complete(run["run_id"], "{}", self.start)
            ready, = filter(None, pool.map(self.store.take_ready, [self.due] * 4))
        self.assertEqual(ready["run_id"], run["run_id"])
