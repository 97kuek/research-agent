"""実行先の変更やセッションの更新時に、Slack のやりとりを引き継ぐ。

2 つの CLI はセッションを共有できないので、切り替えた先がまだ見ていない Slack のやりとりを依頼に添える。
実行先の変更では前回応答からの差分、セッションの更新では直近の会話を渡す。
作業場と outbox は実行先によらず同じなので、もう一方が作ったファイルはそのまま読める。
渡すのは assistant の投稿と、許可した利用者の投稿だけ。長すぎるときは新しい方を残す。
"""

import logging
from decimal import Decimal
from functools import lru_cache

from slack_sdk import WebClient

from ...application.request import Request
from ..settings import prompts
from ..settings.config import ALLOWED_USER_IDS, THREAD_HISTORY_MAX_LEN
from .messages import read_thread_messages, strip_user_mentions

log = logging.getLogger(__name__)

HEADING = prompts.workflow["handoff"]
OMITTED = "\n（途中省略。制約は作業場の原文と照合）\n"


@lru_cache(maxsize=1)
def identity(client: WebClient) -> tuple[str, str | None]:
    auth = client.auth_test()
    return auth["user_id"], auth.get("bot_id")


def transcript(client: WebClient, request: Request, since: str | None = None) -> str:
    """引き継ぎと予定の照合で同じ範囲の履歴を使う。差分だけでは足りないときは投稿一覧から組み直す。"""
    if request.history and request.history_since == since:
        return request.history
    body = conversation(client, request.channel, request.thread_ts, since, request.ts)
    if not body:
        return ""
    request.history = f"{HEADING}\n\n{body}"
    request.history_since = since
    return request.history


def conversation(client: WebClient, channel: str, thread_ts: str, after_ts: str | None, before_ts: str) -> str:
    """スレッドのやりとりを「利用者: / assistant:」の行にする。fb の文脈にも使う。読めなければ空。"""
    try:
        messages = read_thread_messages(client, channel, thread_ts, after_ts, before_ts)
    except Exception as error:
        log.warning("could not read %s:%s for the handoff (%s)", channel, thread_ts, type(error).__name__)
        return ""
    bot_id = None
    if any(m.get("bot_id") for m in messages):
        try:
            _, bot_id = identity(client)
        except Exception as error:
            log.warning("could not identify assistant for handoff (%s)", type(error).__name__)
    lines = []
    users = []
    length = 0
    for m in messages:
        ts = Decimal(m.get("ts", "0"))
        if (after_ts and ts <= Decimal(after_ts)) or ts >= Decimal(before_ts):
            continue
        if m.get("bot_id"):
            if m["bot_id"] != bot_id:
                continue
            speaker = "assistant"
        elif m.get("user") in ALLOWED_USER_IDS:
            speaker = "利用者"
        else:
            continue
        text = strip_user_mentions(m.get("text", ""))
        names = [f.get("name") or "file" for f in m.get("files") or []]
        if names:
            text = "\n".join([text, *(f"添付: {name}" for name in names)]).strip()
        if text:
            lines.append(f"{speaker}: {text}")
            if not m.get("bot_id"):
                users.append((length, lines[-1]))
            length += len(lines[-1]) + 1
    body = "\n".join(lines)
    if len(body) > THREAD_HISTORY_MAX_LEN:
        # 長い出力で利用者の条件が押し出された場合も、許可済みの投稿から補う。
        size = THREAD_HISTORY_MAX_LEN - len(OMITTED)
        cut = len(body) - size * 3 // 4
        missing = "\n".join(line[:cut-start] for start, line in users if start < cut)
        edge = (size // 4 - len(OMITTED)) // 2
        prefix = missing if len(missing) <= size // 4 else missing[:edge] + OMITTED + missing[-edge:]
        body = prefix + OMITTED + body[cut:] if prefix else OMITTED + body[-size:]
    return body
