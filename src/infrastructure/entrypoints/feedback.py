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
from ..slack import channels, replies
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
        if re.search(r"@|(?i:https?://)|[<>]|xox[baprs]-|gh[pousr]_|github_pat_|sk-|/home/|\b[UCG][A-Z0-9]{8,}\b", title + "\n" + body):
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
    return ModelResult("依頼者にだけ下書きを表示しました。まだ公開されていません。内容を確認して GitHub で送信してください。"
                       "公開後に「#123 の導入を知らせて」のように Issue 番号を添えると、このスレッドで通知を受け取れます。")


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


def _fixes(numbers: set[int]) -> dict[int, str]:
    """公式の公開版で明記された解決番号だけを使う。Issue の終了理由から推測しない。"""
    found = {}
    page = 1
    while numbers - found.keys():
        releases = _get(f"releases?per_page=100&page={page}")
        for release in releases:
            tag = release["tag_name"]
            if release["draft"] or release["prerelease"] or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
                continue
            for raw in re.findall(r"(?im)^Fixes #([1-9][0-9]{0,9})[ \t]*\r?$", release.get("body") or ""):
                number = int(raw)
                if number in numbers and (number not in found or _number(tag) < _number(found[number])):
                    found[number] = tag
        if len(releases) < 100:
            break
        page += 1
    return found


def issue(store: Jobs, request: Request, command: str, question: str, enabled: bool) -> ModelResult:
    match = re.fullmatch(r"(status|watch|unwatch) ([1-9][0-9]{0,9})", command)
    ids = re.findall(rf"(?:(?<![a-zA-Z0-9_/])#|{re.escape(HOME)}/issues/)([1-9][0-9]{{0,9}})(?![0-9a-zA-Z_/])", question)
    if not match or set(ids) != {match[2]} or not request.user:
        return ModelResult("今回の投稿に公式の Issue 番号を1つ、#123 の形で指定してください。", failed=True)
    action, number = match[1], int(match[2])
    key = (number, request.channel, request.thread_ts, request.user)
    link = f"[#{number}]({HOME}/issues/{number})"
    if action == "unwatch":
        removed = store.unwatch(*key)
        return ModelResult(f"{link} の通知を解除しました。" if removed else "このスレッドでの通知登録はありません。")
    item = _get(f"issues/{number}")
    if "pull_request" in item or item["number"] != number:
        return ModelResult("公式の Issue 番号を指定してください。", failed=True)
    state = {"open": "オープン", "closed": "クローズ"}[item["state"]]
    tag = _fixes({number}).get(number)
    current = "v" + version("research-agent")
    installed = tag and _number(tag) <= _number(current)
    detail = "対応版は未確認です。" if not tag else f"[{tag}]({HOME}/releases/tag/{tag}) で対応し、この環境は {current} です。"
    if installed:
        detail += "導入済みです。"
    elif action == "watch":
        if not enabled:
            return ModelResult("新バージョンの定期確認が無効のため通知を登録できません。管理者にご相談ください。", failed=True)
        store.watch(*key)
        detail += "導入を確認したらこのスレッドでお知らせします。"
    return ModelResult(f"{link} は{state}です。{detail}")


def check(client, store: Jobs, slot: datetime) -> Delivery:
    recipients = operations.destinations(client)
    watches = store.watches()
    if not recipients and not watches:
        return Delivery.NO_TARGET
    current = "v" + version("research-agent")
    fixes = _fixes({row[0] for row in watches})
    delivered = failed = 0
    if recipients:
        release = _get("releases/latest")
        tag = release["tag_name"]
        if not release["draft"] and not release["prerelease"] and _number(tag) > _number(current):
            text = (f"Research Agent {tag} が公開されました。この環境は {current} です。\n"
                    f"[変更内容]({HOME}/releases/tag/{tag}) ・ [更新手順]({HOME}/blob/{tag}/SPEC.md#更新時の注意)\n"
                    "自動更新は行いません。進行中の依頼と実験の終了後に更新してください。")
            for channel in recipients:
                try:
                    if operations.can_deliver(client, channel) and store.reserve_release(channel, tag):
                        replies.post(client, channel, None, text)
                        delivered += 1
                except Exception as error:
                    log.warning("release delivery unconfirmed (%s)", type(error).__name__)
                    failed += 1
    for number, channel, thread, user in watches:
        tag = fixes.get(number)
        if not tag or _number(tag) > _number(current):
            continue
        try:
            if not channels.authorized(channel, user) or not channels.current_entry(client, channel):
                continue
            if user not in channels.pages(client.conversations_members, "members", channel=channel, limit=200):
                continue
            if store.unwatch(number, channel, thread, user):
                # 公開済みの番号と版だけを表示し、元のスレッド以外へ転送しない。
                text = f"<@{user}> <{HOME}/issues/{number}|#{number}> の変更を利用できます。対応版は {tag}、この環境の導入版は {current} です。"
                client.chat_postMessage(channel=channel, thread_ts=thread, text=text, unfurl_links=False, unfurl_media=False)
                delivered += 1
        except Exception as error:
            log.warning("issue delivery unconfirmed (%s)", type(error).__name__)
            failed += 1
    if failed:
        return Delivery.PARTIAL if delivered else Delivery.UNKNOWN
    return Delivery.DELIVERED if delivered else Delivery.SILENT
