"""組み込み予定の変更は、本人が確認した内容だけを次の予定から適用する。"""

import json
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from ...application.ports import ModelResult
from ...application.request import Request
from ...domain.schedule import Schedule
from ..settings.config import ADMIN_IDS
from ..slack import channels, replies, schedules
from . import operations, schedule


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


def _allowed(client, channel, user):
    return user in ADMIN_IDS and channels.authorized(channel, user) and operations.can_deliver(client, channel)


def propose(client, request: Request, content: str) -> ModelResult:
    if not request.user or not request.profile.operations or not _allowed(client, request.channel, request.user):
        raise PermissionError
    data = json.loads(content)
    if not isinstance(data, dict):
        raise TypeError
    name, action = data.pop("id"), data.pop("action")
    if name not in schedule.defaults:
        return ModelResult("設定ファイルで無効な予定は Slack から変更できません。", failed=True)
    with _lock:
        current = (schedule.active | schedule.paused)[name]
        paused = name in schedule.paused
        timing = schedule.store.overrides().get(name, (None, False))[0]
        if action == "update" and data.keys() in ({"at"}, {"at", "weekday"}):
            timing = Schedule(data["at"], data.get("weekday", current.weekday))
        elif action == "reset" and not data:
            timing, paused = None, False
        elif action in ("pause", "resume") and not data:
            paused = action == "pause"
        else:
            raise ValueError
        token = secrets.token_hex(16)
        now = time.monotonic()
        for old in [k for k, plan in _pending.items() if plan.expires <= now]:
            del _pending[old]
        _pending[token] = Change(request.user, request.channel, request.thread_ts, now + 600, name, timing, paused)
        request.schedule_approval = token
        before = ("停止中 " if name in schedule.paused else "") + schedules.when(current)
        after = ("停止中 " if paused else "") + schedules.when(timing or schedule.defaults[name])
        if action == "reset":
            after += "（設定ファイルに戻す）"
        return ModelResult(f"全体の「{schedules.NAMES[name]}」を変更しますか？\n{before} → {after}\n"
                           "実行中の処理は続きます。依頼者が10分以内に承認すると、次回から反映されます。")


def decide(client, body: dict) -> None:
    user, channel = body["user"]["id"], body["channel"]["id"]
    message, action = body["message"], body["actions"][0]
    thread = message.get("thread_ts") or message["ts"]
    if not _allowed(client, channel, user):
        return
    with _lock:
        token = action["value"]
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
            result = f"全体の「{schedules.NAMES[plan.name]}」を変更しました。{status}"
        else:
            return
    replies.reply(client, channel, thread, result)
