"""Slack の最終回答ごとに、人が選んだ最新の評価だけを保存する。本文は保存しない。"""

import logging
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass

from slack_sdk.models.blocks import SectionBlock

from . import threadstate

log = logging.getLogger(__name__)
ACTION = "rate_reply"
ACTION_PATTERN = re.compile(rf"^{ACTION}(?:_up|_down)?$")


def buttons():
    def button(text, value, label):
        return {"text": {"type": "plain_text", "text": text}, "value": value, "accessibility_label": label}

    return {"type": "context_actions", "elements": [{
        "type": "feedback_buttons", "action_id": ACTION,
        "positive_button": button("👍", "up", "この回答は役に立った"),
        "negative_button": button("👎", "down", "この回答は役に立たなかった"),
    }]}


def plain_blocks(text):
    """Markdown や評価専用ブロックを使えないときも、同じ投稿の末尾で評価できるようにする。"""
    size = SectionBlock.text_max_length
    blocks = [{"type": "section", "text": {"type": "plain_text", "text": text[i:i + size]}}
              for i in range(0, len(text), size)]
    # 通常のボタンは同じ actions 内で action_id が重複しないようにする。
    blocks.append({"type": "actions", "elements": [
        {"type": "button", "text": {"type": "plain_text", "text": label},
         "action_id": f"{ACTION}_{value}", "value": value}
        for value, label in (("up", "👍"), ("down", "👎"))
    ]})
    return blocks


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


def _write(sql, params):
    try:
        with _db() as db:
            return db.execute(sql, params).rowcount == 1
    except (OSError, sqlite3.Error):
        # 返信は既に届いている。記録の失敗で配信や実験をやり直さない。
        log.exception("could not save reply rating")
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
    """分析した操作の時刻を記録する。分析中の押し直しは次回に残す。"""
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


def register(channel, thread, ts, reply_id=None):
    """送信先を確認し、評価ボタンを付けた最後の投稿だけを登録する。"""
    return _write("INSERT OR IGNORE INTO replies (channel, thread_ts, message_ts, reply_id) VALUES (?, ?, ?, ?)",
                  (channel, thread or ts, ts, reply_id))


def record(body, bot_id, allowed_users):
    message = body.get("message") or {}
    container = body.get("container") or {}
    user = (body.get("user") or {}).get("id")
    channel = (body.get("channel") or {}).get("id")
    ts = message.get("ts")
    actions = body.get("actions") or []
    if (body.get("type") != "block_actions" or len(actions) != 1 or user not in allowed_users
            or not channel or not ts or not bot_id or message.get("bot_id") != bot_id
            or container.get("channel_id") != channel or container.get("message_ts") != ts):
        return
    action = actions[0]
    value = action.get("value")
    stamp = re.fullmatch(r"([0-9]{1,12})\.([0-9]{1,6})", str(action.get("action_ts")))
    if value not in ("up", "down") or action.get("action_id") not in (ACTION, f"{ACTION}_{value}") or not stamp:
        return
    # 取り消し後も操作時刻を残し、再送や遅れて届いた古い選択で票が復活するのを防ぐ。
    micros = int(stamp[1]) * 1_000_000 + int(stamp[2].ljust(6, "0"))
    _write("""
        INSERT INTO ratings (channel, message_ts, user_id, value, action_ts)
        SELECT channel, message_ts, ?, ?, ? FROM replies WHERE channel=? AND thread_ts=? AND message_ts=?
        ON CONFLICT(channel, message_ts, user_id) DO UPDATE
        SET value=CASE WHEN ratings.value=excluded.value THEN NULL ELSE excluded.value END,
            action_ts=excluded.action_ts, reviewed_ts=NULL
        WHERE excluded.action_ts > ratings.action_ts
    """, (user, value, micros, channel, message.get("thread_ts") or ts, ts))
