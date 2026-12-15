"""公式 GitHub の公開情報を読む。下書きの公開は本人のブラウザに任せる。"""

import json
import logging
import re
from datetime import datetime
from http.client import HTTPSConnection
from importlib.metadata import version
from urllib.parse import urlencode

from ...application.ports import ModelResult
from ...application.request import Request
from ...domain.schedule import Delivery
from ..slack import replies
from ..storage.jobs import Jobs
from . import operations

REPO = "97kuek/research-agent"
HOME = f"https://github.com/{REPO}"
DRAFT = "feedback_draft"
log = logging.getLogger(__name__)


def draft(client, request: Request, content: str) -> ModelResult:
    private = f"脆弱性や情報漏えいの報告は [非公開の窓口]({HOME}/security/advisories/new) を使ってください。"
    if content == "security":
        return ModelResult(private)
    try:
        data = json.loads(content)
        if not isinstance(data, dict) or set(data) != {"kind", "title", "body"} or data["kind"] not in ("feature", "bug"):
            raise ValueError
        title, body = data["title"], data["body"]
        if not all(isinstance(v, str) and v.strip() for v in (title, body)) or not title.isprintable():
            raise ValueError
        # 下書きに外部リンク、メンション、認証情報らしき文字列を埋め込まない。
        if re.search(r"@|https?://|[<>]|xox[baprs]-|gh[pousr]_|github_pat_|sk-|/home/|\b[UCG][A-Z0-9]{8,}\b", title + "\n" + body):
            raise ValueError
        if data["kind"] == "bug":
            body = f"Research Agent v{version('research-agent')}\n\n{body}"
        query = urlencode({"template": data["kind"] + ".md", "title": title, "body": body})
        url = f"{HOME}/issues/new?{query}"
        if len(url) > 2000:
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        return ModelResult("下書きは送っていません。個人情報やリンクを除き、短い架空の例で説明してください。\n" + private, failed=True)
    preview = f"{title}\n\n{body}\n\nリンクを開くと上の内容が GitHub に渡ります。公開前に個人情報や研究内容が含まれていないか確認してください。"
    client.chat_postEphemeral(channel=request.channel, thread_ts=request.thread_ts, user=request.user, text="GitHub への提案内容を確認してください。",
        blocks=[{"type": "section", "text": {"type": "plain_text", "text": preview}},
                {"type": "actions", "elements": [{"type": "button", "action_id": DRAFT, "url": url,
                                                  "text": {"type": "plain_text", "text": "GitHub で確認・編集"}}]}])
    return ModelResult("依頼者にだけ下書きを表示しました。まだ公開されていません。内容を確認して GitHub で送信してください。")


def _get(path: str):
    conn = HTTPSConnection("api.github.com", timeout=8)
    try:
        conn.request("GET", f"/repos/{REPO}/{path}", headers={"User-Agent": "research-agent", "Accept": "application/vnd.github+json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"GitHub HTTP {response.status}")
        return json.loads(response.read(4_000_000))
    finally:
        conn.close()


def _number(tag: str) -> tuple[int, ...]:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("バージョン形式が不正です")
    return tuple(map(int, tag[1:].split(".")))


def check(client, store: Jobs, slot: datetime) -> Delivery:
    recipients = operations.destinations(client)
    if not recipients:
        return Delivery.NO_TARGET
    release = _get("releases/latest")
    tag = release["tag_name"]
    current = "v" + version("research-agent")
    if release["draft"] or release["prerelease"] or _number(tag) <= _number(current):
        return Delivery.SILENT
    text = (f"Research Agent {tag} が公開されました。この環境は {current} です。\n"
            f"[変更内容]({HOME}/releases/tag/{tag}) ・ [更新手順]({HOME}/blob/{tag}/SPEC.md#更新時の注意)\n"
            "自動更新は行いません。進行中の依頼と実験の終了後に更新してください。")
    delivered = failed = 0
    for channel in recipients:
        try:
            if operations.can_deliver(client, channel) and store.reserve_release(channel, tag):
                replies.post(client, channel, None, text)
                delivered += 1
        except Exception as error:
            log.warning("release delivery unconfirmed (%s)", type(error).__name__)
            failed += 1
    if failed:
        return Delivery.PARTIAL if delivered else Delivery.UNKNOWN
    return Delivery.DELIVERED if delivered else Delivery.SILENT
