"""Slack の添付ファイルを runtime/attachments/<チャンネル>/<投稿の ts>/ に保存し、CLI に渡す一覧を作る。

依頼以前の投稿も、初回は本文と添付を、継続時は未保存または読み取り権限に未登録の添付を渡す（earlier）。
反応を止めていたあいだの投稿は、再開した依頼にまとめて渡す（unread）。
PowerPoint・Word・Excel は LibreOffice で PDF にして渡す。
"""

import logging
import re
import shutil
import subprocess
import tempfile
import urllib.request
from collections.abc import Collection
from decimal import Decimal
from pathlib import Path

from slack_sdk import WebClient

from ...domain.profile import Attachment
from ..settings import prompts
from ..settings.config import ALLOWED_USER_IDS, ATTACHMENTS_DIR, MAX_ATTACHMENT_BYTES, SLACK_BOT_TOKEN
from .messages import read_thread_messages, strip_user_mentions

log = logging.getLogger(__name__)

OFFICE_SUFFIXES = {".ppt", ".pptx", ".doc", ".docx", ".xls", ".xlsx", ".odp", ".odt", ".ods"}
CONVERT_TIMEOUT = 180
# 前の投稿の本文は 1 件 EARLIER_TEXT_LEN 字まで、合わせて EARLIER_TOTAL_LEN 字まで渡す（超えたら古い投稿から省く）
EARLIER_TEXT_LEN = 2000
EARLIER_TOTAL_LEN = 8000
UNREAD_TOTAL_LEN = 100_000
UNREAD_HEADING = prompts.workflow["unread_heading"]
UNREAD_OMITTED = "（長いので、これより前の投稿や本文の一部は省略した）"
EARLIER_HEADING = prompts.workflow["earlier_heading"]


def to_pdf(path: Path) -> Path | None:
    """Office の文書を、同じフォルダに PDF にして、そのパスを返す。できなければ None。"""
    if not (soffice := shutil.which("soffice")):
        log.warning("soffice not found; passing %s as is", path.name)
        return None
    # LibreOffice は設定フォルダを共有すると同時に動かない。ファイル名は引数に載せない（ps で他のユーザーに見える）
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / f"input{path.suffix.lower()}"
        shutil.copyfile(path, source)
        command = [soffice, "--headless", f"-env:UserInstallation=file://{tmp}/profile", "--convert-to", "pdf", "--outdir", tmp, str(source)]
        try:
            subprocess.run(command, capture_output=True, timeout=CONVERT_TIMEOUT, check=True)  # noqa: S603
        except (subprocess.SubprocessError, OSError) as e:
            log.warning("failed to convert %s: %s", path.name, e)
            return None
        converted = source.with_suffix(".pdf")
        if not converted.exists():
            log.warning("soffice wrote no PDF for %s", path.name)
            return None
        pdf = path.with_suffix(".pdf")
        shutil.move(converted, pdf)
    return pdf


def saved_path(channel: str, ts: str, f: dict) -> Path:
    """投稿 ts の添付 f の保存先（PDF にしたときも、元の形式のファイルはここに残る）。"""
    name = re.sub(r"[^\w.\-]", "_", f.get("name") or "file")
    return ATTACHMENTS_DIR / channel / ts / f"{f['id']}_{name}"


def saved_entry(path: Path, mime: str) -> Attachment:
    """保存済みの添付を、渡すときの (保存先, MIME タイプ) にする。PDF にしてあれば PDF を渡す。"""
    pdf = path.with_suffix(".pdf")
    if path.suffix.lower() in OFFICE_SUFFIXES and pdf.exists():
        return pdf, "application/pdf"
    return path, mime


def fetch(channel: str, ts: str, files: list[dict]) -> list[Attachment]:
    """投稿 ts の添付ファイルを保存し、[(保存先, MIME タイプ)] を返す。"""
    saved = []
    for f in files:
        url = f.get("url_private_download") or f.get("url_private")
        if not url or not f.get("id"):
            continue
        # Google ドライブなど外部のファイルは、URL が Slack の外を指す。そこへ assistant のトークンを送らない
        if not url.startswith("https://files.slack.com/"):
            log.warning("skip %s, which is not stored in Slack", f.get("name"))
            continue
        if (f.get("size") or 0) > MAX_ATTACHMENT_BYTES:
            log.warning("skip large attachment %s (%s bytes)", f.get("name"), f.get("size"))
            continue
        path = saved_path(channel, ts, f)
        request = urllib.request.Request(url)  # noqa: S310
        # 別ホストへのリダイレクトに認証ヘッダーを引き継がせない。
        request.add_unredirected_header("Authorization", f"Bearer {SLACK_BOT_TOKEN}")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
                # files:read 権限がないと、ファイルの代わりにログイン画面の HTML が返る
                if response.headers.get_content_type() == "text/html" and f.get("mimetype") != "text/html":
                    log.warning("got HTML instead of %s; is files:read granted?", f.get("name"))
                    continue
                data = response.read(MAX_ATTACHMENT_BYTES + 1)
                if len(data) > MAX_ATTACHMENT_BYTES:
                    log.warning("attachment exceeds the download limit: %s", f.get("name"))
                    continue
        except Exception as e:
            log.warning("failed to download %s: %s", f.get("name"), type(e).__name__)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if path.suffix.lower() in OFFICE_SUFFIXES and (pdf := to_pdf(path)):
            saved.append((pdf, "application/pdf"))
        else:
            saved.append((path, f.get("mimetype", "")))
    return saved


def download(event: dict) -> list[Attachment]:
    """依頼のメッセージの添付ファイルを保存し、[(保存先, MIME タイプ)] を返す。"""
    return fetch(event["channel"], event["ts"], event.get("files") or [])


def earlier_posts(client: WebClient, channel: str, thread_ts: str, before_ts: str, new_session: bool = False, *,
                  known_paths: Collection[str] | None = None, after_ts: str | None = None) -> list[tuple[str, list[Attachment]]]:
    """スレッドの before_ts より前の、許可した利用者の投稿のうち、CLI にまだ渡す必要のあるものを返す。

    new_session なら、CLI はこのスレッドをまだ何も見ていないので、本文も添付も全部渡す（assistant を呼ぶ前に書いた文など）。
    そうでなければ、未保存の添付と、known_paths に読み取り権限が記録されていない添付を、その投稿の本文と渡す。
    添付は、まだ保存していないものだけ取ってくる。ほかの人の投稿は渡さない。assistant が添付したものは、作業場の outbox に残っている。
    [(投稿の本文, [(保存先, MIME タイプ)])] を古い順に返す。スレッドを読めなければ空にして、依頼はそのまま続ける。
    """
    try:
        messages = read_thread_messages(client, channel, thread_ts, after_ts, before_ts)
    except Exception as e:
        log.warning("could not read %s:%s for earlier posts: %s", channel, thread_ts, e)
        return []
    known = set(known_paths) if known_paths is not None else None
    found = []
    for m in messages:
        if m.get("bot_id") or m.get("user") not in ALLOWED_USER_IDS or Decimal(m["ts"]) >= Decimal(before_ts):
            continue
        if after_ts and Decimal(m["ts"]) <= Decimal(after_ts):
            continue
        saved = []
        for f in m.get("files") or []:
            if not f.get("id"):
                continue
            if not (path := saved_path(channel, m["ts"], f)).exists():
                saved += fetch(channel, m["ts"], [f])
            else:
                entry = saved_entry(path, f.get("mimetype", ""))
                if new_session or (known is not None and str(entry[0]) not in known):
                    saved.append(entry)
        text = m.get("text", "")
        if saved or (new_session and text.strip()):
            found.append((text, saved))
    if found:
        log.info("passing %d earlier posts in %s:%s", len(found), channel, thread_ts)
    return found


def unread(client: WebClient, channel: str, thread_ts: str, after_ts: str, before_ts: str) -> str:
    """after_ts と before_ts のあいだの、許可した利用者の投稿を 1 つの文にする。なければ空。

    添付の保存と読み取り権限は earlier に任せ、ここでは保存済みのパスを書く。
    長すぎるときは新しい投稿を優先する。スレッドを読めなければ例外を出す（呼び出し元が、次の依頼でやり直す）。
    """
    messages = read_thread_messages(client, channel, thread_ts, after_ts, before_ts)
    entries = []
    for m in messages:
        if m.get("bot_id") or m.get("user") not in ALLOWED_USER_IDS:
            continue
        if not Decimal(after_ts) < Decimal(m["ts"]) < Decimal(before_ts):
            continue
        text = strip_user_mentions(m.get("text", ""))
        files = []
        for f in m.get("files") or []:
            if f.get("id") and (path := saved_path(channel, m["ts"], f)).exists():
                files.append("添付: {}（{}）".format(*saved_entry(path, f.get("mimetype", ""))))
            else:
                files.append(f"添付: {f.get('name') or 'file'}（読み取れなかった）")
        if text or files:
            first, *rest = (text or "（本文なし）").splitlines()
            entries.append("\n".join([f"- {first}", *(f"  {line}" for line in rest), *(f"  - {line}" for line in files)]))
    kept, budget = [], UNREAD_TOTAL_LEN
    for entry in reversed(entries):
        if len(entry) > budget:
            # 最新の 1 件だけで上限を超えるときは、その末尾を渡す
            kept += ([] if kept else [entry[-budget:]]) + [UNREAD_OMITTED]
            break
        kept.append(entry)
        budget -= len(entry)
    return "\n".join([UNREAD_HEADING, *reversed(kept)]) if kept else ""


def describe(saved: list[Attachment]) -> str:
    """プロンプトの末尾に付ける添付ファイルの一覧。"""
    lines = [f"- {path}（{mime}）" for path, mime in saved]
    return "添付ファイル:\n" + "\n".join(lines)


def describe_earlier_posts(found: list[tuple[str, list[Attachment]]]) -> str:
    """プロンプトの末尾に付ける、スレッドの前の投稿の一覧（earlier の結果）。

    本文が長すぎるときは、古い投稿の本文から省く。添付は、渡したものとして扱うので省かない。
    """
    texts, budget = [], EARLIER_TOTAL_LEN
    for text, _ in reversed(found):
        text = strip_user_mentions(text)
        if len(text) > EARLIER_TEXT_LEN:
            text = text[:EARLIER_TEXT_LEN] + "…"
        if text and len(text) > budget:
            text, budget = "（長いので本文は省略）", 0
        else:
            budget -= len(text)
        texts.append(text)
    lines = [EARLIER_HEADING]
    for text, (_, saved) in zip(reversed(texts), found):
        first, *rest = (text or "（本文なし）").splitlines()
        lines.append(f"- {first}")
        lines += [f"  {line}" for line in rest]
        lines += [f"  - 添付: {path}（{mime}）" for path, mime in saved]
    return "\n".join(lines)
