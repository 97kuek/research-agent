"""Slack の返信に付ける実行時間とトークン内訳。依頼文・返信・利用者 ID は記録しない。"""

import json
import logging
import secrets
import time
from datetime import UTC, datetime

from . import threadstate
from .config import MODELS

log = logging.getLogger(__name__)


def _short(n):
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _counts(provider, usage):
    """キャッシュ読み出しを入力と分ける。書き込みは入力、推論は出力に含める。"""
    if not isinstance(usage, dict):
        return None
    incoming, outgoing = usage.get("input_tokens"), usage.get("output_tokens")
    if provider == "claude":
        cached, written = usage.get("cache_read_input_tokens"), usage.get("cache_creation_input_tokens")
    else:
        cached, written = usage.get("cached_input_tokens"), 0
    if not all(type(n) is int and n >= 0 for n in (incoming, outgoing, cached, written)):
        return None
    incoming += written if provider == "claude" else -cached
    if incoming < 0:
        return None
    return {"input_tokens": incoming, "output_tokens": outgoing, "cache_tokens": cached}


class Usage:
    def __init__(self, key, model, effort, resume, feedback_mode, *, scheduled=False, experiment=False):
        self.started = time.monotonic()
        self.reply_id = secrets.token_hex(16)
        self.key = key
        self.provider = MODELS[model]["provider"]
        self.model = MODELS[model]["id"]
        self.effort = effort
        self.resume = self.session = resume
        self.feedback = feedback_mode
        self.scheduled = scheduled
        self.experiment = experiment
        self.counts = None

    def on_event(self, event):
        kind = event.get("type")
        if self.provider == "claude":
            if kind == "system" and event.get("subtype") == "init":
                model = event.get("model")
                if isinstance(model, str) and model:
                    self.model = model
            elif kind == "result":
                # modelUsage は過去の依頼や子エージェントも含み得る。今回の主処理は usage。
                self.counts = _counts(self.provider, event.get("usage"))
        elif kind == "thread.started":
            self.session = event.get("session_id") or event.get("thread_id")
        elif kind == "turn.completed":
            self.counts = _counts(self.provider, event.get("usage"))

    def _codex_delta(self):
        # Codex CLI 0.177.4 は resume の turn.completed にスレッドの累積を返す。
        field = "feedback_codex_usage" if self.feedback else "codex_usage"
        previous = threadstate.get(self.key).get(field) or {}
        # 計測できなかったときも古い基準値を無効にして、次回に今回分が混ざるのを防ぐ。
        current = {"session": self.session, **self.counts} if self.session and self.counts else None
        threadstate.update(self.key, **{field: current})
        if not self.resume or not self.counts:
            return self.counts
        if previous.get("session") != self.resume or self.session != self.resume:
            return None
        delta = {name: n - previous[name] for name, n in self.counts.items()}
        return delta if min(delta.values()) >= 0 else None

    def finish(self, is_error):
        elapsed = time.monotonic() - self.started
        counts = self.counts
        if self.provider == "codex" and not self.scheduled and not self.experiment:
            try:
                counts = self._codex_delta()
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                log.warning("could not track Codex token totals")
                counts = None if self.resume else self.counts
        total = sum(counts.values()) if counts else None
        record = {
            "reply_id": self.reply_id,
            "timestamp": datetime.now(UTC).isoformat(), "duration_seconds": round(elapsed, 3),
            "provider": self.provider, "model": self.model, "effort": self.effort,
            "feedback": self.feedback, "scheduled": self.scheduled, "experiment": self.experiment,
            "resumed": bool(self.resume), "success": not is_error,
            "total_tokens": total,
            **(counts or {"input_tokens": None, "output_tokens": None, "cache_tokens": None}),
        }
        try:
            path = threadstate.THREADS_FILE.with_name("usage.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as out:
                out.write(json.dumps(record) + "\n")
        except OSError:
            log.warning("could not append usage metrics")

        minutes, seconds = divmod(int(elapsed), 60)
        duration = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
        model = "GPT-" + self.model[4:].title() if self.model.startswith("gpt-") else self.model
        tokens = "tokens 未取得"
        if counts:
            tokens = (
                f"{_short(total)} tokens (input {_short(counts['input_tokens'])} + "
                f"output {_short(counts['output_tokens'])} + cache {_short(counts['cache_tokens'])})"
            )
        return f"{duration} / {model} ({self.effort}) / {tokens}"
