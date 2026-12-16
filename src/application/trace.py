"""依頼単位の計測。入力、生成文、ツールの引数、例外は取り込まない。"""

import hashlib
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..domain.models import Model
from .usage import SLACK_TOOLS, TOOLS, RunUsage

STAGES = ("prepare", "queue", "context", "model", "tool", "schedule", "review", "reporter", "delivery")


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
    interaction: str | None = None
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

    def strip_interaction(self, reply: str) -> str:
        """計測タグを取り除く。分類は利用者の追加投稿だけに適用する。"""
        body, _, last = reply.rstrip().rpartition("\n")
        if not (tag := re.fullmatch(r"\[\[interaction:(correction|answer|other)\]\]", last.strip())):
            return reply
        if self.interaction == "unclassified" and body.strip():
            self.interaction = tag[1]
        return body.rstrip()

    def advance(self, stage: str) -> None:
        elapsed = round((time.monotonic() - self.received_at) * 1000)
        self.durations[self.stage] = elapsed - sum(self.durations.values())
        self.stage = stage

    def finish(self, *, key, resumed, approval, slack_retries, request) -> dict:
        failure = (self.failure_stage or self.stage) if self.outcome == "failed" else None
        self.advance("done")
        runs = [run_record(run, request.target) for run in request.runs] if request else []
        scope = {}
        if request and request.user and request.profile.operations and not approval:
            scope = {"channel_owner": fingerprint(f"{request.channel}:{request.user}"), "thread": fingerprint(request.key)}
        return {
            **scope, "schema": 1, "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "request_id": fingerprint(key), "resumed": resumed, "report": bool(request and request.report),
            "outcome": self.outcome, "failure_stage": failure, "prompt_version": self.prompt_version,
            "toolset": request.profile.toolset if request else None, "toolset_version": self.toolset_version,
            "duration_ms": sum(self.durations.values()), "stages_ms": self.durations,
            "runs": runs, "model_retries": self.retries, "slack_retries": slack_retries,
            "approval": approval, "pending_approvals": self.pending, "interaction": self.interaction,
            "context": {"session": self.session, "notes_full_chars": self.notes_full_chars, "notes_sent_chars": self.notes_sent_chars},
            "history": {"status": self.history, "hits": self.hits, "kept": self.kept},
        }


def recent_requests(records, channel: str, user: str, thread: str | None) -> list[dict]:
    """該当する本人の直近3件から、診断に使う計測値だけを取り出す。"""
    owner = fingerprint(f"{channel}:{user}")
    scope = fingerprint(f"{channel}:{thread}") if thread else None
    recent = deque(maxlen=3)
    for record in records:
        if record.get("channel_owner") != owner or (scope and record.get("thread") != scope):
            continue
        if record.get("background") or record.get("approval") or record.get("outcome") not in ("success", "failed"):
            continue
        try:
            when = datetime.fromisoformat(record["finished_at"]).astimezone()
            runs = [_run_summary(run) for run in record["runs"]]
            stages = {key: ms for key, ms in record["stages_ms"].items() if key in STAGES and type(ms) is int and ms >= 0}
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        stage = record.get("failure_stage")
        recent.append({"終了": when.isoformat(timespec="seconds"), "成否": record["outcome"],
                       "失敗箇所": stage if stage in STAGES else None, "処理時間ms": stages, "モデル実行": runs})
    return list(reversed(recent))


def _run_summary(run: dict) -> dict:
    tokens = run.get("tokens")
    counts = {k: tokens[k] for k in ("input", "output", "cache")} if tokens else None
    if counts and not all(type(n) is int and n >= 0 for n in counts.values()):
        counts = None
    tools = {name: n for name, n in run.get("tools", {}).items()
             if (name in TOOLS or name in SLACK_TOOLS or name in ("other", "mcp")) and type(n) is int and n > 0}
    role, cause = run.get("role"), run.get("failure_kind")
    return {
        "役割": role if role in ("assistant", "tool", "reviewer", "reporter") else None,
        "モデル": model_id(run.get("model") or ""), "トークン": counts, "ツール回数": tools,
        "失敗": run.get("failed") is True, "分類": cause if cause in ("auth", "limit", "context", "model") else None,
    }
