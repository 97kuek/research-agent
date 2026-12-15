"""Slack への投稿・リアクション・ファイルの添付。リアクションや添付が失敗しても、依頼の処理は止めない。"""

import logging
from collections.abc import Callable, Sequence
from pathlib import Path

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from ...application.usage import RunUsage
from ..settings.config import MAX_ATTACHMENT_BYTES, MAX_UPLOADS, SLACK_CHUNK
from ..storage import workspace

log = logging.getLogger(__name__)


def post(client: WebClient, channel: str, thread_ts: str | None, text: str, blocks: Sequence[dict] = (), *, footer: str = "") -> list[str]:
    """長い文は分けて投稿し、投稿したメッセージの ts をすべて返す。thread_ts が None ならチャンネルに投稿する。

    blocks は最後のメッセージに足すブロック（ボタンなど）。
    """
    posted = []
    # Slack が閲覧者ごとにチャンネル名を解決するリンクは mrkdwn で渡す。
    links = "<#" in text
    limit = min(SLACK_CHUNK, 3000) if links else SLACK_CHUNK
    chunks = [text[i : i + limit] for i in range(0, len(text), limit)] or [""]
    for index, chunk in enumerate(chunks):
        last = index == len(chunks) - 1
        extra = list(blocks) if last else []
        fallback = chunk
        if last and footer:
            extra.append({"type": "context", "elements": [{"type": "plain_text", "text": footer}]})
            fallback = f"{chunk}\n\n{footer}"
        try:
            # markdown ブロックなら、モデルの Markdown をそのまま表示できる
            body = {"type": "section", "text": {"type": "mrkdwn", "text": chunk}} if links else {"type": "markdown", "text": chunk}
            res = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=fallback, blocks=[body, *extra])
        except SlackApiError as error:
            # 応答が途切れた投稿は既に届いた可能性がある。承認ボタンなども本文だけにはできない。
            if error.response.get("error") not in {"invalid_blocks", "invalid_blocks_format"} or (last and blocks):
                raise
            log.warning("Slack rejected the reply blocks, sending plain text")
            res = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=fallback)
        posted.append(res["ts"])
    return posted


def _count(number: int) -> str:
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 1000:
        return f"{number / 1000:.1f}K"
    return str(number)


def usage_footer(seconds: int, runs: Sequence[RunUsage]) -> str:
    minutes, seconds = divmod(seconds, 60)
    lines = []
    for run in runs:
        label = f"{run.model} ({run.effort})" if run.effort else run.model
        if tokens := run.tokens:
            total = tokens.input + tokens.output + tokens.cache
            label += f" / {_count(total)} tokens"
        lines.append(label)
    return f"{minutes}m {seconds:02d}s / " + "\n".join(lines)


def reply(client: WebClient, channel: str, thread_ts: str | None, text: str, *, footer: str = "", blocks: Sequence[dict] = ()) -> None:
    post(client, channel, thread_ts, text, blocks, footer=footer)


def react(method: Callable[..., object], channel: str, timestamp: str | None, name: str, ignored_error: str) -> None:
    """method は client.reactions_add か reactions_remove。ignored_error は想定どおりの失敗（付け済み・外し済み）。"""
    if not timestamp:
        return
    try:
        method(channel=channel, timestamp=timestamp, name=name)
    except SlackApiError as e:
        if (error := e.response.get("error")) != ignored_error:
            log.warning("Slack reaction %s failed in %s:%s: %s", name, channel, timestamp, error)
    except Exception as e:
        log.warning("Slack reaction %s failed in %s:%s: %s", name, channel, timestamp, type(e).__name__)


def permalink(client: WebClient, channel: str, ts: str) -> str:
    try:
        return client.chat_getPermalink(channel=channel, message_ts=ts)["permalink"]
    except Exception:
        log.warning("could not get permalink for %s:%s", channel, ts)
        return ""


def upload_outbox(client: WebClient, channel: str, thread_ts: str, outbox: Path) -> None:
    """モデルが outbox に置いたファイルをスレッドに添付し、sent/ に移す。"""
    files = workspace.unsent(outbox)
    for path in files[:MAX_UPLOADS]:
        try:
            size = path.stat().st_size
            if size > MAX_ATTACHMENT_BYTES:
                reply(client, channel, thread_ts, f"{path.name} は {size / 1e6:.0f} MB あるので添付しませんでした。")
            else:
                client.files_upload_v2(channel=channel, thread_ts=thread_ts, file=str(path), filename=path.name, title=path.name)
            workspace.mark_sent(path)
        except Exception:
            log.exception("failed to upload %s", path)
    if len(files) > MAX_UPLOADS:
        reply(client, channel, thread_ts, f"添付は 1 回 {MAX_UPLOADS} 件までなので、残り {len(files) - MAX_UPLOADS} 件は次の返信で送ります。")
