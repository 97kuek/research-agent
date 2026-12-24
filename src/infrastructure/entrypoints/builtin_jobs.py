"""自動登録された予定の変更は、担当者が承認した内容だけを次回から適用する。"""

import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from ...application.ports import ModelResult
from ...application.request import Request
from ...domain.schedule import JobAction, Schedule, review_id
from ..settings.config import ADMIN_IDS
from ..slack import channels, replies, schedules
from ..storage import profiles
from . import nightly, operations, schedule


@dataclass(frozen=True)
class Change:
    owner: str
    channel: str
    thread: str
    expires: float
    name: str
    timing: Schedule | None
    paused: bool


_lock = threading.Lock()
_pending: dict[str, Change] = {}


def _allowed(client, channel, user, key: str) -> bool:
    if not channels.authorized(channel, user):
        return False
    if key.startswith("nightly_review:"):
        entry = channels.current_entry(client, channel)
        if not entry or entry["profile"] != "research" or not entry.get("work_dir"):
            return False
        profile = profiles.load("research", entry)
        return (profile.is_research and profile.research_owner == user and
                review_id(str(profile.work_dir.resolve())) == key and key in nightly.targets())
    return user in ADMIN_IDS and operations.can_deliver(client, channel)


def _name(key: str) -> str:
    scope = "この研究" if key.startswith("nightly_review:") else "全体"
    return f"{scope}の「{schedules.label(key)}」"


def waiting(client, channel, user):
    with _lock:
        plans = [p for p in _pending.values() if (p.channel, p.owner) == (channel, user) and p.expires > time.monotonic()]
    return [(p.thread, _name(p.name) + "の設定変更") for p in reversed(plans) if _allowed(client, channel, user, p.name)]


def propose(client, request: Request, action: JobAction) -> ModelResult:
    name = action.id
    if name == "nightly_review":
        name = review_id(str(request.profile.work_dir.resolve()))
    elif not request.profile.operations:
        raise PermissionError
    if not name or not request.user or not _allowed(client, request.channel, request.user, name):
        return ModelResult("棚卸しはその研究の担当者、週報と新版確認は運用チャンネルの管理者が変更できます。", failed=True)
    if name not in schedule.defaults:
        return ModelResult("設定で無効な予定は Slack から変更できません。", failed=True)
    with _lock:
        current = (schedule.active | schedule.paused)[name]
        timing, paused = action.apply(current, name in schedule.paused)
        if action.action == "reset":
            timing, paused = None, False
        elif not action.schedule:
            timing = schedule.store.overrides().get(name, (None, False))[0]
        token = secrets.token_hex(16)
        now = time.monotonic()
        for old in [k for k, plan in _pending.items() if plan.expires <= now]:
            del _pending[old]
        _pending[token] = Change(request.user, request.channel, request.thread_ts, now + 600, name, timing, paused)
        request.schedule_approval = token
        before = ("停止中 " if name in schedule.paused else "") + schedules.when(current)
        after = ("停止中 " if paused else "") + schedules.when(timing or schedule.defaults[name])
        if action.action == "reset":
            after += "（設定ファイルに戻す）"
        return ModelResult(f"{_name(name)}を変更しますか？\n{before} → {after}\n"
                           "実行中の処理は続きます。依頼者が10分以内に承認すると、次回から反映されます。")


def decide(client, body: dict) -> None:
    user, channel = body["user"]["id"], body["channel"]["id"]
    message, action = body["message"], body["actions"][0]
    thread = message.get("thread_ts") or message["ts"]
    token = action["value"]
    candidate = _pending.get(token)
    if not candidate or candidate.owner != user or not _allowed(client, channel, user, candidate.name):
        return
    with _lock:
        plan = _pending.get(token)
        if not plan or (plan.owner, plan.channel, plan.thread) != (user, channel, thread) or plan.expires <= time.monotonic():
            return
        elif action["action_id"] == "builtin_reject":
            del _pending[token]
            result = "変更を却下しました。"
        elif action["action_id"] == "builtin_approve" and plan.name in schedule.defaults:
            for key in [k for k, other in _pending.items() if other.name == plan.name]:
                del _pending[key]
            schedule.store.set_builtin(plan.name, plan.timing, plan.paused, datetime.now())
            schedule.refresh()
            status = "停止中" if plan.paused else schedules.when(schedule.active[plan.name])
            result = f"{_name(plan.name)}を変更しました。{status}"
        else:
            return
    replies.reply(client, channel, thread, result)
