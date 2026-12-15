"""定期実行の予定。時刻はすべて assistant の現地時刻で比較する。"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

DAYS = "月火水木金土日"


class Delivery(StrEnum):
    DELIVERED = "delivered"
    NO_TARGET = "no_target"
    SILENT = "silent"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Schedule:
    at: str
    weekday: str | None = None

    def __post_init__(self):
        if not isinstance(self.at, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", self.at, re.ASCII):
            raise ValueError("時刻は HH:MM で指定してください")
        if self.weekday is not None and self.weekday not in tuple(DAYS):
            raise ValueError("曜日は月〜日の一文字で指定してください")

    def next_after(self, now: datetime) -> datetime:
        return self.latest(now) + timedelta(days=7 if self.weekday else 1)

    def latest(self, now: datetime) -> datetime:
        """停止中に複数の予定を過ぎた場合も、最新の1回だけを候補にする。"""
        hour, minute = map(int, self.at.split(":"))
        slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot > now:
            slot -= timedelta(days=1)
        if self.weekday:
            slot -= timedelta(days=(slot.weekday() - DAYS.index(self.weekday)) % 7)
        return slot


@dataclass(frozen=True)
class ChannelJob:
    id: str
    channel: str
    owner: str
    profile: str
    work_dir: str
    schedule: Schedule
    task: str
    model: str | None
    effort: str | None
    created: datetime
    paused: bool = False


def review_id(workspace: str) -> str:
    """作業場名を実行履歴やログに出さず、チャンネル名が変わっても同じ予定を使う。"""
    return "nightly_review:" + hashlib.sha256(workspace.encode()).hexdigest()[:20]


BUILTINS = ("nightly_review", "usage_dashboard", "release_check")
DIRECTIVE = "[[job]]"
JOB_ID = re.compile(r"\b[a-f0-9]{12}\b", re.ASCII)


@dataclass(frozen=True)
class JobAction:
    """会話で選べる変更だけを受け付ける。実行権限、投稿先、登録者は変更できない。"""

    action: str
    id: str | None = None
    schedule: Schedule | None = None
    task: str | None = None
    keep_weekday: bool = False

    def apply(self, current: Schedule, paused: bool) -> tuple[Schedule, bool]:
        timing = self.schedule or current
        if self.keep_weekday:
            timing = Schedule(timing.at, current.weekday)
        return timing, {"pause": True, "resume": False}.get(self.action, paused)

    @classmethod
    def parse(cls, text: str) -> "JobAction":
        if not text.startswith(DIRECTIVE):
            raise ValueError
        data = json.loads(text.removeprefix(DIRECTIVE))
        if not isinstance(data, dict):
            raise TypeError
        action = data.pop("action", None)
        if action == "list" and not data:
            return cls(action)
        job_id = None
        if action in ("cancel", "update", "pause", "resume", "reset"):
            job_id = data.pop("id", None)
            if not isinstance(job_id, str) or not (JOB_ID.fullmatch(job_id) or job_id in BUILTINS):
                raise ValueError
            if job_id in BUILTINS and (action == "cancel" or "task" in data):
                raise ValueError
            if action == "reset" and job_id not in BUILTINS:
                raise ValueError
            if action in ("cancel", "pause", "resume", "reset") and not data:
                return cls(action, job_id)
        if action not in ("update", "create") or not data or data.keys() - {"at", "weekday", "task"}:
            raise ValueError
        task = data.get("task")
        if "task" in data or action == "create":
            if not isinstance(task, str) or not task.strip() or len(task) > 2000 or DIRECTIVE in task:
                raise ValueError
            task = task.strip()
        timing = None
        if action == "create" or "at" in data or "weekday" in data:
            if "at" not in data or (action == "create" and "weekday" not in data):
                raise ValueError
            timing = Schedule(data["at"], data.get("weekday"))
        return cls(action, job_id, timing, task, timing is not None and "weekday" not in data)
