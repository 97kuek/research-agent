"""Slack の返信を実行記録に結び付ける。"""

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
        """)
        # 既存の評価を保ち、以前の回答に ID を推測で割り当てない。
        if "reply_id" not in {row[1] for row in db.execute("PRAGMA table_info(replies)")}:
            db.execute("ALTER TABLE replies ADD COLUMN reply_id TEXT")
        yield db


def register(channel, thread, ts, reply_id=None, *, updated_card=False):
    """本文は残さず、返信または確認カードの現在の内容と実行記録を対応付ける。"""
    try:
        with _db() as db:
            # 同じ投稿に対する配信確認は既存の対応を維持し、カードの修正だけを差し替える。
            if updated_card and reply_id is None:
                return db.execute("DELETE FROM replies WHERE channel=? AND thread_ts=? AND message_ts=?",
                                  (channel, thread, ts)).rowcount == 1
            return db.execute(
                """INSERT INTO replies (channel, thread_ts, message_ts, reply_id) VALUES (?, ?, ?, ?)
                   ON CONFLICT(channel, message_ts) DO UPDATE SET reply_id=excluded.reply_id
                   WHERE ? AND replies.thread_ts=excluded.thread_ts""",
                (channel, thread or ts, ts, reply_id, updated_card),
            ).rowcount == 1
    except (OSError, sqlite3.Error):
        # 返信は既に届いている。記録の失敗で配信や実験をやり直さない。
        log.exception("could not save reply")
        return False
