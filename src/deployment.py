"""承認済みのコミットだけに切り替え、Slack の再接続後に元のカードを更新する。"""

import logging
import re
import subprocess
import threading
from pathlib import Path

from . import state_file

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "runtime/feedback/deployment.json"
RESTART = 75
requested = threading.Event()
_notice = threading.Lock()
_awaiting = PLAN.exists()
log = logging.getLogger(__name__)


class Stopped(RuntimeError):
    """管理者に見せられる停止理由。"""


def _git(*args):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=ROOT, text=True,
        stderr=subprocess.DEVNULL, timeout=30,
    ).strip()


def _clean(sha):
    return (_git("rev-parse", "HEAD") == sha and _git("branch", "--show-current") == "main"
            and not _git("status", "--porcelain", "--untracked-files=normal"))


def check(p):
    remote = _git("remote", "get-url", "origin").removesuffix(".git")
    if remote not in ("git@github.com:" + p["destination"], "https://github.com/" + p["destination"]):
        raise Stopped("本番の origin が承認先と一致しません。")
    if not _clean(p["base"]):
        raise Stopped("本番の main か作業中のファイルが変わりました。更新内容を確認してください。")
    if PLAN.exists():
        raise Stopped("前の本番更新の確認が残っています。")


def prepare(p, pr, sha, card_ts):
    """GitHub の main を取得してから呼ぶ。本番のファイルは親プロセスだけが更新する。"""
    check(p)
    plan = dict(base=p["base"], tree=p["review"]["tree"], commit=p["commit"], sha=sha,
                thread=p["thread"], card=card_ts, number=pr["number"], repo=p["destination"])
    _verify(plan)
    state_file.write(PLAN, plan)


def _verify(plan):
    sha = plan["sha"]
    if (not re.fullmatch("[0-9a-f]{40}", sha) or _git("rev-parse", "refs/remotes/origin/main") != sha
            or _git("show", "-s", "--format=%T %P", sha).split() != [plan["tree"], plan["base"], plan["commit"]]):
        raise Stopped("マージ後のファイルと承認した差分が一致しません。本番更新を止めました。")


def switch():
    """旧 worker 停止後に作業中の編集とマージの両親を再確認する。"""
    plan = state_file.read(PLAN)
    _verify(plan)
    if not _clean(plan["base"]):
        raise Stopped("更新前に本番の作業状態が変わりました。")
    _git("merge", "--ff-only", "--no-edit", plan["sha"])
    return plan


def restore(plan):
    """新しい main と利用者の編集を保ち、作業フォルダだけを旧版に戻す。"""
    if not _clean(plan["sha"]):
        raise Stopped("本番に別の変更があり、旧版への切り替えを止めました。")
    _git("switch", "--detach", plan["base"])


def connected(client):
    """再接続での通知の重複を避けるため、承認したカードだけを上書きする。"""
    if not _awaiting or not _notice.acquire(blocking=False):
        return
    try:
        _announce(client)
    except Exception as exc:
        log.warning("本番反映の表示を確認できません (%s)", type(exc).__name__)
    finally:
        _notice.release()


def _announce(client):
    global _awaiting
    from . import config, slack_blocks, slack_reader, threadstate

    plan = state_file.read(PLAN)
    if not plan or requested.is_set():
        return
    key = plan["thread"]
    channel, thread = key.split(":", 1)
    if config.ADMIN_CHANNEL_ID and channel != config.ADMIN_CHANNEL_ID:
        log.warning("管理先が変わったため本番更新の通知を保留し、記録を退避しました。")
        PLAN.replace(PLAN.with_suffix(".unsent.json"))
        _awaiting = False
        return
    if not config.ADMIN_CHANNEL_ID or not slack_reader.internal_channel(client, channel):
        return
    current = _git("rev-parse", "HEAD")
    if current == plan["sha"]:
        message = "本番に反映し、Slack に再接続しました。"
    elif current == plan["base"]:
        message = "マージ済みです。本番更新に失敗したため旧版で稼働中です。"
    else:
        message = "マージ済みです。本番のバージョンが変わったため反映状況を確認してください。"
    link = f"<https://github.com/{plan['repo']}/pull/{plan['number']}|PR #{plan['number']}>"
    text = f"{link}　{message}"
    slack_blocks.publish_card(client, channel, thread, plan["card"], text=text,
                              blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}])
    with threadstate.edit(key) as state:
        if (state.get("feedback_card") or {}).get("ts") == plan["card"]:
            state.pop("feedback_card", None)
    PLAN.unlink(missing_ok=True)
    _awaiting = False
