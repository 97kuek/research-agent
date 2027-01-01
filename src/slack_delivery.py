"""保存した Slack の報告を1投稿ずつ届ける。送信結果が不明なときは履歴だけを照合する。"""

import logging
import secrets
import socket
import time

from slack_sdk.errors import SlackApiError

from . import memory, reply_records, slack_reader
from .slack_blocks import context_line, posted_ts, without_retries

log = logging.getLogger(__name__)


class ReceiptPending(Exception):
    """Slack の履歴にまだ投稿を確認できない。"""


def slack_configuration_error(error):
    return error.response.get("error") in {
        "not_authed", "invalid_auth", "token_revoked", "token_expired", "account_inactive",
        "missing_scope", "not_allowed_token_type", "app_not_installed", "socket_mode_disabled",
    }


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


def post_chunks(client, channel, thread_ts, text, last_blocks=(), *, metadata=None, footer=None, personal=False):
    """長い文は分けて投稿し、投稿したメッセージの ts をすべて返す。thread_ts が None ならチャンネルに投稿する。

    last_blocks は最後のメッセージに足すブロック（ボタンなど）。
    """
    from .config import SLACK_CHUNK

    client = without_retries(client)
    posted = []

    def record(response):
        ts = posted_ts(response, channel)
        if personal:
            memory.exclude(channel, ts)
        posted.append(ts)

    if metadata and len(text) > SLACK_CHUNK:
        raise ValueError("送信を照合する投稿は1件ずつ渡してください。")
    destination = {"channel": channel, "thread_ts": thread_ts}
    if metadata:
        destination["metadata"] = metadata
    elif personal:
        destination["metadata"] = {"event_type": slack_reader.EXCLUDED_EVENT,
                                   "event_payload": {"receipt": secrets.token_hex(16)}}
    while True:
        size = slack_reader.chunk_size(text, SLACK_CHUNK)
        chunk, text = text[:size], text[size:]
        blocks = [{"type": "markdown", "text": chunk}]
        last = not text
        if last:
            blocks.extend(last_blocks)
            if footer:
                blocks.append(context_line(footer))
        try:
            res = client.chat_postMessage(**destination, text=chunk, blocks=blocks)
        except SlackApiError as exc:
            # Slack がブロックを拒否したときだけ本文を再送する。承認ボタンは別の投稿に残す。
            if exc.response.get("error") not in {"invalid_blocks", "invalid_blocks_format"}:
                raise
            fallback = f"{chunk}\n\n{footer}" if last and footer else chunk
            res = client.chat_postMessage(**destination, text=fallback)
            if last_blocks and last:
                record(res)
                res = client.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                               text="直前のコマンドを確認してください。", blocks=list(last_blocks))
        record(res)
        if last:
            return posted


def post_reply(client, channel, thread_ts, text, *, reply_id=None, metadata=None, footer=None, personal=False):
    """最後の投稿と実行記録を結び付ける。通知には reply_id を渡さない。"""
    try:
        ts = post_chunks(client, channel, thread_ts, text, metadata=metadata, footer=footer, personal=personal)[-1]
    except Exception:
        if reply_id:
            log.warning("reply unconfirmed reply_id=%s", reply_id)
        raise
    if reply_id:
        recorded = reply_records.register(channel, thread_ts, ts, reply_id)
        log.info("reply sent reply_id=%s recorded=%s", reply_id, recorded)
    return ts


def upload_outbox(client, channel, thread_ts, outbox, *, can_share=None):
    """対話も定期実行も、送信を確認できない資料は保留し、次の返信に混ぜない。"""
    from . import workspace
    from .config import MAX_ATTACHMENT_BYTES, MAX_UPLOADS

    def allowed():
        try:
            return can_share is None or can_share()
        except Exception as exc:
            log.warning("attachment destination unconfirmed (%s)", type(exc).__name__)
            return False

    try:
        files = workspace.unsent(outbox)
    except (OSError, ValueError):
        log.exception("failed to list attachments")
        workspace.hold(outbox)
        return
    client = without_retries(client)
    notices = []
    blocked = False
    for index, path in enumerate(files):
        sent = False
        try:
            if blocked or index >= MAX_UPLOADS:
                continue
            if path.stat().st_size > MAX_ATTACHMENT_BYTES:
                notices.append(f"{path.name} は容量の上限を超えたため添付しませんでした。")
            elif not allowed():
                blocked = True
            else:
                response = client.files_upload_v2(channel=channel, thread_ts=thread_ts, file=str(path),
                                                  filename=path.name, title=path.name)
                sent = response.get("ok") is True
                if not sent:
                    notices.append(f"{path.name} の添付を確認できませんでした。")
        except Exception:
            log.exception("failed to upload %s", path)
            notices.append(f"{path.name} の添付を確認できませんでした。")
        finally:
            try:
                workspace.archive(path, sent=sent)
            except (OSError, ValueError):
                log.exception("failed to archive %s", path)
                notices.append(f"{path.name} の送信状態を記録できませんでした。")
    if extra := files[MAX_UPLOADS:]:
        names = "、".join(path.name for path in extra[:3])
        rest = f" ほか{len(extra) - 3}件" if len(extra) > 3 else ""
        notices.append(f"添付上限（{MAX_UPLOADS}件）を超えたため保留しました。{names}{rest}")
    if notices and not blocked and allowed():
        # 補足通知の通信エラーで、配信済みの本文を「送信結果不明」に戻さない。
        try:
            post_reply(client, channel, thread_ts, "\n".join(notices))
        except Exception:
            log.exception("failed to post attachment notice")


def send_chunk(client, channel, thread, report, save):
    """1件確認ごとに残りの本文を保存する。最後まで届いたら True を返す。"""
    # モデル用ツールも送信失敗の判定を使う。Bot の設定は実際の配信時だけ読み込む。
    from . import config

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
        # 旧版の送信済み投稿は当時の種別で照合する。
        if memory.personal_request(report.get("memory")):
            report["receipt_type"] = slack_reader.EXCLUDED_EVENT
        report["chunk_size"] = len(chunk)
        save()
    metadata = {"event_type": report.get("receipt_type", "research_agent_report"),
                "event_payload": {"receipt": report["receipt"]}}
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
    if memory.personal_request(report.get("memory")):
        # 送信後に中断し、受領確認で初めて ts が分かった場合も同じ投稿を除外する。
        memory.exclude(channel, ts)
    report.setdefault("first_ts", ts)
    if not rest:
        return True
    report["text"] = rest
    del report["receipt"]
    report.pop("chunk_size", None)
    report.pop("checks", None)
    save()
    return False
