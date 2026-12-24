"""予定日の前日までの7日間と、その前の7日間を同じ時刻帯で比べる。"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import median

from ..domain.experiments import Status
from .trace import STAGES, model_id
from .usage import SLACK_TOOLS, TOOLS


@dataclass
class ModelStats:
    durations: list[int] = field(default_factory=list)
    failures: int = 0
    measured: int = 0
    tokens: int = 0
    with_tokens: int = 0

    def summary(self) -> dict:
        return {
            "失敗率": f"{self.failures / self.measured:.1%}" if self.measured else "—",
            "失敗数": self.failures, "成否記録": self.measured,
            "中央値（秒）": round(median(self.durations) / 1000, 1) if self.durations else "—",
            "トークン": self.tokens if self.with_tokens else "—", "使用量記録": self.with_tokens,
        }


def experiment_results(records: Iterable[dict]):
    """報告の成否・依頼時刻と分け、終了を観測した時刻がある実験だけを数える。"""
    for item in records:
        stamp = item.get("finished")
        if not isinstance(stamp, (float, int)) or isinstance(stamp, bool) or not 0 < stamp < 2**34:
            continue
        if item.get("status") == Status.COMPLETED:
            yield stamp, "完了", item
        elif item.get("status") == Status.FAILED:
            yield stamp, "中断" if item.get("exit_code") is None else "失敗", item


@dataclass
class Week:
    start: date
    days: Counter[date] = field(default_factory=Counter)
    outcomes: Counter[str] = field(default_factory=Counter)
    models: Counter[str] = field(default_factory=Counter)
    performance: dict[str, ModelStats] = field(default_factory=dict)
    experiments: Counter[str] = field(default_factory=Counter)
    failures: Counter[str] = field(default_factory=Counter)
    tools: Counter[str] = field(default_factory=Counter)
    tokens: Counter[str] = field(default_factory=Counter)
    durations: list[int] = field(default_factory=list)
    receipts: Counter[str] = field(default_factory=Counter)
    reports: int = 0
    measured_runs: int = 0
    report_ms: list[int] = field(default_factory=list)
    interactions: Counter[str] = field(default_factory=Counter)

    @property
    def report_summary(self) -> dict[str, str]:
        counts = self.receipts
        measured = counts["measured"]
        total = self.experiments.total()
        coverage = f"{measured} / {total} 件" if measured else "未計測" if total else "対象なし"
        summary = {"計測した報告": coverage}
        for label, metric in (("PNG添付", "png"), ("メンション", "mentioned"), ("内容を確認できなかった報告", "held")):
            summary[label] = f"{counts[metric]} 件" if measured else "—"
        for kind in ("完了", "失敗・中断"):
            if counts[kind]:
                summary[kind + "時のメンション"] = f"{counts[kind + '通知']} / {counts[kind]} 件"
        if counts["pending"]:
            summary["配信未確認"] = f"{counts['pending']} 件"
        return summary

    def add_experiment(self, outcome: str, item: dict) -> None:
        self.experiments[outcome] += 1
        receipt = item.get("receipt")
        if item.get("notified") is not True:
            if item.get("delivery"):
                self.receipts["pending"] += 1
        elif isinstance(receipt, dict) and all(type(receipt.get(k)) is bool for k in ("verified", "mentioned", "png")):
            kind = "完了" if outcome == "完了" else "失敗・中断"
            self.receipts[kind] += 1
            self.receipts[kind + "通知"] += int(receipt["mentioned"])
            self.receipts.update(measured=1, held=int(not receipt["verified"]), mentioned=int(receipt["mentioned"]), png=int(receipt["png"]))

    @property
    def report_time(self) -> str:
        return f"{median(self.report_ms) / 1000:,.1f} 秒（{len(self.report_ms)}件）" if self.report_ms else "未計測"

    @property
    def intervention_summary(self) -> str:
        counts = self.interactions
        if not counts:
            return "未計測"
        return f"承認 {counts['approved']} 件　却下 {counts['rejected']} 件　追加投稿 {counts['followup']} 件"

    @property
    def response_time(self) -> str:
        return f"{median(self.durations) / 1000:,.1f} 秒" if self.durations else "—"

    def add(self, day: date, record: dict) -> None:
        self._add_runs(record)
        if record.get("background"):
            return
        self.days[day] += 1
        self.outcomes[record["outcome"]] += 1
        if record["outcome"] == "failed":
            stage = record.get("failure_stage")
            self.failures[stage if stage in STAGES else "other"] += 1
        self.reports += int(record.get("report") is True)
        interaction = record.get("interaction")
        if "interaction" not in record and record.get("approval") in ("approved", "rejected"):
            interaction = record["approval"]
        # 旧版のモデル分類も、投稿1件として同じ基準で集計する。
        if interaction in ("answer", "correction", "other", "unclassified"):
            interaction = "followup"
        if (not record.get("resumed") and not record.get("report") and record["outcome"] != "skipped"
                and interaction in ("approved", "rejected", "followup", "initial")):
            self.interactions[interaction] += 1
        if record["outcome"] == "success" and type(duration := record.get("duration_ms")) is int and duration >= 0:
            self.durations.append(duration)
            if record.get("report") is True:
                self.report_ms.append(duration)

    def _add_runs(self, record: dict) -> None:
        for run in record.get("runs") or ():
            if not isinstance(run, dict):
                continue
            name = run.get("model")
            name = (model_id(name) if isinstance(name, str) else None) or "不明"
            self.models[name] += 1
            stats = self.performance.setdefault(name, ModelStats())
            if type(run.get("failed")) is bool:
                stats.measured += 1
                stats.failures += int(run["failed"])
                if not run["failed"] and type(ms := run.get("duration_ms")) is int and ms > 0:
                    stats.durations.append(ms)
            tools = run.get("tools")
            if isinstance(tools, dict):
                for tool, count in tools.items():
                    if type(count) is int and count > 0:
                        self.tools[tool if tool in TOOLS or tool in SLACK_TOOLS or tool == "mcp" else "other"] += count
            tokens = run.get("tokens")
            keys = ("input", "output", "cache")
            if isinstance(tokens, dict) and all(type(tokens.get(k)) is int and tokens[k] >= 0 for k in keys):
                stats.with_tokens += 1
                stats.tokens += sum(tokens[k] for k in keys)
                self.measured_runs += 1
                self.tokens.update({k: tokens[k] for k in keys})


def compare(end: date, records: Iterable[dict], experiments: Iterable[dict] = ()) -> tuple[Week, Week]:
    current, previous = Week(end - timedelta(days=7)), Week(end - timedelta(days=14))
    for stamp, outcome, item in experiment_results(experiments):
        day = datetime.fromtimestamp(stamp).date()
        if previous.start <= day < end:
            (current if day >= current.start else previous).add_experiment(outcome, item)
    for record in records:
        if record.get("outcome") not in ("success", "failed", "skipped") or not isinstance(record.get("runs", []), list):
            continue
        try:
            day = datetime.fromisoformat(record["finished_at"]).astimezone().date()
        except (TypeError, KeyError, ValueError, OverflowError, OSError):
            continue
        if previous.start <= day < end:
            (current if day >= current.start else previous).add(day, record)
    return current, previous
