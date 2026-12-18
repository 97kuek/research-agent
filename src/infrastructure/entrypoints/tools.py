"""両 CLI にその依頼で使える機能を示し、返された操作を一度だけ解釈する。"""

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime

from slack_sdk import WebClient

from ...application.ports import ModelResult
from ...application.request import Request
from ...domain.schedule import BUILTINS, DIRECTIVE, JOB_ID, ChannelJob, JobAction, Schedule
from ..cli import runner
from ..settings import prompts
from ..slack import channels, handoff, research_history, schedules
from ..storage.jobs import Jobs
from . import builtin_jobs, channel_jobs, feedback, operations, schedule

log = logging.getLogger(__name__)
HISTORY = operations.DIRECTIVE + "history "
LOOKUPS = {operations.DIRECTIVE + "jobs." + action: action for action in ("update", "cancel", "pause", "resume")}


@dataclass
class Tools:
    client: WebClient
    store: Jobs
    model: str | None
    effort: str | None
    builtins: dict[str, Schedule]
    action_token: str | None = field(default=None, repr=False)
    started: datetime | None = None

    def prepare(self, request: Request) -> None:
        if not channels.authorized(request.channel, request.user):
            return
        self.started = datetime.now()
        if request.profile.is_research:
            request.add_instructions(prompts.research["overview"])
        request.add_instructions(prompts.workflow["feedback"])
        if request.profile.research_history and self.action_token:
            request.add_instructions(prompts.HISTORY_HINT)
        if request.profile.operations:
            request.add_instructions(operations.instructions(self.builtins))
            request.add_instructions(prompts.workflow["diagnostics"])
        request.add_instructions(prompts.workflow["jobs"].replace("$timezone", time.strftime("%Z")))

    def answer(self, request: Request, text: str, question: str) -> ModelResult | None:
        if not text.startswith((operations.DIRECTIVE, DIRECTIVE)):
            return None
        if not self.started or not request.user or not channels.authorized(request.channel, request.user):
            request.trace.failure_stage = "tool"
            return ModelResult("この依頼では運用情報や定期実行を操作できません。", failed=True)
        # 旧セッションの出力も同じ検証経路に通す。
        if text.startswith(operations.DIRECTIVE + "builtin "):
            text = DIRECTIVE + text.removeprefix(operations.DIRECTIVE + "builtin ")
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
            if text.startswith(operations.DIRECTIVE + "issue "):
                return feedback.issue(self.store, request, text.removeprefix(operations.DIRECTIVE + "issue "), question, "release_check" in self.builtins)
            if text.startswith(operations.DIRECTIVE + "feedback "):
                return feedback.draft(self.client, request, text.removeprefix(operations.DIRECTIVE + "feedback "))
            if text.startswith(HISTORY):
                return self._history(request, text.removeprefix(HISTORY), question)
            if text == channel_jobs.OVERVIEW and request.user:
                result, request.reply_file = channel_jobs.research_report(self.client, request.channel, request.user, request.profile)
                return ModelResult(result)
            if not request.profile.operations:
                raise PermissionError
            result, request.reply_file = operations.read(self.client, self.store, request.channel, self.builtins, text,
                                                         target=request.target, question=question, request=request)
            return ModelResult(result)
        except PermissionError:
            if text == channel_jobs.OVERVIEW:
                return ModelResult("このチャンネルの権限と専用の研究作業場を確認してください。", failed=True)
            return ModelResult("運用チャンネルの指定とアプリの参加、利用できる機能を確認してください。", failed=True)
        except Exception as error:
            log.warning("could not read tool data (%s)", type(error).__name__)
            if text == channel_jobs.OVERVIEW:
                return ModelResult("研究レポートを作成できません。作業場と実験台帳の状態を確認してください。", failed=True)
            if text.startswith(operations.DIRECTIVE + "issue "):
                return ModelResult("公式 Issue を確認できません。番号と公開状態を確認し、時間をおいてお試しください。", failed=True)
            if text.startswith(operations.DIRECTIVE + "feedback "):
                return ModelResult("下書きの表示を確認できませんでした。GitHub には投稿していません。", failed=True)
            if text.startswith(HISTORY):
                return ModelResult("Slack の検索結果を確認できませんでした。", failed=True)
            return ModelResult("運用情報を取得できませんでした。定期実行の設定は変更していません。", failed=True)

    def _history(self, request: Request, query: str, question: str) -> ModelResult:
        if not request.profile.research_history or not self.action_token:
            return ModelResult("この依頼ではチャンネルの履歴検索を利用できません。", failed=True)
        if not query.isprintable() or DIRECTIVE in query or operations.DIRECTIVE in query:
            return ModelResult("検索語を確認してください。", failed=True)
        posts = research_history.retrieve(self.client, request.channel, request.thread_ts, request.ts, query,
                                          channels.ALLOWED_USER_IDS, self.action_token, trace=request.trace)
        if posts is None:
            return ModelResult("Slack の過去の投稿を検索できませんでした。", failed=True)
        if not posts:
            return ModelResult("このチャンネルのほかのスレッドに、該当する投稿は見つかりませんでした。")
        answer = runner.interpret(request.target, question, posts, prompts.workflow["history_answer"], request=request)
        if answer.startswith((DIRECTIVE, operations.DIRECTIVE)):
            return ModelResult("検索結果から別の操作は実行できません。", failed=True)
        return ModelResult(answer)

    def _select(self, request: Request, question: str, jobs: list[ChannelJob], intent: str) -> JobAction | ModelResult:
        if not jobs:
            return ModelResult("このチャンネルであなたが登録した定期実行はありません。", failed=True)
        entries = [{"id": job.id, "at": job.schedule.at, "weekday": job.schedule.weekday, "paused": job.paused, "task": job.task[:160]} for job in jobs]
        instructions = prompts.workflow["select_job"].replace("$action", intent)
        # 「そのうち朝の方」など、直前の聞き返しへの回答を同じスレッド内で解決する。
        history = handoff.transcript(self.client, request) if request.thread_ts != request.ts else ""
        if history:
            question = history + "\n\n" + prompts.workflow["current_request"] + "\n" + question
        answer = runner.interpret(request.target, question, entries, instructions, request=request)
        if not answer.startswith((DIRECTIVE, operations.DIRECTIVE)):
            return ModelResult(answer)
        # 予定の本文を読んだ後で、別の操作に切り替えることはできない。
        action = JobAction.parse(answer)
        if action.action != intent or action.id not in {job.id for job in jobs} or operations.DIRECTIVE in answer:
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
                if action.id in BUILTINS:
                    return builtin_jobs.propose(self.client, request, action)
                # 履歴や添付から推測した ID で直接変更しない。自然言語での指定は _select で照合する。
                if action.id and JOB_ID.findall(question) != [action.id]:
                    return ModelResult("今回の投稿で対象の予定を確認できませんでした。予定の ID か内容を教えてください。", failed=True)
                jobs = self.store.registered(request.channel, request.user, job_id=action.id) if action.id else []
            if action.action == "list":
                operator = request.profile.operations and operations.can_deliver(self.client, request.channel)
                return ModelResult(schedules.listing(self.client, self.store, self.builtins, channel=request.channel, owner=request.user,
                                                     paused=schedule.paused, show_results=operator, workspace=request.profile.work_dir if request.profile.is_research else None))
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
