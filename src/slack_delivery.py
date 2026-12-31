"""保存した Slack の報告を1投稿ずつ届ける。送信結果が不明なときは履歴だけを照合する。"""

import logging
import secrets
import socket
import time
from copy import copy

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from . import slack_reader

log = logging.getLogger(__name__)


class ReceiptPending(Exception):
    """Slack の履歴にまだ投稿を確認できない。"""


def without_retries(client):
    # SDK が受領の確認前に同じ投稿を再送しないようにする。
    if isinstance(client, WebClient):
        client = copy(client)
        client.retry_handlers = []
    return client


def defer(state, exc, *, now=None):
    """長い障害中は15分に1回まで間隔を広げる。"""
    attempts = state.get("retries", 0)
    delay = (30, 120, 480, 900)[min(attempts, 3)]
    if isinstance(exc, SlackApiError):
        headers = getattr(exc.response, "headers", {}) or {}
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
        if str(retry_after).isdigit():
            delay = max(delay, int(retry_after))
    state.update(retries=attempts + 1, retry_at=(time.time() if now is None else now) + delay)


def not_sent(exc):
    """接続前の失敗や Slack の送信制限だけ、履歴を照合せず再送できる。"""
    if isinstance(getattr(exc, "reason", exc), (socket.gaierror, ConnectionRefusedError)):
        return True
    return isinstance(exc, SlackApiError) and (
        getattr(exc.response, "status_code", None) == 429 or exc.response.get("error") in ("ratelimited", "rate_limited")
    )


def temporary(exc):
    """照会の一時障害を、退室や権限の変更と区別する。"""
    if isinstance(exc, (PermissionError, FileNotFoundError, NotADirectoryError)):
        return False
    return isinstance(exc, (OSError, ReceiptPending)) or not_sent(exc) or (
        isinstance(exc, SlackApiError) and (getattr(exc.response, "status_code", 0) or 0) >= 500
    )


def send_chunk(client, channel, thread, report, post_reply, save):
    """1件確認ごとに残りの本文を保存する。最後まで届いたら True を返す。"""
    # モデル用ツールも送信失敗の判定を使う。Bot の設定は実際の配信時だけ読み込む。
    from . import config, reply_records

    # 新しい親投稿から始めた報告は、再開時もその投稿に続きをつなげる。
    if thread is None:
        thread = report.get("first_ts")
    check = bool(report.get("receipt"))
    # 中断前の投稿を履歴と照合するときは、当時送った文字数だけを消費する。
    size = (report.get("chunk_size", config.SLACK_CHUNK) if check
            else slack_reader.chunk_size(report["text"], config.SLACK_CHUNK))
    chunk, rest = report["text"][:size], report["text"][size:]
    if not check:
        report["receipt"] = secrets.token_hex(16)
        report["chunk_size"] = len(chunk)
        save()
    metadata = {"event_type": "research_agent_report", "event_payload": {"receipt": report["receipt"]}}
    ts = None
    if not check:
        final = {} if rest else {k: report[k] for k in ("reply_id", "footer") if k in report}
        try:
            ts = post_reply(client, channel, thread, chunk, metadata=metadata, **final)
        except Exception as exc:
            if not_sent(exc):
                del report["receipt"]
                raise
    if not ts:
        message = slack_reader.report_message(client, channel, thread, metadata)
        if message is None:
            if report.get("checks", 0) >= 3:
                raise ValueError("Slack の受領を確認できません。")
            report["checks"] = report.get("checks", 0) + 1
            raise ReceiptPending()
        ts = message["ts"]
        if not rest and report.get("reply_id"):
            reply_records.register(channel, thread, ts, report.get("reply_id"))
        log.info("reply confirmed reply_id=%s", report.get("reply_id"))
    report.setdefault("first_ts", ts)
    if not rest:
        return True
    report["text"] = rest
    del report["receipt"]
    report.pop("chunk_size", None)
    report.pop("checks", None)
    save()
    return False
