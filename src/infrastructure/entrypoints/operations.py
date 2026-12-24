"""会話と定期実行が共用する、運用チャンネルの読み取り専用ツールと週報。"""

import json
import logging
import sqlite3
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from slack_sdk.errors import SlackApiError

from ...application.dashboard import Week, compare
from ...application.request import Request
from ...application.trace import fingerprint, recent_requests
from ...domain.experiments import Status, activity
from ...domain.models import Model
from ...domain.profile import Profile, select_entry
from ...domain.schedule import DIRECTIVE as JOB_DIRECTIVE, Delivery, Schedule
from ..cli import health, runner, toolsets
from ..settings import prompts
from ..settings.models import catalog
from ..slack import channels, dashboard, overview, replies, schedules
from ..storage import approvals, experiments, overview as progress, profiles, research, threadstate, traces
from ..storage.jobs import Jobs

log = logging.getLogger(__name__)
DIRECTIVE = "[[tool]]"


def instructions(profile: Profile, active: dict[str, Schedule]) -> str:
    """会話と定期実行に共通の読み取り機能だけを案内する。"""
    parts = [prompts.research["overview"]] if profile.is_research else []
    if profile.operations:
        if profile.is_research and profile.role == "executor":
            parts.append(prompts.workflow["operations_help"])
        else:
            parts.append(prompts.workflow["tools"])
            if profile.role == "executor":
                parts.append(prompts.workflow["diagnostics"])
        if "usage_dashboard" in active:
            parts.append(prompts.workflow["dashboard_now"])
    return "\n\n".join(parts)


def read(client, store: Jobs, channel: str, active: dict[str, Schedule], text: str, *, target: Model, question: str,
         request: Request | None = None) -> tuple[str, list[dict] | None]:
    if not can_deliver(client, channel):
        raise PermissionError
    attachment = None
    if text == DIRECTIVE + "gpu":
        result = health.gpu(owners=request is not None)
        result = f"{datetime.now():%H:%M:%S} 時点のGPU使用状況\n{result}"
    elif text == DIRECTIVE + "inventory":
        result = schedules.listing(client, store, active)
    elif text == DIRECTIVE + "usage_dashboard" and "usage_dashboard" in active:
        result, attachment, _ = report(store, datetime.now(), live=True)
    else:
        if text == DIRECTIVE + "status":
            data = {"summary": summary(store), "builtins": schedules.builtins(store.last_results(), active)}
        elif request and request.channel == channel and text.startswith(DIRECTIVE):
            data = _diagnostics(store, active, text.removeprefix(DIRECTIVE), request)
        else:
            raise PermissionError
        result = runner.interpret(target, question, data, prompts.workflow["status_answer"], request=request)
        if result.startswith((DIRECTIVE, JOB_DIRECTIVE)):
            raise ValueError("運用状況の確認から別の操作はできません")
    if not can_deliver(client, channel):
        raise PermissionError
    return result, attachment


def _diagnostics(store: Jobs, active: dict[str, Schedule], name: str, request: Request) -> dict:
    """本人の依頼にだけ応じる。利用者 ID やファイル内容はモデルに渡さない。"""
    channel, user = request.channel, request.user
    if not user or not channels.authorized(channel, user) or not request.profile.operations:
        raise PermissionError
    if name == "environment":
        profile = request.profile
        return {"今回の実行先": request.target.backend, "研究用": profile.is_research,
                "ホストで直接実行": toolsets.runs_on_host(profile), "操作の承認規則": bool(profile.guard_file),
                "GPU": health.gpu(), **health.logins()}
    if name == "activity":
        counts = Counter(activity(record) for key, record in experiments.load().items()
                         if key.startswith(channel + ":") and record.get("user") == user and not record.get("notified")
                         and record.get("status") in (Status.PENDING, Status.RUNNING))
        return {"このチャンネルの本人の未完了依頼（順番待ちを含み、今回を除く）": threadstate.active_count(channel, user, request.ts),
                "本人の実験（開始待ち）": counts[Status.PENDING], "本人の実験（起動未確認）": counts["unconfirmed"],
                "本人の実験（実行中）": counts[Status.RUNNING]}
    if name == "request":
        thread = request.thread_ts if request.thread_ts != request.ts else None
        return {"範囲": "このスレッド" if thread else "このチャンネル",
                "本人の直近の依頼（新しい順）": recent_requests(traces.records(), channel, user, thread)}
    if name == "job_history":
        today = date.today()
        names = {key: schedules.label(key) for key in active}
        rows = store.history(channel, user, names, today - timedelta(days=13), today + timedelta(days=1))
        return {"今日を含む14日分の予定と実行結果": [(names.get(key, key), slot, schedules.RESULTS.get(status, "結果不明")) for key, slot, status in rows]}
    raise PermissionError


def _last_review(store: Jobs) -> str:
    last = max((item for key, item in store.last_results().items()
                if key.split(":")[0] == "nightly_review" and item[1] != "baseline"), default=None)
    if last and last[1] != "baseline":
        return f"{last[0]} {schedules.RESULTS.get(last[1], '結果不明')}"
    # 初回起動時の基準時刻だけでは、旧版で棚卸しを確認済みかどうか分からない。
    day = research.last_night().strip()
    return prompts.workflow["legacy_review"].format(day=date.fromisoformat(day)) if day else "none"


def _health(store: Jobs, now: float) -> str:
    try:
        data = store.monitor_state()
        if 0 <= now - data["checked"] <= 900:
            return json.dumps({"確認時刻": time.strftime("%m/%d %H:%M", time.localtime(data["checked"])),
                               **data["values"], "警告": data["issues"]}, ensure_ascii=False)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return prompts.workflow["health_unavailable"]


def summary(store: Jobs) -> str:
    now = time.time()
    try:
        counts = Counter()
        for key, record in experiments.load().items():
            status = activity(record)
            if status in (Status.PENDING, Status.RUNNING, "unconfirmed") and not record.get("notified"):
                counts[status] += 1
            elif status == Status.FAILED:
                # 通知後も識別子の末尾に依頼の Slack 時刻が残る。終了時刻とは異なる。
                if now - 86400 <= float(key.rsplit(":", 1)[-1]) <= now:
                    counts["interrupted" if record.get("exit_code") is None else "failed"] += 1
        return prompts.workflow["operations"].format(
            time=time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(now)),
            pending=counts[Status.PENDING], unconfirmed=counts["unconfirmed"], running=counts[Status.RUNNING],
            interrupted=counts["interrupted"], failed=counts["failed"], jobs=store.count_registered(),
            nightly=_last_review(store), health=_health(store, now),
        )
    except (OSError, ValueError, AttributeError, sqlite3.Error) as error:
        log.warning("could not read operations summary (%s)", type(error).__name__)
        return prompts.workflow["operations_unavailable"]


def _enabled(entry: dict | None) -> bool:
    return bool(entry and entry.get("operations") is True)


def can_deliver(client, channel: str) -> bool:
    return _enabled(channels.current_entry(client, channel))


def _week(week: Week, jobs: dict) -> dict:
    return {
        "開始日": week.start.isoformat(), "記録のある日数": len(week.days), "返信処理": week.outcomes,
        "失敗箇所": week.failures, "応答中央値": week.response_time, "実験": week.experiments, "定期実行": jobs,
        "自動報告の配信": week.report_summary, "自動報告の処理時間中央値": week.report_time, "承認・却下・追加投稿": week.intervention_summary,
        "モデル": {name: stats.summary() for name, stats in week.performance.items()},
    }


def weekly_summary(evidence: dict) -> str:
    try:
        return runner.interpret(catalog.resolve(), prompts.workflow["weekly"], evidence, prompts.common_instructions(), role="usage_dashboard")
    except Exception as error:
        log.warning("weekly summary failed (%s)", type(error).__name__)
        return "振り返りを生成できませんでした。「この週の内訳」で集計結果を確認できます。"


def _usage(store: Jobs, end: date):
    week, previous = compare(end, traces.records(), experiments.load().values())
    return week, previous, store.outcomes(week.start, end)


def _waiting(client, channel, user, work):
    from . import builtin_jobs

    items = sorted(approvals.waiting(channel, user, work), key=lambda pair: pair[1]["at"], reverse=True)
    waiting = []
    for thread, label in builtin_jobs.waiting(client, channel, user):
        url = replies.permalink(client, channel, thread) if len(waiting) < 5 else ""
        waiting.append((label, url))
    for thread, item in items:
        url = ""
        if len(waiting) < 5:
            messages = threadstate.get(thread).get("approval_messages", ())
            ts = next((m["ts"][0] for m in messages if m.get("ids") == [item["id"]] and m.get("ts")), None)
            if ts:
                url = replies.permalink(client, channel, ts)
        waiting.append((item["reason"], url))
    return waiting


def research_snapshot(client, channel: str, user: str, key: str, refs=(), *, sharing=False, personal=False) -> dict:
    def validate():
        current = channels.current_profile(client, channel, user)
        work = current.work_dir.resolve()
        if sharing and current.research_canvas != channel:
            raise PermissionError
        if not current.is_research or overview.scope(channel, work) != key:
            raise PermissionError
        if sum(1 for _, item in profiles.entries() if item.get("work_dir")
               and work == Path(item["work_dir"]).expanduser().resolve()) != 1:
            raise PermissionError
        return work

    work = validate()
    data = (progress.snapshot(work, channel, {}, include=lambda k: fingerprint(k) in refs)
            if refs else progress.snapshot(work, channel, experiments.load()))
    if personal and not sharing:
        data["waiting"] = _waiting(client, channel, user, work)
    validate()
    return data


def open_dashboard(client, store: Jobs, body: dict) -> None:
    channel, user = body["channel"]["id"], body["user"]["id"]
    if not channels.authorized(channel, user):
        return
    action = body["actions"][0]
    kind = action["action_id"]
    is_research = kind in (overview.LATEST, overview.DETAILS, overview.EVIDENCE)
    title = "研究の現在地" if is_research else "利用ダッシュボード"
    # Slack の操作が期限切れになる前に枠だけ開き、権限の確認後に内容を表示する。
    save = None
    opened = client.views_open(trigger_id=body["trigger_id"], view=dashboard.modal("読み込んでいます…", title))
    try:
        if is_research:
            key, *refs = action["value"].split("|")
            if bool(refs) != (kind == overview.EVIDENCE):
                raise PermissionError
            data = research_snapshot(client, channel, user, key, refs, personal=kind == overview.LATEST)
            changed = None
            if kind == overview.LATEST:
                changed, save = progress.differences(experiments.STATE_FILE.parent, f"view:{key}:{user}", data)
            view = overview.view(data, details=kind == overview.DETAILS, cited=len(refs), changed=changed, waiting=data.get("waiting"))
        else:
            now = datetime.now()
            live = kind == dashboard.LATEST
            end = now.date() + timedelta(days=1) if live else date.fromisoformat(action["value"])
            if (not live and end > now.date()) or not can_deliver(client, channel):
                raise PermissionError
            view = dashboard.view(*_usage(store, end), as_of=now if live else None)
    except PermissionError:
        save = None
        message = "この研究を開けません。チャンネルの権限と作業場を確認してください。" if is_research else "利用状況は運用チャンネルでのみ確認できます。"
        view = dashboard.modal(message, title)
    except Exception as error:
        save = None
        log.warning("could not open dashboard (%s)", type(error).__name__)
        view = dashboard.modal("読み込めませんでした。時間をおいて開き直してください。", title)
    try:
        client.views_update(view_id=opened["view"]["id"], view=view)
    except SlackApiError as error:
        # 削除済みの図などを Slack が拒否しても、条件と数値は読めるようにする。
        text = [b for b in view["blocks"] if b["type"] != "image"]
        if len(text) == len(view["blocks"]) or error.response.get("error") not in {"invalid_blocks", "invalid_arguments", "invalid_view_payload", "file_not_found"}:
            raise
        client.views_update(view_id=opened["view"]["id"], view={**view, "blocks": text})
    if save:
        save()


def report(store: Jobs, slot: datetime, *, live: bool = False) -> tuple[str, list[dict], str]:
    """定期配信は前日まで、今すぐの依頼は今日の途中までを含めて7日間集計する。"""
    end = slot.date() + timedelta(days=1) if live else slot.date()
    week, previous, jobs = _usage(store, end)
    text = dashboard.summary(week, previous, jobs, as_of=slot if live else None)
    review = ""
    if not live:
        if week.days or week.experiments or jobs:
            evidence = {"対象週": _week(week, jobs), "前週": _week(previous, store.outcomes(previous.start, week.start))}
            review = weekly_summary(evidence)
        else:
            review = "今週は集計できる記録がありません。"
    return text, dashboard.blocks(week, previous, None if live else end), review


def destinations(client) -> set[str]:
    entries = list(profiles.entries())
    if not any(_enabled(entry) for _, entry in entries):
        return set()
    return {c["id"] for c in channels.joined(client) if _enabled(select_entry(channels.names(c), entries))}


def publish(client, store: Jobs, slot: datetime) -> Delivery:
    """アプリが参加している運用チャンネルを送信直前に再確認する。"""
    recipients = destinations(client)
    if not recipients:
        return Delivery.NO_TARGET
    text, blocks, review = report(store, slot)
    posted = delivered = 0
    failed = uncertain = False
    for channel in recipients:
        try:
            if can_deliver(client, channel):
                parent = replies.post(client, channel, None, text, blocks)[0]
                posted += 1
                if can_deliver(client, channel):
                    replies.reply(client, channel, parent, review)
                    delivered += 1
        except (TimeoutError, ConnectionError):
            uncertain = True
        except Exception as error:
            log.warning("could not deliver usage dashboard (%s)", type(error).__name__)
            failed = True
    if uncertain:
        return Delivery.UNKNOWN
    if posted and delivered != len(recipients):
        return Delivery.PARTIAL
    if failed:
        raise RuntimeError("利用ダッシュボードを送信できなかったチャンネルがあります")
    return Delivery.DELIVERED if delivered else Delivery.NO_TARGET
