"""Slack のメンションで登録した定期実行。登録者と作業場を起動時と投稿前に照合する。"""

import hashlib
import json
import logging
import time
from dataclasses import replace
from datetime import datetime

from ...application.ports import ModelResult
from ...application.request import Request
from ...domain.models import DEFAULT_MODEL
from ...domain.profile import Profile, normalize, select_entry
from ...domain.schedule import DIRECTIVE, ChannelJob, JobAction, Schedule
from ..cli import runner, toolsets
from ..settings import prompts
from ..settings.config import ALLOWED_USER_IDS
from ..settings.models import catalog
from ..slack import replies
from ..storage import profiles, research
from ..storage.jobs import Jobs
from . import operations

log = logging.getLogger(__name__)


def _profile(client, channel: str, owner: str) -> Profile:
    if owner not in ALLOWED_USER_IDS or not channel.startswith(("C", "G")):
        raise PermissionError
    info = client.conversations_info(channel=channel)["channel"]
    if info.get("is_archived") or info.get("is_member") is False:
        raise PermissionError
    names = {normalize(info[k]) for k in ("name", "name_normalized") if info.get(k)}
    entry = select_entry(names, profiles.entries())
    if not entry or not entry.get("work_dir"):
        raise PermissionError
    return profiles.load(entry["profile"], entry)


def _when(schedule: Schedule) -> str:
    days = f"毎週{schedule.weekday}曜" if schedule.weekday else "毎日"
    return f"{days} {schedule.at}（{time.strftime('%Z')}）"


def _describe(store: Jobs, job: ChannelJob) -> str:
    last = "まだ実行していません"
    if record := store.last_result(job.id):
        slot, status = record
        label = {"running": "実行中", "unknown": "結果不明", "failed": "失敗", "success": "完了"}[status]
        last = f"前回 {slot.replace('T', ' ')} {label}"
    return f"`{job.id}` {_when(job.schedule)}　{job.task[:100]}\n次回 {job.schedule.next_after(datetime.now()):%m月%d日 %H:%M}　{last}"


class ChannelJobs:
    """このターンで本人に提示した予定と、変更前の定義を対応させる。"""

    def __init__(self, client, store: Jobs, model: str | None, effort: str | None, builtins: dict[str, Schedule]):
        self.model = model
        self.effort = effort
        self.client = client
        self.store = store
        self.visible: dict[str, ChannelJob] | None = None
        self.builtins = builtins

    def _builtins(self) -> list[str]:
        names = {"nightly_review": "研究メモの棚卸し", "usage_dashboard": "利用ダッシュボード"}
        return [f"{names[name]}　{_when(schedule)}" for name, schedule in self.builtins.items() if name in names]

    def prepare(self, request: Request) -> None:
        if not request.user or request.user not in ALLOWED_USER_IDS or not request.channel.startswith(("C", "G")):
            return
        if request.profile.operations:
            request.add_instructions(operations.summary(self.store))
            request.add_instructions(prompts.workflow["builtins"] + json.dumps(self._builtins(), ensure_ascii=False))
            if "usage_dashboard" in self.builtins:
                request.add_instructions(prompts.workflow["dashboard_now"])
        try:
            jobs = self.store.registered(request.channel, request.user)
        except Exception as error:
            log.warning("could not load scheduled jobs (%s)", type(error).__name__)
            return
        self.visible = {job.id: job for job in jobs}
        entries = [{"id": job.id, "at": job.schedule.at, "weekday": job.schedule.weekday, "task": job.task[:160]} for job in jobs]
        request.add_instructions(prompts.workflow["jobs"].replace("$timezone", time.strftime("%Z")) + json.dumps(entries, ensure_ascii=False))

    def manage(self, request: Request, text: str) -> ModelResult:
        if self.visible is None or not request.user:
            return ModelResult("この依頼では定期実行の設定を操作できません。", failed=True)
        try:
            action = JobAction.parse(text)
        except (TypeError, ValueError, RecursionError):
            return ModelResult("設定は変更していません。実行する内容と時刻、変更の場合は対象の予定を確認してください。")
        try:
            return ModelResult(self._apply(request, request.user, action))
        except PermissionError:
            if action.action == "run":
                return ModelResult("利用ダッシュボードを出せませんでした。運用チャンネルの指定とアプリの参加、週次配信の設定を確認してください。", failed=True)
            return ModelResult("参加中のチャンネルと作業場を確認できないため、定期実行を設定できませんでした。", failed=True)
        except Exception as error:
            log.warning("could not manage scheduled job (%s)", type(error).__name__)
            if action.action == "run":
                return ModelResult("利用ダッシュボードを作成できませんでした。定期配信の予定は変更していません。", failed=True)
            return ModelResult("定期実行の設定を確認できませんでした。", failed=True)

    def _apply(self, request: Request, owner: str, action: JobAction) -> str:
        channel = request.channel
        if action.action == "run":
            if not request.profile.operations or action.id not in self.builtins:
                raise PermissionError
            text, attachment = operations.report(self.store, datetime.now(), live=True)
            if not operations.can_deliver(self.client, channel) or owner not in ALLOWED_USER_IDS:
                raise PermissionError
            request.reply_file = attachment
            return text
        if action.action == "list":
            lines = [_describe(self.store, job) for job in self.store.registered(channel, owner)]
            if request.profile.operations and self.builtins:
                lines += ["組み込みの定期実行", *self._builtins()]
            return "\n".join(lines) if lines else "このチャンネルであなたが登録した定期実行はありません。"
        now = datetime.now()
        if action.action == "create" and action.task and action.schedule:
            profile = _profile(self.client, channel, owner)
            if profile.name != request.profile.name or profile.work_dir.resolve() != request.profile.work_dir.resolve():
                raise PermissionError
            job_id = hashlib.sha256(f"{channel}:{owner}:{request.ts}".encode()).hexdigest()[:12]
            job = ChannelJob(job_id, channel, owner, profile.name, str(profile.work_dir.resolve()), action.schedule,
                             action.task, self.model, self.effort, now)
            if not self.store.register(job):
                return "この投稿からはすでに登録済みのため、重複して登録しませんでした。"
        else:
            before = (self.visible or {}).get(action.id or "")
            if not before or before.channel != channel or before.owner != owner:
                return "対象の予定が見つかりません。どの定期実行を変更しますか？"
            conflict = "この予定はすでに変更されています。最新の予定を確認してください。"
            if action.action == "cancel":
                if not self.store.change(before, None):
                    return conflict
                return f"「{before.task[:100]}」の定期実行を解除しました。すでに始まった処理は続きます。"
            _current(self.client, before)
            job = replace(before, task=action.task or before.task, schedule=action.schedule or before.schedule, created=now)
            if not self.store.change(before, job):
                return conflict
        next_slot = job.schedule.next_after(now)
        return f"{_when(job.schedule)}にこのチャンネルで「{job.task[:100]}」を実行します。\n次回は {next_slot:%Y年%m月%d日 %H:%M} です。"


def _current(client, job: ChannelJob) -> Profile:
    profile = _profile(client, job.channel, job.owner)
    if profile.name != job.profile or str(profile.work_dir.resolve()) != job.work_dir:
        raise PermissionError
    return profile


def execute(client, store: Jobs, job: ChannelJob, slot: datetime) -> None:
    if not store.current(job):
        return
    profile = _current(client, job)
    model = job.model or profile.model or DEFAULT_MODEL
    target = catalog.current()[model]
    profile = toolsets.for_turn(profile, target, report=False)
    context = prompts.executor["scheduled_job"]["instructions"].format(
        owner=job.owner, channel=job.channel, slot=slot.strftime("%Y-%m-%d %H:%M") + " " + time.strftime("%Z"))
    prompt = job.task
    if profile.operations:
        context += "\n\n" + operations.summary(store)
    if profile.is_research and (context_text := research.Notes(profile, job.channel, job.owner).prompt_context()):
        prompt += "\n\n" + context_text
    profile = replace(profile, prompt=profile.prompt + "\n\n" + context, effort=job.effort or profile.effort)
    result = runner.run_scheduled(prompt, model, profile)
    if result.failed:
        raise RuntimeError("定期実行のモデル呼び出しに失敗しました")
    text = result.text.strip()
    if DIRECTIVE in text:
        raise ValueError("定期実行からの登録はできません")
    if text and text != "%%NO_REPLY%%":
        current = _current(client, job)
        if profile.operations and not current.operations:
            raise PermissionError
        if store.current(job):
            replies.reply(client, job.channel, None, text)
