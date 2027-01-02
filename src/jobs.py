"""定期実行の予定と履歴。準備済みの返信は、配信の続きだけを引き継ぐ。"""

import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

WEEKLY_TASK = "全研究の直近7日間の実験件数、モデル別の利用回数、改善件数を管理チャンネルに届ける。"

REVIEW_JOB = "rating-review"  # 登録済みの予定と停止中の実行を引き継ぐ固定 ID
_PART = re.compile(r"(?:\*|[0-9]{1,2}(?:-[0-9]{1,2})?)(?:/[0-9]{1,2})?")
_CURRENT = """
    FROM runs r JOIN jobs j ON r.job_id=j.id AND r.revision=j.revision
    WHERE j.active=1
"""
# 実行中に設定が変わっても、同じ予定の次の回は重ねない。
_PENDING = "status IN ('waiting','running','ready','sending')"
# 部分索引 one_pending_run と同じ条件で候補を絞り、完了した履歴を毎回読まずに済ませる。
_PENDING_RUNS = "SELECT j.*, r.run_id, r.due_at, r.result " + _CURRENT + " AND " + _PENDING
_ACTIVE_RUN = "SELECT 1 " + _CURRENT + " AND run_id=? AND status IN ('running','ready','sending')"
# 再試行待ちでも、一部を送信済みか受領の照合中なら、表示と取消の両方で配信中として扱う。
_DELIVERY_STATUS = """
    CASE WHEN r.status='ready' AND json_valid(r.result)
         THEN CASE WHEN coalesce(json_extract(r.result,'$.first_ts'),json_extract(r.result,'$.receipt')) IS NOT NULL
                   THEN 'sending' ELSE 'ready' END
         ELSE r.status END
"""


class PendingDelivery(ValueError):
    """確認カードに載っていなかった配信があるため、変更前にもう一度確認する。"""


def weekly_id(channel):
    """週報はチャンネルごとに同じ ID を使い、手動登録の UUID と区別する。"""
    return "weekly-" + uuid5(NAMESPACE_URL, f"slack://channel?id={channel}").hex


def is_weekly(job):
    return job["thread"] == "" and job["id"] == weekly_id(job["channel"])


def totals_only(job):
    """週報は集計時刻だけを変更できる。旧版の本文・モデル・外部連携を使わない。"""
    return (job["task"] == WEEKLY_TASK and not job.get("notion") and not job["lead_minutes"]
            and job["model"] is None and job["effort"] is None)


def weekly_settings(timezone):
    return dict(task=WEEKLY_TASK, cron="0 19 * * 5", timezone=timezone, lead_minutes=0)


def display_time(timestamp, timezone):
    return datetime.fromtimestamp(timestamp, ZoneInfo(timezone)).strftime("%Y/%m/%d %H:%M")


def listing(row, channel, thread, defaults):
    """一覧を依頼されたときだけ表示用の時刻・配信先・現在のモデルを補う。"""
    job = dict(row)
    if not job.get("notion"):
        job.pop("notion", None)
    target = job.pop("thread")
    if not target:
        job["destination"] = "このチャンネルの新しい親投稿"
    elif target != thread:
        job.update(destination="別のスレッド", thread_key=f"{channel}:{target}")
    else:
        job["destination"] = "このスレッド"
    due = job.pop("next_at")
    if job["active"]:
        job["next_due_at"] = display_time(due, job["timezone"])
    if "last_due_at" in job:
        job["last_due_at"] = display_time(job["last_due_at"], job["timezone"])
    if not target:
        del job["model"], job["effort"]
    elif inherited := [k for k in ("model", "effort") if job[k] is None]:
        job["channel_defaults"] = inherited
        job["model"], job["effort"] = selection(row, defaults)
    return job


def selection(job, defaults):
    """NULL の項目だけ、表示時・実行時のチャンネル設定に従う。"""
    model, effort = defaults
    return job["model"] or model, job["effort"] or effort


def same_schedule(job, values):
    """本人・対象・版の照合後に、実行条件と外部連携を比較する。"""
    fields = ("timezone", "lead_minutes", "model", "effort")
    return (job["task"] == values["task"] and all(job[k] == values[k] for k in fields)
            and job["notion"] == values.get("notion", "")
            and (job["cron"] == values["cron"] or
                 _schedule(job["cron"], "UTC", 0).expanded == _schedule(values["cron"], "UTC", 0).expanded))


def _schedule(cron, timezone, now):
    fields = cron.split() if isinstance(cron, str) else []
    if len(fields) != 5 or any("," in f and "*" in f for f in fields) or not all(
        _PART.fullmatch(p) for f in fields for p in f.split(",")
    ):
        raise ValueError("cron は分・時・日・月・曜日の5項目を数字と * , - / で指定してください。")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, TypeError, ValueError, OSError):
        raise ValueError("タイムゾーンは Asia/Tokyo などの地域名で指定してください。") from None
    try:
        return croniter(" ".join(fields), datetime.fromtimestamp(now, zone))
    except (OverflowError, OSError, ValueError):
        raise ValueError("cron の時刻、日付、曜日の範囲を確認してください。") from None


def next_time(cron, timezone, lead_minutes, now):
    """登録・再開後の最初の配信予定。準備時刻が過ぎていればすぐに準備する。"""
    if type(lead_minutes) is not int or lead_minutes < 0:
        raise ValueError("準備時間は0分以上の整数で指定してください。")
    schedule = _schedule(cron, timezone, now)
    try:
        datetime.fromtimestamp(now + lead_minutes * 60, schedule.tzinfo)
        return schedule.get_next(float)
    except (OverflowError, OSError, ValueError):
        raise ValueError("指定した日時に実行できません。日付と準備時間を確認してください。") from None


def describe(cron):
    """よく使う予定を短く表示し、複雑な指定は元の式をそのまま見せる。"""
    minute, hour, day, month, weekday = _schedule(cron, "UTC", 0).expanded
    if hour == day == month == weekday == ["*"]:
        if minute == ["*"]:
            return "毎分"
        if len(minute) == 1:
            return f"毎時{minute[0]}分"
        step = minute[1] - minute[0]
        if minute == list(range(0, 60, step)):
            return ("" if 60 % step == 0 else "毎時0分から") + f"{step}分ごと"
    if month == ["*"] and len(minute) == 1 and "*" not in hour + minute:
        if len(hour) > 1 and day == weekday == ["*"] and hour[0] == 0:
            step = hour[1]
            if 24 % step == 0 and hour == list(range(0, 24, step)):
                return f"0:{minute[0]:02d}から{step}時間ごと"
        if len(hour) > 4:
            return cron
        at = "・".join(f"{h}:{minute[0]:02d}" for h in hour)
        if weekday == ["*"] and day != ["*"] and len(day) == 1:
            return f"毎月{day[0]}日 {at}"
        if day == ["*"]:
            if weekday == ["*"]:
                return f"毎日 {at}"
            if weekday == [1, 2, 3, 4, 5]:
                return f"月〜金曜 {at}"
            return "毎週" + "・".join("日月火水木金土"[d] for d in weekday) + f"曜 {at}"
    return cron


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(f"""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, active INTEGER NOT NULL,
                    owner TEXT NOT NULL, channel TEXT NOT NULL, thread TEXT NOT NULL,
                    task TEXT NOT NULL, cron TEXT NOT NULL, timezone TEXT NOT NULL,
                    lead_minutes INTEGER NOT NULL, model TEXT, effort TEXT, scope TEXT NOT NULL,
                    next_at REAL NOT NULL, notion TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS weekly (
                    channel TEXT PRIMARY KEY, owner TEXT, scope TEXT,
                    registered INTEGER NOT NULL DEFAULT 0, deleted_revision INTEGER
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    due_at REAL NOT NULL, started_at REAL NOT NULL, ready_at REAL,
                    status TEXT NOT NULL, result TEXT, UNIQUE(job_id, revision, due_at)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_pending_run ON runs(job_id) WHERE {_PENDING};
                CREATE INDEX IF NOT EXISTS latest_run ON runs(job_id, started_at);
            """)
            self._upgrade(db)

    @staticmethod
    def _upgrade(db):
        """初回の招待者と週報を削除した記録を旧テーブルから引き継ぐ。"""
        db.execute("DROP INDEX IF EXISTS one_active_run")
        if not db.execute("SELECT 1 FROM pragma_table_info('jobs') WHERE name='notion'").fetchone():
            db.execute("ALTER TABLE jobs ADD COLUMN notion TEXT NOT NULL DEFAULT ''")
        # 削除者の記録がない旧版も、初回登録済みのチャンネルには週報を復活させない。
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        db.create_function("weekly_id", 1, weekly_id)
        if "weekly_defaults" in tables:
            db.execute("""INSERT INTO weekly(channel, owner, scope, registered)
                          SELECT w.channel, j.owner, j.scope, 1 FROM weekly_defaults w
                          LEFT JOIN jobs j ON j.id=weekly_id(w.channel) AND j.channel=w.channel AND j.thread=''""")
            db.execute("DROP TABLE weekly_defaults")
        if "deleted_weekly" in tables:
            db.execute("""INSERT OR REPLACE INTO weekly(channel, owner, scope, registered, deleted_revision)
                          SELECT channel, owner, scope, 1, revision FROM deleted_weekly""")
            db.execute("DROP TABLE deleted_weekly")

    @staticmethod
    def _cancel_weekly(db, job_id):
        # 旧設定の配信待ちだけを取り消し、配信済みの履歴は保つ。
        db.execute(f"UPDATE runs SET status='cancelled', result=NULL WHERE job_id=? AND {_PENDING}", (job_id,))

    def consolidate_weekly(self, admin):
        """標準の週報だけを管理先に集約。時刻・停止・削除と、各研究の招待者や実行履歴は保つ。"""
        if not admin:
            return
        with self._db(write=True) as db:
            for job in db.execute("SELECT * FROM jobs WHERE thread=''").fetchall():
                if not is_weekly(job):
                    continue
                if job["channel"] == admin and totals_only(dict(job)):
                    continue
                # 旧版の配信待ち本文には研究名やリンクが含まれ得る。
                self._cancel_weekly(db, job["id"])
                if job["channel"] == admin:
                    db.execute("""UPDATE jobs SET task=?, model=NULL, effort=NULL, notion='', lead_minutes=0,
                                  revision=revision+1 WHERE id=?""", (WEEKLY_TASK, job["id"]))
                else:
                    db.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
                    db.execute("UPDATE weekly SET registered=0 WHERE channel=?", (job["channel"],))

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                # 候補の選択と予約を同じトランザクション内で直列化する。
                db.execute("BEGIN IMMEDIATE")
            yield db

    def sync_review(self, *, owner, channel, timezone, now):
        """管理者設定に合わせて研究の棚卸しを1件だけ保つ。同じ設定なら停止中の予定も引き継ぐ。"""
        with self._db(write=True) as db:
            if not owner or not channel:
                db.execute("UPDATE jobs SET active=0, revision=revision+1 WHERE id=? AND active=1", (REVIEW_JOB,))
                return
            cron = "0 0 * * *"
            due = next_time(cron, timezone, 0, now)
            # Slack のスレッドに属さない。モデルとエフォートは分析時に研究ごとに選ぶ。
            db.execute("""
                INSERT INTO jobs VALUES (?,1,1,?,?,?,'研究の棚卸し',?,?,0,NULL,NULL,?,?,'')
                ON CONFLICT(id) DO UPDATE SET revision=jobs.revision+1, active=1,
                    owner=excluded.owner, channel=excluded.channel, timezone=excluded.timezone, next_at=excluded.next_at
                WHERE jobs.active=0 OR jobs.owner!=excluded.owner OR jobs.channel!=excluded.channel
                    OR jobs.timezone!=excluded.timezone
            """, (REVIEW_JOB, owner, channel, REVIEW_JOB, cron, timezone, REVIEW_JOB, due))

    def remember_inviter(self, channel, owner, scope):
        """再招待されても、最初の招待者と作業場を保つ。"""
        with self._db(write=True) as db:
            return bool(db.execute("INSERT INTO weekly(channel,owner,scope) VALUES (?,?,?) ON CONFLICT DO NOTHING",
                                   (channel, owner, scope)).rowcount)

    def weekly_owner(self, channel, scope):
        """通常の対話では、その研究の招待者だけを調べる。"""
        row = self.weekly_sources(channel).get(channel)
        return row["owner"] if row and row["scope"] == scope else None

    def weekly_sources(self, channel=None):
        """管理先や招待者を確認するときは対象の1件、移行と合計の計算時だけ全件を読む。"""
        with self._db() as db:
            rows = (db.execute("SELECT * FROM weekly") if channel is None
                    else db.execute("SELECT * FROM weekly WHERE channel=?", (channel,)))
            return {row["channel"]: dict(row) for row in rows}

    def ensure_weekly(self, *, owner, channel, scope, timezone, now, previous=None):
        """管理先の週報を一度だけ登録し、担当の交代後も時刻・停止・削除を保つ。"""
        settings = weekly_settings(timezone)
        if not all(isinstance(v, str) and v.strip() for v in (owner, channel, settings["task"], scope)):
            raise ValueError("週報の内容、依頼者、チャンネル、作業場を確認してください。")
        job_id = weekly_id(channel)
        with self._db(write=True) as db:
            # 予定を削除しても初期登録した事実だけは残す。登録に失敗すれば両方をロールバックする。
            if not db.execute("""INSERT INTO weekly(channel,owner,scope,registered) VALUES (?,?,?,1)
                                 ON CONFLICT(channel) DO UPDATE SET registered=1, owner=excluded.owner,
                                     scope=excluded.scope WHERE registered=0""",
                              (channel, owner, scope)).rowcount:
                # 通常の再招待は担当を変えない。管理先を照合した同期でだけ引き継ぐ。
                if not previous or (previous["owner"], previous["scope"]) == (owner, scope):
                    return False
                if db.execute("""UPDATE weekly SET owner=?, scope=?, deleted_revision=deleted_revision+1
                                 WHERE channel=? AND owner IS ? AND scope IS ?""",
                              (owner, scope, channel, previous["owner"], previous["scope"])).rowcount:
                    self._cancel_weekly(db, job_id)
                    db.execute("""UPDATE jobs SET owner=?, scope=?, revision=revision+1
                                  WHERE id=? AND channel=? AND thread=''""", (owner, scope, job_id, channel))
                return False
            due = next_time(settings["cron"], settings["timezone"], settings["lead_minutes"], now)
            db.execute("""INSERT INTO jobs VALUES (:id,1,1,:owner,:channel,'',:task,:cron,:timezone,
                          :lead_minutes,NULL,NULL,:scope,:due,'')""",
                       dict(settings, id=job_id, owner=owner, channel=channel, scope=scope, due=due))
            return True

    def deleted_weekly(self, owner, channel, scope):
        """削除した週報の本文や外部連携を残さず、本人と作業場が同じときだけ再登録を許す。"""
        with self._db() as db:
            row = db.execute("SELECT deleted_revision FROM weekly WHERE owner=? AND channel=? AND scope=?",
                             (owner, channel, scope)).fetchone()
            return row["deleted_revision"] if row else None

    def list(self, owner, channel, thread=None):
        """本人の予定をチャンネル全体か、指定した配信先と週報に絞って返す。"""
        with self._db() as db:
            rows = db.execute(f"""
                SELECT j.*, r.due_at AS last_due_at,
                    CASE WHEN r.status='running' AND r.revision!=j.revision THEN 'cancelled'
                         ELSE {_DELIVERY_STATUS} END AS last_status FROM jobs j
                LEFT JOIN runs r ON r.run_id=(
                    SELECT run_id FROM runs WHERE job_id=j.id ORDER BY started_at DESC, rowid DESC LIMIT 1
                )
                WHERE j.owner=:owner AND j.channel=:channel AND (
                    (:thread IS NULL AND j.id<>:review) OR j.thread=:thread OR (j.thread='' AND j.id=:weekly)
                )
                ORDER BY j.next_at, j.id
            """, dict(owner=owner, channel=channel, thread=thread, review=REVIEW_JOB, weekly=weekly_id(channel)))
            return [{k: row[k] for k in row.keys() if not k.startswith("last_") or row[k] is not None}
                    for row in rows]

    @staticmethod
    def _edit(db, job_id, revision, owner, channel, thread):
        # 通常の予定は登録済みの配信先、週報はチャンネルへの配信を照合する。
        if job_id == weekly_id(channel):
            thread = ""
        row = db.execute(
            "SELECT * FROM jobs WHERE id=? AND revision=? AND owner=? AND channel=? AND thread=?",
            (job_id, revision, owner, channel, thread),
        ).fetchone()
        if not row or job_id == REVIEW_JOB:
            raise ValueError("この予定は変更できません。最新の一覧を確認してください。")
        return dict(row)

    @staticmethod
    def _cancel_pending(db, job_id, revision, cancel_due_at):
        # 同じ回の準備が終わっても確認は有効。送信に入ったら途中で打ち切らない。
        pending = db.execute(f"""SELECT due_at, {_DELIVERY_STATUS} AS status FROM runs r
                              WHERE job_id=? AND revision=? AND {_PENDING}""",
                             (job_id, revision)).fetchone()
        if pending:
            if pending["status"] == "sending" or pending["due_at"] != cancel_due_at:
                raise PendingDelivery("今回の配信を確認してください。予定は変更していません。")
            # 準備中の処理は complete で終了するまで重複実行を防ぐ。
            if pending["status"] in ("waiting", "ready"):
                db.execute("UPDATE runs SET status='cancelled', result=NULL WHERE job_id=? AND revision=? AND due_at=?",
                           (job_id, revision, cancel_due_at))

    def save(self, *, owner, channel, thread, task, cron, timezone, lead_minutes=0, model, effort,
             scope, now, job_id=None, revision=None, notion="", cancel_due_at=None, restore_weekly=None):
        destination = channel if thread == "" and job_id == weekly_id(channel) else thread
        if not all(isinstance(v, str) and v.strip() for v in (owner, channel, destination, task, scope)):
            raise ValueError("予定の内容、依頼者、スレッド、作業場を確認してください。")
        due = next_time(cron, timezone, lead_minutes, now)
        with self._db(write=True) as db:
            if job_id is None and revision is None:
                if restore_weekly is not None:
                    # 同じ週報を複数のスレッドで提案しても、承認した最初の一件だけが有効。
                    if not db.execute("""UPDATE weekly SET deleted_revision=NULL
                                          WHERE owner=? AND channel=? AND scope=? AND deleted_revision=?""",
                                      (owner, channel, scope, restore_weekly)).rowcount:
                        raise ValueError("週報の設定が変わりました。最新の予定を確認してください。")
                    job_id, revision, thread = weekly_id(channel), restore_weekly + 1, ""
                else:
                    job_id, revision = uuid4().hex, 1
                db.execute("INSERT INTO jobs VALUES (?,?,1,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (job_id, revision, owner, channel, thread, task, cron, timezone, lead_minutes,
                            model, effort, scope, due, notion))
            else:
                previous = self._edit(db, job_id, revision, owner, channel, thread)
                if previous["scope"] != scope:
                    raise ValueError("作業場か権限が変わりました。改めて依頼してください。")
                if same_schedule(previous, dict(task=task, cron=cron, timezone=timezone, lead_minutes=lead_minutes,
                                                model=model, effort=effort, notion=notion)):
                    return previous
                self._cancel_pending(db, job_id, revision, cancel_due_at)
                db.execute("""UPDATE jobs SET revision=revision+1, task=?, cron=?, timezone=?,
                              lead_minutes=?, model=?, effort=?, scope=?, next_at=?, notion=? WHERE id=?""",
                           (task, cron, timezone, lead_minutes, model, effort, scope, due, notion, job_id))
            return dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def change(self, job_id, revision, owner, channel, thread, action, now, *, cancel_due_at=None):
        if action not in ("pause", "resume", "delete"):
            raise ValueError("予定の操作は休止、再開、削除から選んでください。")
        with self._db(write=True) as db:
            job = self._edit(db, job_id, revision, owner, channel, thread)
            if action == "resume" and job["active"]:
                raise ValueError("この予定はすでに稼働中です。")
            self._cancel_pending(db, job_id, revision, cancel_due_at)
            job.update(active=int(action == "resume"), revision=job["revision"] + 1)
            if action == "delete":
                db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
                if job_id == weekly_id(channel):
                    db.execute("""INSERT OR REPLACE INTO weekly(channel, owner, scope, registered, deleted_revision)
                                  VALUES (:channel, :owner, :scope, 1, :revision)""", job)
            else:
                if action == "resume":
                    job["next_at"] = next_time(job["cron"], job["timezone"], job["lead_minutes"], now)
                db.execute("UPDATE jobs SET active=:active, revision=:revision, next_at=:next_at WHERE id=:id", job)
            return job

    def claim(self, now):
        """準備を始める1件を予約する。停止中に複数回分がたまっていたら直近の1回だけを選ぶ。"""
        with self._db(write=True) as db:
            # 保留中の回はモデルをまだ呼んでいない。次の配信時刻も過ぎたら直近の回を選び直す。
            waiting = db.execute(_PENDING_RUNS + """
                AND status='waiting' AND json_extract(result,'$.retry_at')<=?
                ORDER BY due_at, run_id LIMIT 1""", (now,)).fetchone()
            if waiting:
                retry = waiting["next_at"] > now
                db.execute("UPDATE runs SET status=?, result=NULL WHERE run_id=?",
                           ("running" if retry else "skipped", waiting["run_id"]))
                if retry:
                    return dict(waiting)
            row = db.execute(f"""
                SELECT * FROM jobs WHERE active=1 AND next_at - lead_minutes*60 <= ?
                AND NOT EXISTS (SELECT 1 FROM runs WHERE job_id=jobs.id AND {_PENDING})
                ORDER BY next_at, id LIMIT 1
            """, (now,)).fetchone()
            if row is None:
                return None
            job = dict(row)
            # 準備時間が周期より長くても、次回予告した未来の配信を飛ばさない。
            schedule = _schedule(job["cron"], job["timezone"], max(now, job["next_at"]))
            job["next_at"] = schedule.get_next(float)
            due = schedule.get_prev(float)
            if due < now and job["next_at"] - job["lead_minutes"] * 60 <= now:
                due = job["next_at"]
                job["next_at"] = _schedule(job["cron"], job["timezone"], due).get_next(float)
            job.update(run_id=uuid4().hex, due_at=due, result=None)
            db.execute("UPDATE jobs SET next_at=:next_at WHERE id=:id", job)
            db.execute("INSERT INTO runs(run_id,job_id,revision,due_at,started_at,status) VALUES (?,?,?,?,?,'running')",
                       (job["run_id"], job["id"], job["revision"], job["due_at"], now))
            return job

    def current(self, run_id):
        with self._db() as db:
            return bool(db.execute(_ACTIVE_RUN, (run_id,)).fetchone())

    def complete(self, run_id, result, now, *, retry_start=False):
        """開始前の再確認時刻か、実行済みの配信本文を保存する。"""
        with self._db(write=True) as db:
            # 実行中の変更は準備終了まで待ち、古い結果を配信しない。
            if not db.execute(_ACTIVE_RUN, (run_id,)).fetchone():
                db.execute("UPDATE runs SET status='cancelled' WHERE run_id=? AND status='running'", (run_id,))
                return
            db.execute("UPDATE runs SET status=?, result=?, ready_at=? WHERE run_id=? AND status='running'",
                       ("waiting" if retry_start else "ready", result, None if retry_start else now, run_id))

    def take_ready(self, now):
        with self._db(write=True) as db:
            row = db.execute(_PENDING_RUNS + """
                AND status='ready' AND due_at<=:now
                AND coalesce(CASE WHEN json_valid(result) THEN json_extract(result,'$.retry_at') END, 0)<=:now
                ORDER BY due_at, run_id LIMIT 1""", {"now": now}).fetchone()
            if row is None:
                return None
            # 旧版の配信待ちにも未送信の印を付ける。すでに照合中の receipt は上書きしない。
            db.execute("""UPDATE runs SET status='sending', result=CASE WHEN json_valid(result)
                          THEN json_insert(result,'$.receipt',NULL) ELSE result END WHERE run_id=?""",
                       (row["run_id"],))
            return dict(row)

    def save_delivery(self, run_id, result, *, retry=False):
        """送信前に照合用の情報を確定する。配信中に変更された予定は待ち行列に戻さない。"""
        with self._db(write=True) as db:
            if not db.execute(_ACTIVE_RUN, (run_id,)).fetchone():
                db.execute("UPDATE runs SET status='cancelled', result=NULL WHERE run_id=? AND status='sending'",
                           (run_id,))
                return False
            return bool(db.execute("UPDATE runs SET result=?, status=? WHERE run_id=? AND status='sending'",
                                   (result, "ready" if retry else "sending", run_id)).rowcount)

    def finish(self, run_id, status):
        if not status or status in ("waiting", "running", "ready", "sending"):
            raise ValueError("終了状態を指定してください。")
        with self._db(write=True) as db:
            db.execute("""UPDATE runs SET status=:status,
                          result=CASE WHEN :status='unconfirmed' THEN result END
                          WHERE run_id=:id AND status IN ('running','sending')""", {"status": status, "id": run_id})

    def recover(self):
        """receipt が null なら未送信、文字列なら履歴を照合。旧版の送信中の記録は再送しない。"""
        with self._db(write=True) as db:
            db.execute("""UPDATE runs SET status='ready' WHERE status='sending'
                          AND CASE WHEN json_valid(result) THEN json_type(result,'$.receipt') END IN ('null','text')
                          AND run_id IN (SELECT r.run_id """ + _CURRENT + ")")
            db.execute("UPDATE runs SET status='interrupted', result=NULL WHERE status IN ('running','sending')")
