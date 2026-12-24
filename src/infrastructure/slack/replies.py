"""Slack への投稿・リアクション・ファイルの添付。リアクションや添付が失敗しても、依頼の処理は止めない。"""

import logging
from collections.abc import Sequence
from pathlib import Path

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from ...application.usage import RunUsage
from ..settings.config import MAX_ATTACHMENT_BYTES, MAX_UPLOADS, SLACK_CHUNK
from ..storage import experiments, manifests, sessions, workspace
from . import channels
from .messages import strip_user_mentions, unwrap_local_links

log = logging.getLogger(__name__)


def report_profile(client, key, channel, thread_ts, user, *, hold=True):
    """実験開始時の依頼者・監視先と、現在の許可・作業場を照合する。"""
    record = experiments.pending().get(key, {})
    try:
        profile = channels.current_profile(client, channel, user)
        folder = Path(record.get("folder", ""))
        outbox = workspace.outbox_dir(profile.work_dir, thread_ts)
        if (not manifests.ID.fullmatch(key) or key != f"{channel}:{thread_ts}:{folder.name}"
                or (record.get("channel"), record.get("thread_ts"), record.get("user")) != (channel, thread_ts, user)
                or folder != outbox / experiments.DIRECTORY / channel / folder.name
                or folder.resolve() != folder):
            raise PermissionError
        return profile
    except PermissionError:
        # Slack への問い合わせ自体の一時障害は、次の監視で再確認する。
        if hold and record:
            experiments.delivery(key, "held")
        raise


def deliver_report(client, key: str) -> None:
    """初回も復旧時も保存済みの報告を同じ経路で送る。"""
    record = experiments.pending()[key]
    channel, thread_ts, user = record["channel"], record["thread_ts"], record["user"]
    report = record["report"]
    profile = report_profile(client, key, channel, thread_ts, user)
    reply(client, channel, thread_ts, report["text"], footer=report["footer"], blocks=report.get("blocks", ()), report_key=key)
    outbox = workspace.report_dir(workspace.outbox_dir(profile.work_dir, thread_ts), key)
    if workspace.unsent(outbox):
        report_profile(client, key, channel, thread_ts, user)
        upload_outbox(client, channel, thread_ts, outbox, report_key=key)


def _report_mention(record: dict, channel: str, thread_ts: str | None) -> str:
    """監視で確認した実行時間だけを使い、依頼者と送信先を監視記録と照合する。"""
    started, finished = record.get("started"), record.get("finished")
    user = record.get("user")
    if (thread_ts and (record.get("channel"), record.get("thread_ts")) == (channel, thread_ts)
            and record.get("status") in ("completed", "failed") and channels.authorized(channel, user)
            and type(started) is int and started > 0 and type(finished) in (int, float) and finished - started >= 600):
        return f"<@{user}>"
    return ""


def post(client: WebClient, channel: str, thread_ts: str | None, text: str, blocks: Sequence[dict] = (), *, footer: str = "", report_key: str | None = None) -> list[str]:
    """長い文は分けて投稿し、投稿したメッセージの ts をすべて返す。thread_ts が None ならチャンネルに投稿する。

    blocks は最後のメッセージに足すブロック（ボタンなど）。
    """
    posted = []
    mention = ""
    if report_key:
        text = strip_user_mentions(text)
        mention = _report_mention(experiments.delivery(report_key, "unknown"), channel, thread_ts)
    text = unwrap_local_links(text)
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
            parts = [body, *extra]
            if not index and mention:
                parts.insert(0, {"type": "section", "text": {"type": "mrkdwn", "text": mention}})
                fallback = f"{mention}\n{fallback}"
            res = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=fallback, blocks=parts)
        except SlackApiError as error:
            # 応答が途切れた投稿は既に届いた可能性がある。承認ボタンなども本文だけにはできない。
            if error.response.get("error") not in {"invalid_blocks", "invalid_blocks_format"}:
                raise
            if any(block["type"] == "data_visualization" for block in extra):
                # グラフを使えない場合も、集計と内訳を開くボタンを残す。
                res = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=fallback,
                                              blocks=[block for block in parts if block["type"] != "data_visualization"])
            elif last and blocks:
                raise
            else:
                log.warning("Slack rejected the reply blocks, sending plain text")
                res = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=fallback)
        posted.append(res["ts"])
        if report_key:
            experiments.delivery(report_key, "attachments" if last else "partial", mentioned=bool(mention))
    if report_key and thread_ts:
        try:
            sessions.mark_report(sessions.thread_key(channel, thread_ts), posted[-1])
        except (OSError, ValueError):
            # 本文の配信は確定済み。引き継ぎの失敗で添付を止めない。
            log.warning("could not record report timestamp")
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


def reply(client: WebClient, channel: str, thread_ts: str | None, text: str, *, footer: str = "", blocks: Sequence[dict] = (),
          report_key: str | None = None) -> None:
    post(client, channel, thread_ts, text, blocks, footer=footer, report_key=report_key)


def experiment_reaction(client: WebClient, key: str, record: dict) -> None:
    """実験の状態が変わったときだけ、親投稿の Bot 自身の印を入れ替える。"""
    names = {"running": "eyes", "completed": "white_check_mark", "failed": "warning"}
    if record["status"] == "pending":
        return
    channel, thread = record["channel"], record["thread_ts"]
    report_profile(client, key, channel, thread, record["user"], hold=False)
    name = names.get(record["status"])
    for emoji in names.values():
        method = client.reactions_add if emoji == name else client.reactions_remove
        try:
            method(channel=channel, timestamp=thread, name=emoji)
        except SlackApiError as error:
            if error.response.get("error") not in ("already_reacted", "no_reaction"):
                raise


def permalink(client: WebClient, channel: str, ts: str) -> str:
    try:
        return client.chat_getPermalink(channel=channel, message_ts=ts)["permalink"]
    except Exception:
        log.warning("could not get permalink for %s:%s", channel, ts)
        return ""


def upload_outbox(client: WebClient, channel: str, thread_ts: str, outbox: Path, *, report_key: str | None = None) -> None:
    """未送信・結果不明を区別し、送信途中で落ちても自動で同じファイルを再送しない。"""
    files = workspace.unsent(outbox)
    sent = rejected = unknown = 0
    images = []
    for path in files[:MAX_UPLOADS]:
        if path.stat().st_size > MAX_ATTACHMENT_BYTES:
            workspace.hold(path, "unsent")
            rejected += 1
            continue
        held = workspace.hold(path, "unknown")
        try:
            uploaded = client.files_upload_v2(channel=channel, thread_ts=thread_ts, file=str(held), filename=path.name, title=path.name)
        except SlackApiError as error:
            if getattr(error.response, "status_code", 0) >= 500:
                unknown += 1
                continue
            workspace.finish_upload(held, outbox, "unsent")
            rejected += 1
        except Exception as error:
            log.warning("attachment delivery unconfirmed (%s)", type(error).__name__)
            unknown += 1
        else:
            workspace.finish_upload(held, outbox, "sent")
            sent += 1
            if report_key and path.suffix.lower() == ".png":
                info = uploaded.get("file") if uploaded else None
                images.append(info.get("id", "") if isinstance(info, dict) else "")
    if sent == len(files):
        if report_key and images:
            # 複数の図があれば、添付順から主図を推測しない。
            experiments.delivery(report_key, "attachments", png=True, figure=images[0] if len(images) == 1 else "")
        return
    if report_key:
        experiments.delivery(report_key, "partial")
    lines = [f"添付 {len(files)} 件のうち、{sent} 件を送信しました。"]
    if unknown:
        lines.append(f"{unknown} 件は届いたか確認できません。重複を避けるため自動で再送しません。")
    if rejected:
        lines.append(f"{rejected} 件は容量の上限を超えたか、Slack が受け付けなかったため送れませんでした。")
    if len(files) > MAX_UPLOADS:
        remaining = len(files) - MAX_UPLOADS
        lines.append(f"1 回の上限を超えた {remaining} 件は未送信です。" if report_key else f"1 回の上限を超えた {remaining} 件は次の返信で送ります。")
    reply(client, channel, thread_ts, "\n".join(lines))
    raise RuntimeError("添付の配送が完了していません")
