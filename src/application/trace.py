"""依頼単位の計測。入力、生成文、ツールの引数、例外は取り込まない。"""

import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..domain.models import Model
from .usage import RunUsage


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def model_id(value: str) -> str | None:
    if re.fullmatch(r"(?:opus|sonnet|haiku|claude-(?:opus|sonnet|haiku)(?:-[0-9.]+)*|gpt-[0-9.]+(?:-[a-z]{1,12})?)", value):
        return value
    return None


def run_record(usage: RunUsage, model: Model) -> dict:
    actual = model_id(usage.model) if usage.reported else None
    tokens = usage.tokens
    counts = None
    if tokens and all(type(value) is int and value >= 0 for value in (tokens.input, tokens.output, tokens.cache)):
        counts = {"input": tokens.input, "output": tokens.output, "cache": tokens.cache}
    return {
        "role": usage.role, "backend": model.backend, "model": actual or model_id(model.id),
        "model_source": "cli" if actual else "configured", "effort": usage.effort,
        "tokens": counts, "duration_ms": usage.duration_ms,
        "tools": dict(usage.tools), "tool_calls": usage.tools.total(), "failed": usage.failed, "failure_kind": usage.failure_kind,
    }


@dataclass
class Trace:
    received_at: float
    stage: str = "prepare"
    outcome: str = "failed"
    failure_stage: str | None = None
    prompt_version: str | None = None
    toolset_version: str | None = None
    retries: int = 0
    pending: int | None = None
    history: str = "skipped"
    session: str | None = None
    notes_full_chars: int = 0
    notes_sent_chars: int = 0
    hits: int = 0
    kept: int = 0
    durations: dict[str, int] = field(default_factory=dict)

    def advance(self, stage: str) -> None:
        elapsed = round((time.monotonic() - self.received_at) * 1000)
        self.durations[self.stage] = elapsed - sum(self.durations.values())
        self.stage = stage

    def finish(self, *, key, resumed, approval, slack_retries, request) -> dict:
        failure = (self.failure_stage or self.stage) if self.outcome == "failed" else None
        self.advance("done")
        runs = [run_record(run, request.reporter if run.role == "reporter" else request.target) for run in request.runs] if request else []
        return {
            "schema": 1, "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "request_id": fingerprint(key), "resumed": resumed, "report": bool(request and request.report),
            "outcome": self.outcome, "failure_stage": failure, "prompt_version": self.prompt_version,
            "toolset": request.profile.toolset if request else None, "toolset_version": self.toolset_version,
            "duration_ms": sum(self.durations.values()), "stages_ms": self.durations,
            "runs": runs, "model_retries": self.retries, "slack_retries": slack_retries,
            "approval": approval, "pending_approvals": self.pending,
            "context": {"session": self.session, "notes_full_chars": self.notes_full_chars, "notes_sent_chars": self.notes_sent_chars},
            "history": {"status": self.history, "hits": self.hits, "kept": self.kept},
        }
