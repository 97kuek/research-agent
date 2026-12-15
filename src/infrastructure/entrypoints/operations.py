"""運用チャンネルに、全体の件数と棚卸しの実行状態だけを渡す。"""

import json
import logging
import sqlite3
import time
from collections import Counter
from datetime import date, datetime, timedelta

from ...application.dashboard import Week, compare
from ...domain.experiments import Status
from ...domain.profile import normalize, select_entry
from ..cli import runner
from ..settings import prompts
from ..slack import channels, dashboard, replies
from ..storage import experiments, profiles, research, traces
from ..storage.jobs import Jobs

log = logging.getLogger(__name__)


def _last_review(store: Jobs) -> str:
    last = store.last_result("nightly_review")
    if last and last[1] != "baseline":
        return " ".join(last)
    # 初回起動時の基準時刻だけでは、旧版で棚卸しを確認済みかどうか分からない。
    day = research.last_night().strip()
    return prompts.workflow["legacy_review"].format(day=date.fromisoformat(day)) if day else "none"


def _health(store: Jobs, now: float) -> str:
    try:
        data = json.loads(store.path.with_name("operations.json").read_text())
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
            status = record.get("status")
            if status in (Status.PENDING, Status.RUNNING) and not record.get("notified"):
                counts[status] += 1
            elif status == Status.FAILED:
                # 通知後も識別子の末尾に依頼の Slack 時刻が残る。終了時刻とは異なる。
                if now - 86400 <= float(key.rsplit(":", 1)[-1]) <= now:
                    counts["interrupted" if record.get("exit_code") is None else "failed"] += 1
        return prompts.workflow["operations"].format(
            time=time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(now)),
            pending=counts[Status.PENDING], running=counts[Status.RUNNING],
            interrupted=counts["interrupted"], failed=counts["failed"], jobs=store.count_registered(),
            nightly=_last_review(store), health=_health(store, now),
        )
    except (OSError, ValueError, AttributeError, sqlite3.Error) as error:
        log.warning("could not read operations summary (%s)", type(error).__name__)
        return prompts.workflow["operations_unavailable"]


def _enabled(channel: dict) -> bool:
    names = {normalize(channel[k]) for k in ("name", "name_normalized") if channel.get(k)}
    entry = select_entry(names, profiles.entries())
    return bool(entry and entry.get("operations") is True)


def can_deliver(client, channel: str) -> bool:
    info = client.conversations_info(channel=channel)["channel"]
    return not info.get("is_archived") and info.get("is_member") is True and _enabled(info)


def _week(week: Week, jobs: dict) -> dict:
    return {
        "開始日": week.start.isoformat(), "記録のある日数": len(week.days), "返信処理": week.outcomes,
        "失敗箇所": week.failures, "応答中央値": week.response_time, "実験": week.experiments, "定期実行": jobs,
        "モデル": {name: stats.summary() for name, stats in week.performance.items()},
    }


def report(store: Jobs, slot: datetime, *, live: bool = False) -> tuple[str, tuple[str, str], str]:
    """定期配信は前日まで、今すぐの依頼は今日の途中までを含めて7日間集計する。"""
    end = slot.date() + timedelta(days=1) if live else slot.date()
    week, previous = compare(end, traces.records(), experiments.load().values())
    jobs = store.outcomes(week.start, end)
    text, html = dashboard.render(week, previous, jobs, as_of=slot if live else None)
    review = ""
    if not live:
        if week.days or week.experiments or jobs:
            evidence = {"対象週": _week(week, jobs), "前週": _week(previous, store.outcomes(previous.start, week.start))}
            review = runner.write_operations("weekly", evidence, "振り返りを生成できませんでした。集計結果は添付の HTML で確認できます。")
        else:
            review = "今週は集計できる記録がありません。"
    return text, (f"research-agent-{week.start}.html", html), review


def destinations(client) -> set[str]:
    if not any(entry.get("operations") is True for _, entry in profiles.entries()):
        return set()
    return {c["id"] for c in channels.joined(client) if _enabled(c)}


def publish(client, store: Jobs, slot: datetime) -> None:
    """アプリが参加している運用チャンネルを送信直前に再確認する。"""
    recipients = destinations(client)
    if not recipients:
        return
    text, attachment, review = report(store, slot)
    failed = False
    for channel in recipients:
        try:
            if can_deliver(client, channel):
                parent = replies.post(client, channel, None, text)[0]
                if can_deliver(client, channel):
                    dashboard.send(client, channel, parent, review, attachment)
        except Exception as error:
            log.warning("could not deliver usage dashboard (%s)", type(error).__name__)
            failed = True
    if failed:
        raise RuntimeError("利用ダッシュボードを送信できなかったチャンネルがあります")
