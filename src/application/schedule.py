"""実行権を先に記録し、各ジョブの失敗や中断を他のジョブから切り離す。"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Protocol

from ..domain.schedule import Delivery, Schedule

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Job:
    id: str
    schedule: Schedule
    execute: Callable[[datetime], Delivery | None]
    created: datetime | None = None


class Runs(Protocol):
    def latest(self) -> dict[str, str]: ...
    def claim(self, job_id: str, slot: str) -> bool: ...
    def finish(self, job_id: str, slot: str, error: str | None, delivery: Delivery | None = None) -> None: ...


def _run(job: Job, slot: datetime, runs: Runs) -> None:
    key = slot.isoformat(timespec="minutes")
    try:
        if not runs.claim(job.id, key):
            return
        try:
            delivery = job.execute(slot)
        except Exception as error:
            # 利用者の依頼や API の応答をログや履歴に残さない。
            runs.finish(job.id, key, type(error).__name__)
            log.warning("scheduled job failed id=%s slot=%s (%s)", job.id, key, type(error).__name__)
        else:
            runs.finish(job.id, key, None, delivery)
            log.info("scheduled job completed id=%s slot=%s", job.id, key)
    except Exception as error:
        log.error("could not record scheduled job id=%s slot=%s (%s)", job.id, key, type(error).__name__)


def run_due(jobs: Iterable[Job], now: datetime, runs: Runs, submit: Callable[[Callable[[], None]], None]) -> None:
    latest = runs.latest()
    for job in jobs:
        slot = job.schedule.latest(now)
        if job.created and slot <= job.created:
            continue
        if latest.get(job.id, "") < slot.isoformat(timespec="minutes"):
            submit(partial(_run, job, slot, runs))
