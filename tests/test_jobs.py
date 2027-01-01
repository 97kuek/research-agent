"""定期処理の登録・実行・配信を、固定時刻と一時 DB で確かめる。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path

from src.jobs import PendingDelivery, Store, next_time, weekly_id


def at(iso):
    return datetime.fromisoformat(iso).timestamp()


class ScheduleTest(unittest.TestCase):
    def test_zone_and_weekend(self):
        friday = at("2026-03-06T08:00:00-05:00")
        monday = at("2026-03-09T08:00:00-04:00")
        self.assertEqual(next_time("0 8 * * 1-5", "America/New_York", 10, friday), monday)

    def test_old_schedule_migration_preserves_deleted_weeklies_and_grants_no_notion_access(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "older.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE jobs(
                id TEXT PRIMARY KEY, revision INTEGER, active INTEGER, owner TEXT, channel TEXT, thread TEXT,
                task TEXT, cron TEXT, timezone TEXT, lead_minutes INTEGER, model TEXT, effort TEXT, scope TEXT,
                next_at REAL)""")
            db.execute("""INSERT INTO jobs VALUES('old',1,1,'U1','C1','100.1','集計','0 8 * * *','UTC',
                                                   0,'opus','high','study',123)""")
            # 同じチャンネルへの別の投稿と週報は別の登録者。
            db.executemany("""INSERT INTO jobs VALUES(?,1,1,?,'C3','','集計','0 8 * * *','UTC',
                                                   0,NULL,NULL,'study',123)""",
                           [(weekly_id("C3"), "U1"), ("other", "U2")])
            db.execute("CREATE TABLE weekly_defaults (channel TEXT PRIMARY KEY)")
            db.execute("INSERT INTO weekly_defaults VALUES ('C1'), ('C2'), ('C3')")
            db.execute("CREATE TABLE deleted_weekly (channel TEXT PRIMARY KEY, owner TEXT, scope TEXT, revision INTEGER)")
            db.execute("INSERT INTO deleted_weekly VALUES ('C1', 'U1', 'study', 4)")
        store = Store(path)
        row, = store.list("U1", "C1", "100.1")
        self.assertEqual((row["task"], row["next_at"], row["notion"]), ("集計", 123, ""))
        with store._db() as db:
            self.assertEqual(db.execute("SELECT owner FROM weekly WHERE channel='C3'").fetchone()[0], "U1")
            self.assertEqual(db.execute("SELECT initial_timezone FROM weekly WHERE channel='C3'").fetchone()[0], "UTC")
        self.assertEqual(store.deleted_weekly("U1", "C1", "study"), 4)
        self.assertIsNone(store.deleted_weekly("U2", "C1", "study"))
        self.assertIsNone(store.deleted_weekly("U1", "C2", "study"))
        for channel in ("C1", "C2"):
            self.assertFalse(store.ensure_weekly(owner="U1", channel=channel, scope="study", timezone="UTC", now=0))

    def test_review_cannot_use_the_previous_admin_channel(self):
        store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.db")
        midnight = at("2026-01-10T00:00:00+09:00")
        store.sync_review(owner="U1", channel="C1", timezone="Asia/Tokyo", now=midnight - 60)
        run = store.claim(midnight)
        store.sync_review(owner="U1", channel="C2", timezone="Asia/Tokyo", now=midnight + 1)
        self.assertFalse(store.current(run["run_id"]))
        store.finish(run["run_id"], "access_changed")
        self.assertEqual(store.claim(midnight + 86400)["channel"], "C2")

    def test_only_unedited_weekly_defaults_migrate_without_changing_next_delivery(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.db"
        store = Store(path)
        params = dict(owner="U1", scope="study", timezone="Asia/Tokyo", now=0)
        store.ensure_weekly(channel="C3", **params)
        pending, = store.list("U1", "C3", "")
        run = store.claim(pending["next_at"])
        store.complete(run["run_id"], "{}", pending["next_at"])
        for channel in ("C1", "C2"):
            store.ensure_weekly(channel=channel, **params)
        with store._db(write=True) as db:
            db.execute("UPDATE jobs SET model='sonnet', effort='medium'")
        weekly, = store.list("U1", "C1", "any")
        store.save(**dict(params, channel="C2", thread="1.2", job_id=weekly_id("C2"), revision=1,
                          task=weekly["task"], cron=weekly["cron"], timezone=weekly["timezone"],
                          model="haiku", effort="medium"))
        store = Store(path)
        current, = store.list("U1", "C1", "any")
        edited, = store.list("U1", "C2", "any")
        self.assertEqual((current["model"], current["effort"], current["next_at"]), (None, None, weekly["next_at"]))
        self.assertEqual((edited["model"], edited["effort"]), ("haiku", "medium"))
        ready = store.take_ready(pending["next_at"])
        self.assertEqual((ready["run_id"], ready["model"]), (run["run_id"], "sonnet"))
        store.finish(ready["run_id"], "sent")
        self.assertIsNone(store.list("U1", "C3", "")[0]["model"])

        # 旧週報を待機中に再起動し、次週まで停止した場合も、次の回はチャンネルの既定に従う。
        path = path.with_name("waiting.db")
        store = Store(path)
        store.ensure_weekly(channel="C1", **params)
        with store._db(write=True) as db:
            db.execute("UPDATE jobs SET model='sonnet', effort='medium'")
        run = store.claim(weekly["next_at"])
        store.complete(run["run_id"], '{"retry_at": 1}', run["due_at"], retry_start=True)
        following = Store(path).claim(run["next_at"])
        self.assertEqual((following["model"], following["effort"], following["revision"]), (None, None, 2))

    def test_weekly_is_seeded_once_and_keeps_edits_pause_and_deletion_across_restarts(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.db"
        store = Store(path)
        friday = at("2026-01-09T19:00:00+09:00")
        params = dict(owner="U1", channel="C1", scope="study", timezone="Asia/Tokyo", now=friday - 60)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(lambda _: store.ensure_weekly(**params), range(2))), 1)
        self.assertIsNone(store.claim(friday - 1))
        run = store.claim(friday)
        job_id = weekly_id("C1")
        self.assertEqual((run["id"], run["thread"], run["due_at"], run["lead_minutes"]), (job_id, "", friday, 0))
        store.finish(run["run_id"], "sent")

        edit = dict(params, task="今週の成果", now=friday, cron="0 18 * * 5", thread="10.1",
                    timezone="Asia/Tokyo", model="sol", effort="medium")
        row = store.save(**edit, job_id=job_id, revision=1)
        self.assertEqual((row["thread"], row["next_at"]), ("", friday + 7 * 86400 - 3600))
        store.change(job_id, 2, "U1", "C1", "10.2", "pause", friday)
        store = Store(path)
        self.assertFalse(store.ensure_weekly(**params))
        row, = store.list("U1", "C1", "10.3")
        self.assertEqual((row["task"], row["cron"], row["active"]), ("今週の成果", "0 18 * * 5", 0))
        with store._db(write=True) as db:
            db.execute("DELETE FROM weekly WHERE channel='C1'")
        store.change(job_id, 3, "U1", "C1", "10.4", "delete", friday)
        self.assertEqual(store.deleted_weekly("U1", "C1", "study"), 4)
        store = Store(path)
        self.assertFalse(store.ensure_weekly(**params))
        self.assertEqual(store.list("U1", "C1", "10.5"), [])
        self.assertTrue(store.ensure_weekly(**dict(params, channel="C2")))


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

    def test_competing_workers_prepare_early_and_deliver_once(self):
        self.assertIsNone(self.store.claim(self.start - 1))
        with ThreadPoolExecutor(max_workers=4) as pool:
            run, = filter(None, pool.map(self.store.claim, [self.start] * 4))
            self.store.complete(run["run_id"], '{"text":"準備完了"}', self.start + 1)
            self.store.complete(run["run_id"], "duplicate", self.start + 2)
            self.assertIsNone(self.store.take_ready(self.due - 1))
            ready, = filter(None, pool.map(self.store.take_ready, [self.due] * 4))
        self.assertEqual(ready["run_id"], run["run_id"])
        self.assertEqual(ready["result"], '{"text":"準備完了"}')
        self.assertIsNone(self.store.take_ready(self.due))
        self.store.finish(run["run_id"], "sent")
        self.assertIsNone(self.store.claim(self.due))

    def test_only_the_owners_weekly_job_is_visible_across_threads(self):
        defaults = {k: self.params[k] for k in ("owner", "channel", "scope", "timezone", "now")}
        self.store.ensure_weekly(**defaults)
        self.assertFalse(self.store.ensure_weekly(**dict(defaults, owner="U2")))
        self.store.sync_review(owner="U1", channel="C1", timezone="UTC", now=self.start)
        weekly, = self.store.list("U1", "C1", "200.2")
        self.assertEqual(weekly["id"], weekly_id("C1"))
        self.assertCountEqual(self.store.list("U1", "C1"), [self.job, weekly])
        self.assertCountEqual(self.store.list(*self.identity), [self.job, weekly])
        for owner, channel, thread, denied in (
            ("U2", "C1", "100.1", [self.job, weekly]),
            ("U1", "C2", "100.1", [self.job, weekly]),
            ("U1", "C1", "200.2", [self.job]),
        ):
            if thread == self.job["thread"]:
                self.assertEqual(self.store.list(owner, channel), [])
                self.assertEqual(self.store.list(owner, channel, thread), [])
            params = dict(self.params, owner=owner, channel=channel, thread=thread)
            for job in denied:
                with self.subTest(owner=owner, channel=channel, thread=thread, job=job["id"]):
                    with self.assertRaises(ValueError):
                        self.store.change(job["id"], 1, owner, channel, thread, "delete", self.start)
                    with self.assertRaises(ValueError):
                        self.store.save(**params, job_id=job["id"], revision=1)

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
        edit = dict(self.params, job_id=self.job["id"], revision=1, task="論文を3本調べる")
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

    def test_unchanged_settings_preserve_ready_delivery_even_with_old_confirmation(self):
        prepared = self.prepare()
        with self.assertRaises(ValueError):
            self.store.change(self.job["id"], 1, *self.identity, "resume", self.start + 10)
        self.assertIsNone(self.store.claim(self.start + 10))
        edit = dict(self.params, job_id=self.job["id"], revision=1, now=self.due)
        for changed in ({"scope": "other"}, {"revision": 2}):
            with self.assertRaises(ValueError):
                self.store.save(**(edit | changed), cancel_due_at=self.due)
        for consent in (None, self.due):
            row = self.store.save(**edit, cancel_due_at=consent)
            self.assertEqual((row["revision"], row["next_at"]), (1, self.due + 86400))
        self.assertEqual(self.store.take_ready(self.due)["run_id"], prepared)
        self.assertIsNone(self.store.take_ready(self.due))

    def test_equivalent_cron_preserves_the_prepared_run_even_after_cancellation_approval(self):
        prepared = self.prepare()
        edit = dict(self.params, job_id=self.job["id"], revision=1, now=self.start + 60,
                    cancel_due_at=self.due)
        for cron in ("0  8 * * *", " 00 08 * * * "):
            job = self.store.save(**dict(edit, cron=cron))
            self.assertEqual((job["revision"], job["next_at"]), (1, self.due + 86400))
            self.assertIsNone(self.store.claim(self.start + 61))
        self.assertEqual(self.store.take_ready(self.due)["run_id"], prepared)

    def test_retry_during_delivery_cannot_discard_the_rest_or_the_receipt(self):
        prepared = self.prepare()
        edit = dict(self.params, job_id=self.job["id"], revision=1, now=self.due + 1,
                    cancel_due_at=self.due, task="変更")
        for state in ('{"first_ts":"200.1","receipt":null,"text":"続き"}', '{"receipt":"check","text":"照合中"}'):
            self.store.take_ready(self.due)
            self.store.save_delivery(prepared, state, retry=True)
            self.store = Store(self.path)
            self.store.recover()
            self.assertEqual(self.store.list(*self.identity)[0]["last_status"], "sending")
            with self.assertRaises(PendingDelivery):
                self.store.save(**edit)
            for action in ("pause", "delete"):
                with self.assertRaises(PendingDelivery):
                    self.store.change(self.job["id"], 1, *self.identity, action, self.due, cancel_due_at=self.due)
        self.assertEqual(self.store.take_ready(self.due)["result"], state)
        self.store.finish(prepared, "sent")
        self.assertEqual(self.store.save(**edit)["revision"], 2)

    def test_preflight_retry_can_still_be_cancelled(self):
        prepared = self.prepare()
        self.store.take_ready(self.due)
        self.store.save_delivery(prepared, '{"receipt":null}', retry=True)
        self.assertEqual(self.store.list(*self.identity)[0]["last_status"], "ready")
        self.store.change(self.job["id"], 1, *self.identity, "pause", self.due, cancel_due_at=self.due)
        self.assertIsNone(self.store.take_ready(self.due))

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
