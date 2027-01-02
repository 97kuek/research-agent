"""Slack の添付を投稿ごとに保存し、両 CLI にファイルの場所と取得できなかった理由を渡す。

スレッド内で、呼び出し前や停止中に投稿された添付も対象にする。
文書とスライドは可能なら PDF に変換し、表計算は数式を読める原本を渡す。
"""

import logging
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path

from . import memory, memory_protection
from .config import ALLOWED_USER_IDS, ATTACHMENTS_DIR, MAX_ATTACHMENT_BYTES, SLACK_BOT_TOKEN

log = logging.getLogger(__name__)

OFFICE_SUFFIXES = {".ppt", ".pptx", ".doc", ".docx", ".odp", ".odt"}
CONVERT_TIMEOUT = 180
# 前の投稿の本文は 1 件 EARLIER_TEXT_LEN 字まで、合わせて EARLIER_TOTAL_LEN 字まで渡す（超えたら古い投稿から省く）
EARLIER_TEXT_LEN = 2000
EARLIER_TOTAL_LEN = 8000
EARLIER_HEADING = "このスレッドで利用者が前に投稿していて、まだ渡していなかったもの（bot を呼ぶ前の投稿など。古い順）:"


def to_pdf(path):
    """Office の文書を、同じフォルダに PDF にして、そのパスを返す。できなければ None。"""
    if not (soffice := shutil.which("soffice")):
        return None
    # LibreOffice は設定フォルダを共有すると同時に動かない。ファイル名は引数に載せない（ps で他のユーザーに見える）
    try:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / f"input{path.suffix.lower()}"
            shutil.copyfile(path, source)
            command = [soffice, "--headless", f"-env:UserInstallation=file://{tmp}/profile",
                       "--convert-to", "pdf", "--outdir", tmp, str(source)]
            subprocess.run(memory_protection.command(command), capture_output=True, timeout=CONVERT_TIMEOUT, check=True)
            converted = source.with_suffix(".pdf")
            if not converted.is_file():
                log.warning("soffice wrote no PDF")
                return None
            pdf = path.with_suffix(".pdf")
            shutil.move(converted, pdf)
            return pdf
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("attachment PDF conversion failed: %s", type(exc).__name__)
        return None


def saved_path(channel, ts, f):
    """投稿 ts の添付 f の保存先（PDF にしたときも、元の形式のファイルはここに残る）。"""
    name = re.sub(r"[^\w.\-]", "_", f.get("name") or "file")
    return ATTACHMENTS_DIR / channel / ts / f"{f['id']}_{name}"


def saved_entry(path, mime):
    """保存済みの添付を、渡すときの (保存先, MIME タイプ) にする。PDF にしてあれば PDF を渡す。"""
    pdf = path.with_suffix(".pdf")
    if path.suffix.lower() in OFFICE_SUFFIXES and pdf.exists():
        return pdf, "application/pdf"
    return path, mime


def _save(channel, ts, f):
    """添付を1件保存し、(保存先, 理由) を返す。URL や例外の本文をモデルに渡さない。"""
    url = f.get("url_private_download") or f.get("url_private")
    if not f.get("id") or not url:
        return None, "Slack のファイル ID または取得用 URL がない"
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".slack.com"):
            return None, "Slack の保管先以外からは取得できない"
        limit = f"容量の上限（{MAX_ATTACHMENT_BYTES // 1024**2} MiB）を超過"
        if (f.get("size") or 0) > MAX_ATTACHMENT_BYTES:
            return None, limit
        request = urllib.request.Request(url)
        request.add_unredirected_header("Authorization", f"Bearer {SLACK_BOT_TOKEN}")
        with urllib.request.urlopen(request, timeout=60) as response:
            if response.headers.get_content_type() == "text/html" and f.get("mimetype") != "text/html":
                return None, "ファイルの代わりに HTML が返った。閲覧権限を確認"
            data = response.read(MAX_ATTACHMENT_BYTES + 1)
            if len(data) > MAX_ATTACHMENT_BYTES:
                return None, limit
    except urllib.error.HTTPError as exc:
        return None, f"Slack からの取得に失敗（HTTP {exc.code}）"
    except Exception:
        return None, "Slack からの取得に失敗"
    path = saved_path(channel, ts, f)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 保存途中のファイルを次の返信で読み込まない。
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            tmp = Path(folder) / "download"
            tmp.write_bytes(data)
            tmp.replace(path)
    except OSError:
        return None, "作業用フォルダへの保存に失敗"
    return path, None


def fetch(channel, ts, files, notices=None):
    """投稿 ts の添付を保存し、取得できなかった資料は投稿ごとに区別して伝える。"""
    saved = []
    for f in files:
        path, reason = _save(channel, ts, f)
        if reason:
            log.warning("attachment unavailable: %s", reason)
            if notices is not None:
                name = " ".join((f.get("name") or f.get("id") or "名前不明").split())
                notices.append(f"- 投稿 {ts}「{name}」　{reason}")
            continue
        pdf = to_pdf(path) if path.suffix.lower() in OFFICE_SUFFIXES else None
        saved.append((pdf, "application/pdf") if pdf else (path, f.get("mimetype", "")))
    return saved


def download(event, notices=None):
    """依頼のメッセージの添付ファイルを保存し、[(保存先, MIME タイプ)] を返す。"""
    return fetch(event["channel"], event["ts"], event.get("files") or [], notices)


def prepare(client, event, prompt, *, state, scope, saved_files=(), include_history=True, parent=None):
    """今回の投稿、引き継げる過去の添付、取得できなかった資料を両 CLI に同じ形で渡す。"""
    files = [Path(path) for path in saved_files]
    notices = []
    if saved := download(event, notices):
        files.extend(path for path, _ in saved)
        prompt = "\n\n".join([prompt or "（本文なし。添付ファイルを確認して）", describe(saved)])
    context = state.get("context", {})
    # 作業場を切り替えた直後に、前の研究の添付を Slack から取り直さない。
    same_workspace = not context or context.get("scope", [])[:3] == scope[:3]
    if include_history and same_workspace and event.get("thread_ts") and not state.get("mentions_only"):
        after = context.get("attachments_through") if context.get("scope") == scope else None
        # ロック取得後の履歴確認では、処理中の一覧に今回の依頼自身も含まれる。
        other_turn = any(ts != event["ts"] for ts in state.get("turns", {}))
        rescan = bool(after) and (other_turn or any(
            not Path(path).is_file() for path, _ in context.get("files", [])))
        found = earlier(client, event["channel"], event["thread_ts"], event["ts"], not context, notices,
                        after=after, rescan=rescan, since=state.get("watch_since"), parent=parent)
        if found:
            files.extend(path for _, entries in found for path, _ in entries)
            prompt += "\n\n" + describe_earlier(found)
    if notices:
        prompt += "\n\n【添付の取得状況】回答に必要な資料が不足するときは、ファイル名と理由を伝える。\n" + "\n".join(notices)
    return prompt, files, not notices


def earlier(client, channel, thread_ts, before_ts, new_session=False, notices=None, *,
            after=None, rescan=False, since=None, parent=None):
    """スレッドの before_ts より前の、許可した利用者の投稿のうち、モデルに届いていないものを返す。

    new_session なら、モデルはこのスレッドをまだ何も見ていないので、本文も添付も全部渡す（bot を呼ぶ前に書いた文など）。
    通常は前回の確認時刻 after より新しい添付と、その投稿の本文だけを渡す。rescan 時は古い添付の欠落も確認する。
    添付は、まだ保存していないものだけ取ってくる。ほかの人の投稿は渡さない。bot が添付したものは、作業場の outbox に残っている。
    [(投稿の本文, [(保存先, MIME タイプ)])] を古い順に返す。スレッドを読めなければ空にして、依頼はそのまま続ける。
    """
    # 逆順に届いた依頼では範囲を絞らない。時刻の小数部分は丸めない。
    if after and Decimal(after) >= Decimal(before_ts):
        after = None
    # 再取得でも自動返信を止めていた間の投稿や添付は取り込まない。
    oldest = after if not rescan else None
    if since and (not oldest or Decimal(oldest) < Decimal(since)):
        oldest = since
    window = {"oldest": oldest} if oldest else {}
    try:
        # 返事が多いスレッドは何ページかに分かれる。SlackResponse を回すと、続きのページも取ってくる
        pages = client.conversations_replies(channel=channel, ts=thread_ts, limit=200, latest=before_ts, **window)
        # 再開時に必要なのは、新しい添付と未取得の親投稿だけ。
        messages = [
            m for page in pages for m in page["messages"]
            if new_session or m.get("files") or (parent is not None and m.get("ts") == thread_ts)
        ]
    except Exception as e:
        log.warning("could not read %s:%s for earlier posts: %s", channel, thread_ts, type(e).__name__)
        if notices is not None:
            notices.append("- 過去の投稿を取得できず、以前の添付の有無は未確認")
        return []
    found = []
    for m in messages:
        if (m.get("channel", channel) != channel or m.get("thread_ts", thread_ts) != thread_ts
                or m.get("hidden") or m.get("bot_id") or m.get("user") not in ALLOWED_USER_IDS
                or Decimal(m["ts"]) >= Decimal(before_ts) or (since and Decimal(m["ts"]) <= Decimal(since))
                or memory.excluded(channel, m["ts"])):
            continue
        # 題を取るためだけに親投稿を読み直さず、この依頼で参照できる本文を使う。
        if parent is not None and m["ts"] == thread_ts:
            parent.update(user=m["user"], text=m.get("text", ""))
        saved = []
        for f in m.get("files") or []:
            try:
                cached = f.get("id") and (path := saved_path(channel, m["ts"], f)).is_file()
            except OSError:
                cached = False
            if not cached:
                saved += fetch(channel, m["ts"], [f], notices)
            elif new_session or (after and Decimal(m["ts"]) > Decimal(after)):
                # 前回の成功以降に保存され、CLI や投稿の失敗で会話に残らなかったものも渡す。
                saved.append(saved_entry(path, f.get("mimetype", "")))
        text = m.get("text", "")
        if saved or (new_session and text.strip()):
            found.append((text, saved))
    if found:
        log.info("passing %d earlier posts in %s:%s", len(found), channel, thread_ts)
    return found


def _entry(path, mime):
    note = "（原本のみ）" if path.suffix.lower() in OFFICE_SUFFIXES else ""
    return f"{path}（{mime}）{note}"


def describe(saved):
    """プロンプトの末尾に付ける添付ファイルの一覧。"""
    lines = [f"- {_entry(path, mime)}" for path, mime in saved]
    return "保存した添付ファイル:\n" + "\n".join(lines)


def describe_earlier(found):
    """プロンプトの末尾に付ける、スレッドの前の投稿の一覧（earlier の結果）。

    本文が長すぎるときは、古い投稿の本文から省く。添付は、渡したものとして扱うので省かない。
    """
    texts, budget = [], EARLIER_TOTAL_LEN
    for text, _ in reversed(found):
        text = re.sub(r"<@[A-Z0-9]+>", "", text).strip()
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
        lines += [f"  - 添付: {_entry(path, mime)}" for path, mime in saved]
    return "\n".join(lines)
