"""チャンネルの作業場（profile.work_dir）まわり：Slack に添付するファイルの置き場と、git での同期。

- outbox: <work_dir>/outbox/<スレッド>/ のファイルを返信に添付する。成功分は sent/、未確認分は held/ に分ける。
  Write を許していないプロファイルでも、そのスレッドの outbox にだけは書ける（bot.handle_request）
- git_sync: 最初の依頼の前に上流から fast-forward だけを取り込み、最後の依頼の後で
  作業場の変更をローカルに commit する。外部への push は自動で行わない。
"""

import logging
import secrets
import subprocess
import threading
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from . import figure_candidates, reports
from .config import CLI_ENV, GIT_AUTHOR, MAX_ATTACHMENT_BYTES, MAX_UPLOADS

log = logging.getLogger(__name__)

OUTBOX = "outbox"
SENT = "sent"
HELD = "held"

_lock = threading.Lock()
_running = defaultdict(int)


def outbox_dir(work_dir, thread_ts):
    if not thread_ts or thread_ts == ".." or Path(thread_ts).name != thread_ts:
        raise ValueError("スレッド ID が不正です。")
    return Path(work_dir).resolve() / OUTBOX / thread_ts


def _safe_outbox(outbox):
    # CLI のサンドボックスの外で送信するので、作業場から先のリンクはたどらない。
    return (
        not outbox.parent.is_symlink()
        and not outbox.is_symlink()
        and outbox.is_dir()
        and all(not d.is_symlink() and (not d.exists() or d.is_dir()) for d in (outbox / SENT, outbox / HELD))
    )


def _uploadable(path):
    targets = (path.parent / folder / path.name for folder in (SENT, HELD))
    return not path.is_symlink() and path.is_file() and all(not p.is_symlink() and not p.is_dir() for p in targets)


def unsent(outbox):
    """outbox の直下にある、まだ送っていないファイル。"""
    if not _safe_outbox(outbox):
        return []
    return sorted(p for p in outbox.iterdir() if _uploadable(p))


def archive(path, *, sent):
    if not _safe_outbox(path.parent) or not _uploadable(path):
        raise ValueError("添付ファイルまたは移動先が変わりました。")
    folder = path.parent / (SENT if sent else HELD)
    folder.mkdir(exist_ok=True)
    path.replace(folder / path.name)


def report_reply(client, channel, thread, outbox, report, *, images=None):
    """Slack と報告書の冒頭は同じ原稿を使う。"""
    text = report["summary"]
    if step := report.get("next_step"):
        text += f"\n\n次の判断　{step}"
    return text + attach_report(client, channel, thread, outbox, report, images=images)


def attach_report(client, channel, thread, outbox, report, *, images=None):
    """同じスレッドに報告書を一度だけ添付し、返信に足す案内を返す。"""
    filename = f"report-{secrets.token_hex(8)}.html"
    try:
        if images is None:
            names = reports.image_names(report)
            images = figure_candidates.attachments(outbox, [p for p in unsent(outbox)[:MAX_UPLOADS - 1]
                                                             if p.name in names])
        content = reports.render(report, images)
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise ValueError("報告書が添付サイズの上限を超えました。")
    except Exception:
        log.exception("could not render report")
        return "\n\n報告書を作成できませんでした。"

    sent = False
    try:
        response = client.files_upload_v2(channel=channel, thread_ts=thread, file=content,
                                          filename=filename, title=report["title"])
        files = response.get("files") or []
        sent = response.get("ok") is True and len(files) == 1 and bool(files[0].get("id"))
    except Exception:
        log.exception("report upload unconfirmed")

    try:
        if not outbox.parent.is_symlink() and not outbox.is_symlink():
            outbox.mkdir(exist_ok=True, parents=True)
        if not _safe_outbox(outbox):
            raise ValueError("報告書の保存先を確認できません。")
        folder = outbox / (SENT if sent else HELD)
        folder.mkdir(exist_ok=True)
        with (folder / filename).open("xb") as output:
            output.write(content)
    except (OSError, ValueError):
        log.exception("could not retain local report")
    if not sent:
        return "\n\n報告書の添付を確認できませんでした。"
    try:
        if url := reports.file_link(client, response["files"][0]):
            return f"\n\n[詳しい報告書を開く]({url})"
    except Exception:
        log.warning("report uploaded but permalink unavailable")
    return "\n\n詳しい報告書はこのスレッドに添付しました。"


@contextmanager
def synced(profile, message):
    """依頼のあいだ、作業場を git でそろえる。同期に失敗したときの説明を、yield したリストに入れる。

    リストには with を抜けたあと（commit のあと）に書き足されることがあるので、抜けてから読む。
    """
    errors = []
    if not profile.git_sync:
        yield errors
        return
    work_dir = profile.work_dir.resolve()
    with _lock:
        first = _running[work_dir] == 0
        _running[work_dir] += 1
        if first:
            try:
                _pull(work_dir)
            except Exception as e:
                log.warning("workspace pull failed: %s", e)
                errors.append(f"作業場の pull に失敗しました: {e}")
    try:
        yield errors
    finally:
        with _lock:
            _running[work_dir] -= 1
            if _running[work_dir] == 0:
                try:
                    _commit(work_dir, message)
                except Exception as e:
                    log.warning("workspace commit failed: %s", e)
                    errors.append(f"作業場のローカル commit に失敗しました: {e}")


def _pull(work_dir):
    # 上流が未設定のローカルブランチや初回 commit 前でも使えるようにする。
    branches = _git(work_dir, "branch", "--format=%(HEAD)%(upstream)")
    if any(line.startswith("*refs/") for line in branches.splitlines()):
        _git(work_dir, "pull", "--ff-only", "--no-autostash", "--quiet")


def _commit(work_dir, message):
    _git(work_dir, "add", "-A", "--", ".", ":(exclude)EXPERIMENTS.sqlite3*",
         ":(exclude,glob)outbox/*/sent/report-*.html", ":(exclude,glob)outbox/*/held/report-*.html")
    if _git(work_dir, "diff", "--cached", "--name-only").strip():
        _git(work_dir, "commit", "--quiet", "-m", message)


def _git(work_dir, *args):
    name, email = GIT_AUTHOR
    # 親ディレクトリのリポジトリを誤って操作せず、ローカルフックからの自動送信も防ぐ。
    env = {k: v for k, v in CLI_ENV.items() if not k.startswith("GIT_")}
    env.update(GIT_CEILING_DIRECTORIES=str(work_dir.parent), GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", f"user.name={name}", "-c", f"user.email={email}", *args],
        cwd=work_dir, env=env, capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args[0]} が終了コード {result.returncode} を返しました。")
    return result.stdout
