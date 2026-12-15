"""本人の予定と運用向け一覧の表示。予定時刻と前回結果は同じ基準で示す。"""

import time
from datetime import datetime
from pathlib import Path

from ...domain.profile import normalize
from ...domain.schedule import Schedule, review_id
from ..settings.models import catalog
from ..storage import profiles
from ..storage.jobs import Jobs
from . import channels

RESULTS = {
    "running": "実行中", "unknown": "結果不明", "failed": "失敗", "success": "処理完了・配信未確認",
    "no_target": "配信先なし", "silent": "投稿なし", "delivered": "配信済み", "partial": "一部未配信",
}
NAMES = {"nightly_review": "研究メモの棚卸し", "usage_dashboard": "利用ダッシュボード", "release_check": "新バージョンの確認"}


def label(key: str) -> str:
    return NAMES[key.split(":")[0]]


def when(schedule: Schedule) -> str:
    days = f"毎週{schedule.weekday}曜" if schedule.weekday else "毎日"
    return f"{days} {schedule.at}（{time.strftime('%Z')}）"


def _timing(record: tuple[str, str] | None, schedule: Schedule) -> str:
    last = "まだ実行していません"
    if record and record[1] != "baseline":
        slot, status = record
        label = RESULTS.get(status, "結果不明")
        last = f"前回 {slot.replace('T', ' ')} {label}"
    return f"次回 {schedule.next_after(datetime.now()):%m月%d日 %H:%M}　{last}"


def builtins(results: dict[str, tuple[str, str]], active: dict[str, Schedule]) -> list[str]:
    return [f"{label(key)}　{when(schedule)}　{_timing(results.get(key), schedule)}" for key, schedule in active.items()]


def _settings(entry: dict) -> str:
    research_mode = entry["profile"] == "research"
    flags = [entry["profile"] if entry["profile"] in ("reader", "research") else "その他"]
    if entry.get("operations") is True:
        flags.append("運用")
    if entry.get("research_history") is True:
        flags.append("履歴検索")
    if research_mode:
        flags.append("棚卸し " + ("有効" if entry.get("nightly_review", True) is True else "無効"))
        flags.append("実験後の振り返り " + ("有効" if entry.get("auto_review", True) is True else "無効"))
    model = entry.get("model")
    flags.append(model if isinstance(model, str) and model in catalog.current() else catalog.default())
    return "・".join(flags)


def _channels(client) -> tuple[list[str], dict[str, str]]:
    # 名前を本文に書くと閲覧権限を反映できない。リンクの表示名は Slack に任せる。
    joined = {name: info["id"] for info in channels.joined(client) for name in channels.names(info)}
    entries = list(profiles.entries())
    lines = [f"チャンネル設定 {len(entries)} 件"]
    labels = {}
    for index, (name, entry) in enumerate(entries, 1):
        label = f"設定 {index}"
        if key := joined.get(normalize(name)):
            label = f"<#{key}>"
            labels[key] = label
        if entry.get("work_dir"):
            labels[review_id(str(Path(entry["work_dir"]).expanduser().resolve()))] = label
        lines.append(f"{label}　{_settings(entry)}")
    return lines, labels


def listing(client, store: Jobs, active: dict[str, Schedule], *, channel: str | None = None, owner: str | None = None,
            paused: dict[str, Schedule] | None = None, show_results: bool = True, workspace: Path | None = None) -> str:
    if (channel is None) != (owner is None):
        raise PermissionError
    jobs = store.registered(channel, owner)
    lines, labels = _channels(client) if channel is None else ([], {})
    if channel is None:
        lines.append(f"全チャンネルの登録予定 {len(jobs)} 件")
    results = store.last_results() if jobs or active else {}
    for job in jobs:
        timing = "停止中" if job.paused else _timing(results.get(job.id), job.schedule)
        if channel is None:
            lines.append(f"{labels.get(job.channel, '照合できない予定')}　{when(job.schedule)}　{timing}")
        else:
            lines.append(f"`{job.id}` {when(job.schedule)}　{job.task[:100]}\n{timing}")
    local = review_id(str(workspace.resolve())) if workspace else None
    for stopped, group in ((False, active), (True, paused or {})):
        for key, timing in group.items():
            if key.startswith("nightly_review:") and channel and key != local:
                continue
            line = f"{label(key)}　{when(timing)}"
            if key in labels:
                line = f"{labels[key]}　{line}"
            if stopped:
                line += "　停止中"
            elif show_results or key == local:
                line += "　" + _timing(results.get(key), timing)
            lines.append(line)
    return "\n".join(lines) if lines else "このチャンネルであなたが登録した定期実行はありません。"
