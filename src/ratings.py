"""Slack の返信を実行記録に結び付ける。旧ボタンの評価は集計用に保持する。"""

import logging
import sqlite3
from contextlib import closing, contextmanager

from . import threadstate

log = logging.getLogger(__name__)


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
