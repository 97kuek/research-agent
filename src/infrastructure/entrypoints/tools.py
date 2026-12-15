"""両 CLI にその依頼で使える機能を示し、返された操作を一度だけ解釈する。"""

import logging
import time
from dataclasses import dataclass
from datetime import datetime

from slack_sdk import WebClient

from ...application.ports import ModelResult
from ...application.request import Request
from ...domain.schedule import DIRECTIVE, ChannelJob, JobAction, Schedule
from ..cli import runner
from ..settings import prompts
from ..slack import channels, handoff, schedules
from ..storage.jobs import Jobs
from . import channel_jobs, operations

log = logging.getLogger(__name__)
LOOKUPS = {operations.DIRECTIVE + "jobs." + action: action for action in ("update", "cancel")}


@dataclass
class Tools:
    client: WebClient
    store: Jobs
    model: str | None
    effort: str | None
    builtins: dict[str, Schedule]
    started: datetime | None = None

    def prepare(self, request: Request) -> None:
        if not channels.authorized(request.channel, request.user):
            return
        self.started = datetime.now()
        if request.profile.operations:
            request.add_instructions(operations.instructions(self.builtins))
        request.add_instructions(prompts.workflow["jobs"].replace("$timezone", time.strftime("%Z")))

    def answer(self, request: Request, text: str, question: str) -> ModelResult | None:
        if operations.DIRECTIVE not in text and DIRECTIVE not in text:
            return None
        if not self.started or not request.user or not channels.authorized(request.channel, request.user):
            request.trace.failure_stage = "tool"
            return ModelResult("この依頼では運用情報や定期実行を操作できません。", failed=True)
        if text in LOOKUPS or operations.DIRECTIVE not in text:
            result = self._schedule(request, text, question)
            if result.failed:
                request.trace.failure_stage = "schedule"
            return result
        result = self._read(request, text, question)
        if result.failed:
            request.trace.failure_stage = "tool"
        return result

    def _read(self, request: Request, text: str, question: str) -> ModelResult:
        try:
            if not request.profile.operations:
                raise PermissionError
            result, request.reply_file = operations.read(self.client, self.store, request.channel, self.builtins, text,
                                                         target=request.target, question=question, request=request)
            return ModelResult(result)
        except PermissionError:
            return ModelResult("運用チャンネルの指定とアプリの参加、利用できる機能を確認してください。", failed=True)
        except Exception as error:
            log.warning("could not read operations data (%s)", type(error).__name__)
            return ModelResult("運用情報を取得できませんでした。定期実行の設定は変更していません。", failed=True)

    def _select(self, request: Request, question: str, jobs: list[ChannelJob], intent: str) -> JobAction | ModelResult:
        if not jobs:
            return ModelResult("このチャンネルであなたが登録した定期実行はありません。", failed=True)
        entries = [{"id": job.id, "at": job.schedule.at, "weekday": job.schedule.weekday, "task": job.task[:160]} for job in jobs]
        instructions = prompts.workflow["select_job"].replace("$action", intent)
        # 「そのうち朝の方」など、直前の聞き返しへの回答を同じスレッド内で解決する。
        history = handoff.transcript(self.client, request.channel, request.thread_ts, None, request.ts) if request.thread_ts != request.ts else ""
        if history:
            question = history + "\n\n" + prompts.workflow["current_request"] + "\n" + question
        answer = runner.interpret(request.target, question, entries, instructions, request=request)
        if DIRECTIVE not in answer and operations.DIRECTIVE not in answer:
            return ModelResult(answer)
        # 予定の本文を読んだ後で、別の操作に切り替えることはできない。
        action = JobAction.parse(answer)
        if action.action != intent or operations.DIRECTIVE in answer:
            raise ValueError
        return action

    def _schedule(self, request: Request, text: str, question: str) -> ModelResult:
        try:
            if intent := LOOKUPS.get(text):
                jobs = self.store.registered(request.channel, request.user)
                action = self._select(request, question, jobs, intent)
                if isinstance(action, ModelResult):
                    return action
            else:
                action = JobAction.parse(text)
                jobs = self.store.registered(request.channel, request.user) if action.id else []
            if action.action == "list":
                operator = request.profile.operations and operations.can_deliver(self.client, request.channel)
                return ModelResult(schedules.listing(self.client, self.store, self.builtins if operator else {},
                                                     channel=request.channel, owner=request.user))
            before = next((job for job in jobs if job.id == action.id), None)
            if before and self.started and before.created > self.started:
                return ModelResult("この予定はすでに変更されています。最新の予定を確認してください。", failed=True)
            return channel_jobs.change(self.client, self.store, request, action, before, self.model, self.effort)
        except (TypeError, ValueError, RecursionError):
            return ModelResult("設定は変更していません。実行する内容と時刻、変更の場合は対象の予定を確認してください。", failed=True)
        except PermissionError:
            return ModelResult("参加中のチャンネルと作業場を確認できないため、定期実行を設定できませんでした。", failed=True)
        except Exception as error:
            log.warning("could not manage scheduled job (%s)", type(error).__name__)
            return ModelResult("定期実行の設定を確認できませんでした。", failed=True)
