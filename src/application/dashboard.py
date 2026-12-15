"""予定日の前日までの7日間と、その前の7日間を同じ時刻帯で比べる。"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import median

from .trace import model_id
from .usage import SLACK_TOOLS, TOOLS


@dataclass
class Week:
    start: date
    days: Counter[date] = field(default_factory=Counter)
    outcomes: Counter[str] = field(default_factory=Counter)
    models: Counter[str] = field(default_factory=Counter)
    tools: Counter[str] = field(default_factory=Counter)
    tokens: Counter[str] = field(default_factory=Counter)
    durations: list[int] = field(default_factory=list)
    reports: int = 0
    measured_runs: int = 0

    @property
    def response_time(self) -> str:
        return f"{median(self.durations) / 1000:,.1f} 秒" if self.durations else "—"

    def add(self, day: date, record: dict) -> None:
        self.days[day] += 1
        self.outcomes[record["outcome"]] += 1
        self.reports += int(record.get("report") is True)
        if record["outcome"] == "success" and type(duration := record.get("duration_ms")) is int and duration >= 0:
            self.durations.append(duration)
        for run in record.get("runs") or ():
            if not isinstance(run, dict):
                continue
            name = run.get("model")
            self.models[(model_id(name) if isinstance(name, str) else None) or "不明"] += 1
            tools = run.get("tools")
            if isinstance(tools, dict):
                for tool, count in tools.items():
                    if type(count) is int and count > 0:
                        self.tools[tool if tool in TOOLS or tool in SLACK_TOOLS or tool == "mcp" else "other"] += count
            tokens = run.get("tokens")
            keys = ("input", "output", "cache")
            if isinstance(tokens, dict) and all(type(tokens.get(k)) is int and tokens[k] >= 0 for k in keys):
                self.measured_runs += 1
                self.tokens.update({k: tokens[k] for k in keys})


def compare(end: date, records: Iterable[dict]) -> tuple[Week, Week]:
    current, previous = Week(end - timedelta(days=7)), Week(end - timedelta(days=14))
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
