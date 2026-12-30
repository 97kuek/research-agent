"""Slack の返信を実行記録に結び付け、過去の未分析の評価を棚卸しに渡す。"""

import logging
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass

from . import threadstate

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Rating:
    channel: str
    thread_ts: str
    message_ts: str
    user_id: str
    value: str
    action_ts: int


@contextmanager
def _db():
    path = threadstate.THREADS_FILE.with_name("ratings.sqlite3")
    if not path.exists():
        path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS replies (
                channel TEXT, thread_ts TEXT, message_ts TEXT, reply_id TEXT, PRIMARY KEY (channel, message_ts));
            CREATE TABLE IF NOT EXISTS ratings (
                channel TEXT, message_ts TEXT, user_id TEXT, value TEXT, action_ts INTEGER, reviewed_ts INTEGER,
                PRIMARY KEY (channel, message_ts, user_id));
        """)
        # 既存の評価を保ち、以前の回答に ID を推測で割り当てない。
        if "reply_id" not in {row[1] for row in db.execute("PRAGMA table_info(replies)")}:
            db.execute("ALTER TABLE replies ADD COLUMN reply_id TEXT")
        if "reviewed_ts" not in {row[1] for row in db.execute("PRAGMA table_info(ratings)")}:
            db.execute("ALTER TABLE ratings ADD COLUMN reviewed_ts INTEGER")
        yield db


def register(channel, thread, ts, reply_id=None):
    """本文を保存せず、回答の最後の投稿と実行記録の ID を照合できるようにする。"""
    try:
        with _db() as db:
            return db.execute(
                "INSERT OR IGNORE INTO replies (channel, thread_ts, message_ts, reply_id) VALUES (?, ?, ?, ?)",
                (channel, thread or ts, ts, reply_id),
            ).rowcount == 1
    except (OSError, sqlite3.Error):
        # 返信は既に届いている。記録の失敗で配信や実験をやり直さない。
        log.exception("could not save reply")
        return False


def pending() -> list[Rating]:
    """未分析で取り消されていない評価を、操作の古い順に返す。"""
    with _db() as db:
        return [Rating(*row) for row in db.execute("""
            SELECT channel, thread_ts, message_ts, user_id, value, action_ts
            FROM ratings JOIN replies USING (channel, message_ts)
            WHERE value IN ('up','down') AND reviewed_ts IS NULL
            ORDER BY action_ts, channel, message_ts, user_id
        """)]


def mark_reviewed(votes, *, require_all=False) -> int:
    """対象の評価だけを分析済みにする。"""
    with _db() as db:
        count = db.executemany("""
            UPDATE ratings SET reviewed_ts=action_ts
            WHERE channel=? AND message_ts=? AND user_id=? AND value=? AND action_ts=? AND reviewed_ts IS NULL
        """, ((v.channel, v.message_ts, v.user_id, v.value, v.action_ts) for v in votes)).rowcount
        if require_all and count != len(votes):
            # 一つの案にまとめた評価が変わったら、残った票を次回改めて分析する。
            db.rollback()
            return 0
        return count


def retry_review(votes):
    """未送信が確実な場合だけ、同じ操作時刻の評価を次回に戻す。"""
    with _db() as db:
        db.executemany("""
            UPDATE ratings SET reviewed_ts=NULL
            WHERE channel=? AND message_ts=? AND user_id=? AND reviewed_ts=? AND reviewed_ts=action_ts
        """, ((v.channel, v.message_ts, v.user_id, v.action_ts) for v in votes))
