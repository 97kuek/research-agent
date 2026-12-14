"""実験の実行状態。報告を配送できたかどうかは別に扱う。"""

from enum import StrEnum


class Status(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"


def classify(code: int | None, *, started: bool, stopped: bool, interrupted: bool) -> Status:
    if code is None and not interrupted:
        return Status.RUNNING if started else Status.PENDING
    if stopped:
        return Status.STOPPED
    return Status.COMPLETED if code == 0 else Status.FAILED
