"""Slack のメンションで登録した定期実行。登録者と作業場を起動時と投稿前に照合する。"""

import hashlib
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from ...application.ports import ModelResult
from ...application.request import Request
from ...domain.profile import Profile
from ...domain.review import REVIEW_DIRECTIVE
from ...domain.schedule import DIRECTIVE, ChannelJob, Delivery, JobAction, Schedule
from ..cli import runner, toolsets
from ..settings import prompts
from ..settings.models import catalog
from ..slack import channels, dashboard, overview, replies, schedules
from ..storage import experiments, overview as progress, profiles, research
from ..storage.jobs import Jobs
from . import operations


def _profile(client, channel: str, owner: str) -> Profile:
    if not channels.authorized(channel, owner):
        raise PermissionError
    entry = channels.current_entry(client, channel)
    if not entry or not entry.get("work_dir"):
        raise PermissionError
    return profiles.load(entry["profile"], entry)


OVERVIEW = operations.DIRECTIVE + "overview"


def research_report(client, channel: str, user: str, profile: Profile):
    work = profile.work_dir.resolve()

    def validate():
        current = _profile(client, channel, user)
        if not profile.is_research or not current.is_research or current.work_dir.resolve() != work:
            raise PermissionError
        # 研究メモは作業場単位。台帳にまだ記録のない共有作業場も除外する。
        if sum(1 for _, item in profiles.entries() if item.get("work_dir")
               and work == Path(item["work_dir"]).expanduser().resolve()) != 1:
            raise PermissionError

    validate()
    report = overview.render(progress.snapshot(work, channel, experiments.load()))
    validate()
    return report


def read_tool(client, store: Jobs, channel: str, user: str, profile: Profile, active: dict[str, Schedule],
              text: str, question: str, *, request: Request | None = None):
    """両方の入口で同じ権限を確認する。本人の診断情報は対話時だけ渡す。"""
    if text == OVERVIEW:
        return research_report(client, channel, user, profile)
    if not profile.operations or not profile.target:
        raise PermissionError
    return operations.read(client, store, channel, active, text, target=profile.target, question=question, request=request)


def change(client, store: Jobs, request: Request, action: JobAction, before: ChannelJob | None,
           model: str | None, effort: str | None) -> ModelResult:
    channel, owner = request.channel, request.user
    if not owner:
        raise PermissionError
    now = datetime.now()
    if action.action == "create" and action.task and action.schedule:
        profile = _profile(client, channel, owner)
        if profile.name != request.profile.name or profile.work_dir.resolve() != request.profile.work_dir.resolve():
            raise PermissionError
        job_id = hashlib.sha256(f"{channel}:{owner}:{request.ts}".encode()).hexdigest()[:12]
        job = ChannelJob(job_id, channel, owner, profile.name, str(profile.work_dir.resolve()), action.schedule,
                         action.task, model, effort, now)
        if not store.register(job):
            return ModelResult("この投稿からはすでに登録済みのため、重複して登録しませんでした。", failed=True)
    else:
        if not before or before.channel != channel or before.owner != owner:
            return ModelResult("対象の予定が見つかりません。どの定期実行を変更しますか？", failed=True)
        _current(client, before)
        conflict = ModelResult("この予定はすでに変更されています。最新の予定を確認してください。", failed=True)
        if action.action == "cancel":
            if not store.change(before, None):
                return conflict
            return ModelResult(f"「{before.task[:100]}」の定期実行を解除しました。すでに始まった処理は続きます。")
        timing, paused = action.apply(before.schedule, before.paused)
        job = replace(before, task=action.task or before.task, schedule=timing, paused=paused, created=now)
        if not store.change(before, job):
            return conflict
    if job.paused:
        return ModelResult(f"「{job.task[:100]}」は停止中です。再開後は{schedules.when(job.schedule)}に実行します。")
    next_slot = job.schedule.next_after(now)
    return ModelResult(f"{schedules.when(job.schedule)}にこのチャンネルで「{job.task[:100]}」を実行します。\n次回は {next_slot:%Y年%m月%d日 %H:%M} です。")


def _current(client, job: ChannelJob) -> Profile:
    profile = _profile(client, job.channel, job.owner)
    if profile.name != job.profile or str(profile.work_dir.resolve()) != job.work_dir:
        raise PermissionError
    return profile


def execute(client, store: Jobs, job: ChannelJob, slot: datetime, *, builtins: dict[str, Schedule] | None = None) -> Delivery:
    if job.paused or not store.current(job):
        return Delivery.NO_TARGET
    profile = _current(client, job)
    model = job.model or profile.model or catalog.default()
    target = catalog.current()[model]
    profile = toolsets.for_turn(profile, target, role="scheduled")
    context = prompts.executor["scheduled_job"]["instructions"].format(
        owner=job.owner, channel=job.channel, slot=slot.strftime("%Y-%m-%d %H:%M") + " " + time.strftime("%Z"))
    prompt = job.task
    active = builtins or {}
    if guide := operations.instructions(profile, active):
        context += "\n\n" + guide
    if notes := research.execution_notes(profile, job.channel, job.owner):
        notes = research.initial_notes(profile, notes)
        if any(notes.values()):
            prompt += "\n\n" + research.prompt_context(notes)
    profile = replace(profile, prompt=profile.prompt + "\n\n" + context, effort=job.effort or profile.effort)
    result = runner.run_scheduled(prompt, model, profile)
    if result.failed:
        raise RuntimeError("定期実行のモデル呼び出しに失敗しました")
    text = result.text.strip()
    if text.startswith(DIRECTIVE):
        raise ValueError("定期実行からの登録はできません")
    attachment = None
    if text.startswith(operations.DIRECTIVE):
        if not store.current(job):
            return Delivery.NO_TARGET
        text, attachment = read_tool(client, store, job.channel, job.owner, profile, active, text, job.task)
    if REVIEW_DIRECTIVE in text:
        raise ValueError("振り返りの内部データは定期投稿できません")
    if text and text != "%%NO_REPLY%%":
        current = _current(client, job)
        if profile.operations and not current.operations:
            raise PermissionError
        if store.current(job):
            try:
                if attachment:
                    dashboard.send(client, job.channel, None, text, attachment)
                else:
                    replies.reply(client, job.channel, None, text)
            except (TimeoutError, ConnectionError):
                return Delivery.UNKNOWN
            return Delivery.DELIVERED
        return Delivery.NO_TARGET
    return Delivery.SILENT
