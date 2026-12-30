"""定期処理の登録・実行・配信を、固定時刻と一時 DB で確かめる。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path

from src.jobs import PendingDelivery, Store, next_time


def at(iso):
    return datetime.fromisoformat(iso).timestamp()


class ScheduleTest(unittest.TestCase):
    def test_zone_and_weekend(self):
        friday = at("2026-03-06T08:00:00-05:00")
        monday = at("2026-03-09T08:00:00-04:00")
        self.assertEqual(next_time("0 8 * * 1-5", "America/New_York", 10, friday), monday)

    def test_old_schedule_table_migrates_with_no_notion_access(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "older.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE jobs(
                id TEXT PRIMARY KEY, revision INTEGER, active INTEGER, owner TEXT, channel TEXT, thread TEXT,
                task TEXT, cron TEXT, timezone TEXT, lead_minutes INTEGER, model TEXT, effort TEXT, scope TEXT,
                next_at REAL)""")
            db.execute("""INSERT INTO jobs VALUES('old',1,1,'U1','C1','100.1','集計','0 8 * * *','UTC',
                                                   0,'opus','high','study',123)""")
        row, = Store(path).list("U1", "C1", "100.1")
        self.assertEqual((row["task"], row["next_at"], row["notion"]), ("集計", 123, ""))

    def test_review_cannot_use_the_previous_admin_channel(self):
        store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.db")
        midnight = at("2026-01-10T00:00:00+09:00")
        store.sync_review(owner="U1", channel="C1", timezone="Asia/Tokyo", now=midnight - 60)
        run = store.claim(midnight)
        store.sync_review(owner="U1", channel="C2", timezone="Asia/Tokyo", now=midnight + 1)
        self.assertFalse(store.current(run["run_id"]))
        store.finish(run["run_id"], "access_changed")
        self.assertEqual(store.claim(midnight + 86400)["channel"], "C2")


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

    def prepare(self):
        run_id = self.store.claim(self.start)["run_id"]
        self.store.complete(run_id, "{}", self.start)
        return run_id

    def test_prepare_early_and_deliver_once(self):
        self.assertIsNone(self.store.claim(self.start - 1))
        run = self.store.claim(self.start)
        self.store.complete(run["run_id"], '{"text":"準備完了"}', self.start + 1)
        self.store.complete(run["run_id"], "duplicate", self.start + 2)
        self.assertIsNone(self.store.take_ready(self.due - 1))
        self.assertEqual(self.store.take_ready(self.due)["result"], '{"text":"準備完了"}')
        self.assertIsNone(self.store.take_ready(self.due))
        self.store.finish(run["run_id"], "sent")
        self.assertIsNone(self.store.claim(self.due))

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

    def test_edit_during_preparation_needs_consent_and_blocks_overlap(self):
        run = self.store.claim(self.start)
        edit = dict(self.params, job_id=self.job["id"], revision=1)
        for due in (None, self.due + 86400):
            with self.assertRaises(PendingDelivery):
                self.store.save(**edit, cancel_due_at=due)
            self.assertTrue(self.store.current(run["run_id"]))
        self.store.save(**edit, cancel_due_at=self.due)
        self.assertFalse(self.store.current(run["run_id"]))
        self.assertEqual(self.store.list(*self.identity)[0]["last_status"], "cancelled")
        self.assertIsNone(self.store.claim(self.start))
        self.store.complete(run["run_id"], "{}", self.start)
        self.assertIsNone(self.store.take_ready(self.due))
        self.assertEqual(self.store.claim(self.due)["revision"], 2)

    def test_resuming_an_active_job_does_not_repeat_prepared_work(self):
        prepared = self.prepare()
        with self.assertRaises(ValueError):
            self.store.change(self.job["id"], self.job["revision"], *self.identity, "resume", self.start + 10)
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

    def test_schedule_edit_waits_for_delivery_even_after_cancellation_preview(self):
        prepared = self.prepare()
        self.store.take_ready(self.due)
        with self.assertRaises(PendingDelivery):
            self.store.change(self.job["id"], 1, *self.identity, "delete", self.due, cancel_due_at=self.due)
        self.assertTrue(self.store.save_delivery(prepared, "{}", retry=True))
        self.assertEqual(self.store.take_ready(self.due)["run_id"], prepared)
        self.store.finish(prepared, "sent")
        self.store.change(self.job["id"], 1, *self.identity, "delete", self.due)
        self.assertFalse(self.store.list(*self.identity))

    def test_competing_workers_claim_and_send_only_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            run, = filter(None, pool.map(self.store.claim, [self.start] * 4))
            self.store.complete(run["run_id"], "{}", self.start)
            ready, = filter(None, pool.map(self.store.take_ready, [self.due] * 4))
        self.assertEqual(ready["run_id"], run["run_id"])
