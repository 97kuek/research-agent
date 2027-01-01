"""Slack の返信を実行記録に結び付ける。"""

import logging
import sqlite3
from contextlib import closing, contextmanager

_FILENAME = "ratings.sqlite3"  # 過去の投稿との対応を保つため、保存先は変えない。

log = logging.getLogger(__name__)


@contextmanager
def _db():
    from . import threadstate  # 読み取り専用の集計では Bot の設定を読み込まない。

    path = threadstate.THREADS_FILE.with_name(_FILENAME)
    if not path.exists():
        path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("PRAGMA user_version").fetchone()[0]:
            db.execute("""CREATE TABLE IF NOT EXISTS replies (
                channel TEXT, thread_ts TEXT, message_ts TEXT, reply_id TEXT, PRIMARY KEY (channel, message_ts))""")
            # 以前の回答に ID を推測で割り当てない。
            if "reply_id" not in {row[1] for row in db.execute("PRAGMA table_info(replies)")}:
                db.execute("ALTER TABLE replies ADD COLUMN reply_id TEXT")
            db.execute("PRAGMA user_version=1")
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


def _rows(runtime, sql, params=()):
    """集計時は DB が存在しなくても新規作成しない。"""
    uri = (runtime / _FILENAME).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        yield from db.execute(sql, params)


def posted_ids(runtime):
    if not (runtime / _FILENAME).exists():
        return set(), "返信記録なし"
    try:
        return {row[0] for row in _rows(runtime, "SELECT reply_id FROM replies WHERE reply_id <> ''")}, ""
    except sqlite3.Error:
        return set(), "返信記録を読み取れませんでした"


def channels(runtime):
    """旧記録は回答 ID に対応する投稿先が一意のときだけ集計できる。"""
    try:
        return dict(_rows(runtime, """
            SELECT reply_id, MIN(channel) FROM replies WHERE reply_id <> '' GROUP BY reply_id
            HAVING MIN(channel) = MAX(channel) AND COUNT(channel) = COUNT(*)
        """))
    except sqlite3.Error:
        return {}


def posts(runtime, channel, thread=None):
    """複数の投稿に結び付いた実行の明細は公開しない。"""
    return _rows(runtime, """
        WITH posted AS (
            SELECT channel, thread_ts, message_ts, reply_id, COUNT(*) OVER (PARTITION BY reply_id) AS n
            FROM replies
        )
        SELECT thread_ts, message_ts, CASE WHEN n = 1 THEN reply_id END FROM posted
        WHERE channel = ? AND (? IS NULL OR thread_ts = ?)
    """, (channel, thread, thread))
