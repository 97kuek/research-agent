"""両 CLI にその依頼で使える機能を示し、返された操作を一度だけ解釈する。"""

import json
import logging
import time
from dataclasses import dataclass

from slack_sdk import WebClient

from ...application.ports import ModelResult
from ...application.request import Request
from ...domain.schedule import DIRECTIVE, ChannelJob, JobAction, Schedule
from ..settings import prompts
from ..slack import channels, schedules
from ..storage.jobs import Jobs
from . import channel_jobs, operations

log = logging.getLogger(__name__)


@dataclass
class Tools:
    client: WebClient
    store: Jobs
    model: str | None
    effort: str | None
    builtins: dict[str, Schedule]
    visible: dict[str, ChannelJob] | None = None
    operator: bool = False

    def prepare(self, request: Request) -> None:
        if not channels.authorized(request.channel, request.user):
            return
        if request.profile.operations:
            try:
                if operations.can_deliver(self.client, request.channel):
                    request.add_instructions(operations.instructions(self.store, self.builtins))
                    self.operator = True
            except Exception as error:
                log.warning("could not verify operations channel (%s)", type(error).__name__)
                request.add_instructions(prompts.workflow["operations_unavailable"])
        try:
            jobs = self.store.registered(request.channel, request.user)
        except Exception as error:
            log.warning("could not load scheduled jobs (%s)", type(error).__name__)
            return
        self.visible = {job.id: job for job in jobs}
        entries = [{"id": job.id, "at": job.schedule.at, "weekday": job.schedule.weekday, "task": job.task[:160]} for job in jobs]
        request.add_instructions(prompts.workflow["jobs"].replace("$timezone", time.strftime("%Z")) + json.dumps(entries, ensure_ascii=False))

    def answer(self, request: Request, text: str) -> ModelResult | None:
        if operations.DIRECTIVE in text:
            result = self._read(request, text)
            if result.failed:
                request.trace.failure_stage = "tool"
            return result
        if DIRECTIVE in text:
            result = self._schedule(request, text)
            if result.failed:
                request.trace.failure_stage = "schedule"
            return result
        return None

    def _read(self, request: Request, text: str) -> ModelResult:
        try:
            if not self.operator or not channels.authorized(request.channel, request.user):
                raise PermissionError
            result, request.reply_file = operations.read(self.client, self.store, request.channel, self.builtins, text)
            return ModelResult(result)
        except PermissionError:
            return ModelResult("運用チャンネルの指定とアプリの参加、利用できる機能を確認してください。", failed=True)
        except Exception as error:
            log.warning("could not read operations data (%s)", type(error).__name__)
            return ModelResult("運用情報を取得できませんでした。定期実行の設定は変更していません。", failed=True)

    def _schedule(self, request: Request, text: str) -> ModelResult:
        if self.visible is None or not request.user or not channels.authorized(request.channel, request.user):
            return ModelResult("この依頼では定期実行の設定を操作できません。", failed=True)
        try:
            action = JobAction.parse(text)
        except (TypeError, ValueError, RecursionError):
            return ModelResult("設定は変更していません。実行する内容と時刻、変更の場合は対象の予定を確認してください。")
        try:
            if action.action == "list":
                active = self.builtins if self.operator else {}
                return ModelResult(schedules.listing(self.client, self.store, active, channel=request.channel, owner=request.user))
            before = self.visible.get(action.id or "")
            return ModelResult(channel_jobs.change(self.client, self.store, request, action, before, self.model, self.effort))
        except PermissionError:
            return ModelResult("参加中のチャンネルと作業場を確認できないため、定期実行を設定できませんでした。", failed=True)
        except Exception as error:
            log.warning("could not manage scheduled job (%s)", type(error).__name__)
            return ModelResult("定期実行の設定を確認できませんでした。", failed=True)
