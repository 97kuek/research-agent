"""Slack で登録した定期実行と、組み込みを含む全ジョブの実行履歴。"""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from ...domain.schedule import ChannelJob, Delivery, Schedule


def _encode(job: ChannelJob) -> str:
    data = asdict(job)
    if not job.paused:
        # 旧版の JSON と同じ形に保ち、更新時の比較と再開を壊さない。
        del data["paused"]
    return json.dumps(data, default=datetime.isoformat, ensure_ascii=False)


class Jobs:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def initialize(self) -> None:
        """run.sh の排他ロック取得後、前のプロセスで結果を残せなかった実行を区別する。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS channel_jobs (
                    id TEXT PRIMARY KEY, channel TEXT NOT NULL, owner TEXT NOT NULL, definition TEXT
                );
                CREATE TABLE IF NOT EXISTS job_runs (
                    job_id TEXT NOT NULL, slot TEXT NOT NULL, status TEXT NOT NULL,
                    started REAL, finished REAL, error TEXT, PRIMARY KEY(job_id, slot)
                );
                CREATE TABLE IF NOT EXISTS builtin_overrides (
                    job_id TEXT PRIMARY KEY, at TEXT, weekday TEXT, paused INTEGER NOT NULL, changed TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS issue_watches (
                    number INTEGER, channel TEXT, thread TEXT, owner TEXT,
                    PRIMARY KEY(number, channel, thread, owner)
                );
                CREATE TABLE IF NOT EXISTS release_notices (
                    channel TEXT NOT NULL, tag TEXT NOT NULL, PRIMARY KEY(channel, tag)
                );
                CREATE TABLE IF NOT EXISTS operations (
                    id INTEGER PRIMARY KEY CHECK (id=1), snapshot TEXT NOT NULL
                );
            """)
            # 旧版の処理成功には配信結果が残っていない。旧列は切り戻しのため維持する。
            if "delivery" not in {row[1] for row in db.execute("PRAGMA table_info(job_runs)")}:
                db.execute("ALTER TABLE job_runs ADD COLUMN delivery TEXT")
            db.execute("UPDATE job_runs SET status='unknown' WHERE status='running'")

    def overrides(self) -> dict[str, tuple[Schedule | None, bool]]:
        with self._db() as db:
            return {name: (Schedule(at, day) if at else None, bool(paused))
                    for name, at, day, paused in db.execute("SELECT job_id,at,weekday,paused FROM builtin_overrides")}

    def set_builtin(self, name: str, timing: Schedule | None, paused: bool, now: datetime) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO builtin_overrides VALUES (?,?,?,?,?)",
                       (name, timing.at if timing else None, timing.weekday if timing else None, paused, now.isoformat(timespec="minutes")))

    def watch(self, number: int, channel: str, thread: str, owner: str) -> None:
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO issue_watches VALUES (?,?,?,?)", (number, channel, thread, owner))

    def watches(self) -> list[tuple[int, str, str, str]]:
        with self._db() as db:
            return db.execute("SELECT number,channel,thread,owner FROM issue_watches").fetchall()

    def unwatch(self, number: int, channel: str, thread: str, owner: str) -> bool:
        with self._db() as db:
            return db.execute("DELETE FROM issue_watches WHERE number=? AND channel=? AND thread=? AND owner=?",
                              (number, channel, thread, owner)).rowcount == 1

    def reserve_release(self, channel: str, tag: str) -> bool:
        """送信前に確保し、到達不明でも同じ版を再投稿しない。"""
        with self._db() as db:
            return db.execute("INSERT OR IGNORE INTO release_notices VALUES (?, ?)", (channel, tag)).rowcount == 1

    def monitor_state(self) -> dict:
        with self._db() as db:
            row = db.execute("SELECT snapshot FROM operations WHERE id=1").fetchone()
        if row:
            return json.loads(row[0])
        # 旧版で通知済みの警告は、最初の保存まで元のスレッドを引き継ぐ。
        old = self.path.with_name("operations.json")
        return json.loads(old.read_text()) if old.is_file() and not old.is_symlink() else {}

    def save_monitor(self, state: dict) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO operations(id, snapshot) VALUES (1, ?)", (json.dumps(state),))

    def migrate_reviews(self, scopes: list[str]) -> None:
        """旧版の全体設定と最終枠を最初の移行時だけ継承する。旧履歴は実績として複製しない。"""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM job_runs WHERE job_id LIKE 'nightly_review:%' LIMIT 1").fetchone():
                return
            for key in scopes:
                db.execute("""INSERT OR IGNORE INTO builtin_overrides
                              SELECT ?,at,weekday,paused,changed FROM builtin_overrides WHERE job_id='nightly_review'""", (key,))
                db.execute("""INSERT OR IGNORE INTO job_runs(job_id,slot,status)
                              SELECT ?,slot,'baseline' FROM job_runs WHERE job_id='nightly_review' ORDER BY slot DESC LIMIT 1""", (key,))

    def seed(self, job_id: str, slot: datetime) -> None:
        """移行時や初回起動時の基準を一度だけ保存する。"""
        with self._db() as db:
            db.execute("""INSERT INTO job_runs(job_id, slot, status)
                          SELECT ?, ?, 'baseline' WHERE NOT EXISTS (SELECT 1 FROM job_runs WHERE job_id=?)""",
                       (job_id, slot.isoformat(timespec="minutes"), job_id))

    def last_results(self) -> dict[str, tuple[str, str]]:
        """各予定で時刻が最新の行を一括取得する。時刻と予定 ID の組は一意。"""
        with self._db() as db:
            rows = db.execute("""
                SELECT job_id, slot, coalesce(delivery, status) FROM job_runs
                JOIN (SELECT job_id, max(slot) AS slot FROM job_runs GROUP BY job_id) USING(job_id, slot)
            """)
            return {job: (slot, status) for job, slot, status in rows}

    def latest(self) -> dict[str, str]:
        # 変更や再開より前の枠を、確認のたびに起動待ちへ戻さない。
        with self._db() as db:
            return dict(db.execute("""
                SELECT job_id, max(slot) FROM (
                    SELECT job_id, max(slot) AS slot FROM job_runs GROUP BY job_id
                    UNION ALL SELECT job_id, changed FROM builtin_overrides
                ) GROUP BY job_id
            """))

    def claim(self, job_id: str, slot: str) -> bool:
        # 同じ予定の競合と、前回がまだ動いている間の重複を一つの書き込みで防ぐ。
        with self._db() as db:
            return db.execute("""
                INSERT INTO job_runs(job_id, slot, status, started)
                SELECT ?, ?, 'running', unixepoch()
                WHERE NOT EXISTS (SELECT 1 FROM job_runs WHERE job_id=? AND (slot>=? OR status='running'))
                  AND NOT EXISTS (SELECT 1 FROM builtin_overrides WHERE job_id=? AND (paused OR changed>=?))
            """, (job_id, slot, job_id, slot, job_id, slot)).rowcount == 1

    def finish(self, job_id: str, slot: str, error: str | None, delivery: Delivery | None = None) -> None:
        with self._db() as db:
            db.execute("UPDATE job_runs SET status=?, finished=unixepoch(), error=?, delivery=? WHERE job_id=? AND slot=?",
                       ("failed" if error else "success", error, delivery, job_id, slot))

    def last_result(self, job_id: str) -> tuple[str, str] | None:
        with self._db() as db:
            return db.execute("SELECT slot, coalesce(delivery, status) FROM job_runs WHERE job_id=? ORDER BY slot DESC LIMIT 1", (job_id,)).fetchone()

    def last_delivery_start(self, job: ChannelJob) -> float | None:
        # 集計中に加わった更新を次回拾えるよう、配信完了より前の時刻を使う。
        with self._db() as db:
            return db.execute("SELECT max(started) FROM job_runs WHERE job_id=? AND delivery='delivered' AND started>=?",
                              (job.id, int(job.created.timestamp()))).fetchone()[0]

    def count_registered(self) -> int:
        with self._db() as db:
            return db.execute("SELECT count(*) FROM channel_jobs WHERE definition IS NOT NULL").fetchone()[0]

    def unresolved(self, since: float) -> dict[str, int]:
        """予定ごとの直近の終了結果だけを数える。解除済みの予定は除く。"""
        with self._db() as db:
            return dict(db.execute("""
                WITH last AS (
                    SELECT job_id, max(slot) AS slot FROM job_runs
                    WHERE status NOT IN ('baseline', 'running') GROUP BY job_id
                )
                SELECT CASE WHEN delivery='partial' THEN 'failed' ELSE coalesce(delivery,status) END AS result, count(*) FROM job_runs JOIN last USING(job_id, slot)
                LEFT JOIN channel_jobs ON channel_jobs.id=job_runs.job_id
                WHERE (status IN ('failed', 'unknown') OR delivery IN ('partial', 'unknown')) AND started>=?
                  AND (channel_jobs.id IS NULL OR definition IS NOT NULL)
                GROUP BY 1
            """, (since,)))

    def history(self, channel: str, owner: str, builtins: dict[str, str], start: date, end: date) -> list[tuple[str, str, str]]:
        """有効な組み込みと本人の登録済み予定に限り、予定時刻と成否だけを返す。"""
        with self._db() as db:
            return db.execute("""
                SELECT job_id, slot, coalesce(delivery, status) FROM job_runs
                WHERE slot>=? AND slot<? AND status IN ('running', 'success', 'failed', 'unknown')
                  AND (job_id IN (SELECT value FROM json_each(?)) OR job_id IN (
                    SELECT id FROM channel_jobs WHERE channel=? AND owner=? AND definition IS NOT NULL
                  ))
                ORDER BY slot DESC, job_id
            """, (start.isoformat(), end.isoformat(), json.dumps(list(builtins)), channel, owner)).fetchall()

    def outcomes(self, start: date, end: date) -> dict[str, int]:
        with self._db() as db:
            return dict(db.execute("""SELECT coalesce(delivery, status), count(*) FROM job_runs
                                      WHERE slot>=? AND slot<? AND status!='baseline' GROUP BY 1""",
                                   (start.isoformat(), end.isoformat())))

    def register(self, job: ChannelJob) -> bool:
        data = _encode(job)
        with self._db() as db:
            return db.execute("INSERT OR IGNORE INTO channel_jobs VALUES (?, ?, ?, ?)", (job.id, job.channel, job.owner, data)).rowcount == 1

    def change(self, before: ChannelJob, after: ChannelJob | None) -> bool:
        """会話中にほかのスレッドで更新された予定は上書きしない。解除後も再配送に備えて ID を残す。"""
        with self._db() as db:
            return db.execute("UPDATE channel_jobs SET definition=? WHERE id=? AND channel=? AND owner=? AND definition=?",
                              (_encode(after) if after else None, before.id, before.channel, before.owner, _encode(before))).rowcount == 1

    def current(self, job: ChannelJob) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM channel_jobs WHERE id=? AND definition=?", (job.id, _encode(job))).fetchone() is not None

    def registered(self, channel: str | None = None, owner: str | None = None, *, job_id: str | None = None) -> list[ChannelJob]:
        jobs = []
        with self._db() as db:
            for (definition,) in db.execute("""SELECT definition FROM channel_jobs WHERE definition IS NOT NULL
                                               AND (? IS NULL OR channel=?) AND (? IS NULL OR owner=?)
                                               AND (? IS NULL OR id=?)""", (channel, channel, owner, owner, job_id, job_id)):
                data = json.loads(definition)
                data["created"] = datetime.fromisoformat(data["created"])
                data["schedule"] = Schedule(**data["schedule"])
                jobs.append(ChannelJob(**data))
        return jobs
