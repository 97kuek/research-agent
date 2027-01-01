"""回答ごとの利用量を記録し、Slack には合計、質問されたときは同じスレッドの明細を返す。"""

import json
import logging
import os
import re
import secrets
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime

from . import model_catalog, threadstate, usage_report
from .config import MODELS

log = logging.getLogger(__name__)


def thread_usage(key, *, before=None):
    """対象は Bot が確認した現在のスレッドに固定する。"""
    channel, thread = key.split(":", 1)
    result = usage_report.thread_records(threadstate.THREADS_FILE.parent, channel, thread, before)
    return json.dumps(result, ensure_ascii=False)


def model_name(model_id):
    """実際の版を表示する。Claude の旧 ID に付く8桁の発行日はログに残す。"""
    family = model_catalog.family(model_id)
    if not family:
        return MODELS.get(model_id, {}).get("label", model_id)
    parts = model_id.split("-")
    version = parts[1] if parts[0] == "gpt" else ".".join(n for n in parts[2:] if len(n) != 8)
    return f"{family.title()} {version}"


def _model_label(model, effort):
    """CLI から受け取った任意の文字列を Slack に出さず、表示用の値だけに絞る。"""
    name = model_name(model) if model in MODELS or model_catalog.family(model) else "モデル未取得"
    if effort in model_catalog.EFFORTS:
        name += f" ({effort})"
    return name


def summary(model, effort, duration_seconds, total_tokens, *, skills=()):
    labels = [_model_label(model, effort)]
    labels.extend(_model_label(item["model"], item["effort"]) for item in skills)
    name = " + ".join(dict.fromkeys(labels))
    minutes, seconds = divmod(int(duration_seconds), 60)
    duration = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
    if total_tokens is None:
        tokens = "トークン数未取得"
    elif total_tokens >= 1_000_000:
        tokens = f"{total_tokens / 1_000_000:.2f}M tokens"
    elif total_tokens >= 1_000:
        tokens = f"{total_tokens / 1_000:.1f}K tokens"
    else:
        tokens = f"{total_tokens} tokens"
    return f"{duration} / {name} / {tokens}"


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
    """1件の回答に使った CLI の全試行を計測する。生のイベントや例外文は保存しない。"""

    def __init__(self, key, model, effort, resume, feedback_mode, *, scheduled=False, experiment=False,
                 probe_provider=None, review=False, onboarding=False, channel=None, weekly=False,
                 parent=None, skill=None):
        self.started = time.monotonic()
        self.reply_id = secrets.token_hex(16)
        self.key = key
        # 対話と実験分析ではスレッドのキーからチャンネルだけを残す。予定のキーは実行 ID。
        if channel is None and (match := re.fullmatch(r"([CG][A-Z0-9]+):[0-9]+(?:\.[0-9]+)?", key or "")):
            channel = match[1]
        self.channel = channel if re.fullmatch(r"[CG][A-Z0-9]+", channel or "") else None
        self.weekly = weekly
        self.probe = probe_provider is not None
        self.provider = probe_provider if self.probe else MODELS[model]["provider"]
        self.model = model if self.probe else MODELS[model]["id"]
        self.effort = effort
        self.resume = self.session = resume
        self.feedback = feedback_mode
        self.scheduled = scheduled
        self.experiment = experiment
        self.review = review
        self.onboarding = onboarding
        self.footer = None
        self.counts = None
        self.attempts = self.timeouts = 0
        self.failure = None
        self._incomplete = False
        self._previous = {}
        self._parent = parent
        self._skill = skill
        self._skills = []
        self._steps = Counter()
        self.delegated = False
        log.info("usage start reply_id=%s provider=%s", self.reply_id, self.provider)

    def for_skill(self, skill, model, effort):
        """別のセッションで扱うスキルの利用量も、依頼元の回答にまとめる。"""
        self.delegated = True
        return Usage(self.key, model, effort, None, False, parent=self, skill=skill)

    def start_attempt(self):
        if self.attempts:
            # Claude は呼び出しごと、Codex はセッション累計。途中の試行が未計測なら合計を推定しない。
            if not self.counts:
                self._incomplete = True
            elif self.provider == "claude":
                for name, n in self.counts.items():
                    self._previous[name] = self._previous.get(name, 0) + n
        self.counts = None
        self.failure = None
        self.attempts += 1

    def failed(self, exc):
        if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
            self.timeouts += 1
            self.failure = "timeout"
        elif isinstance(exc, FileNotFoundError):
            self.failure = "unavailable"
        else:
            self.failure = "execution"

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
                turns = event.get("num_turns")
                if type(turns) is int and turns >= 0:
                    self._steps["claude_turns"] += turns
        elif kind == "thread.started":
            self.session = event.get("session_id") or event.get("thread_id")
        elif kind == "item.completed":
            # この起動で CLI が報告した処理だけ数える。検索語やツールの引数は残さない。
            item = event.get("item")
            if isinstance(item, dict) and (name := item.get("type")) in ("web_search", "mcp_tool_call"):
                self._steps[name] += 1
        elif kind == "turn.completed":
            self.counts = _counts(self.provider, event.get("usage"))
            self._steps.setdefault("web_search", 0)
            self._steps.setdefault("mcp_tool_call", 0)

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
        if self.provider == "codex" and not (self._parent or self.scheduled or self.experiment or self.probe
                                              or self.review or self.onboarding):
            try:
                counts = self._codex_delta()
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                log.warning("could not track Codex token totals")
                counts = None if self.resume else self.counts
        if self._incomplete:
            counts = None
        elif counts and self._previous:
            counts = {name: n + self._previous[name] for name, n in counts.items()}
        total = sum(counts.values()) if counts else None
        missing = None
        if counts is None:
            missing = "partial_retry" if self._incomplete else "baseline" if self.counts else "no_usage"
        record = {
            "duration_seconds": round(elapsed, 3),
            "provider": self.provider, "model": self.model, "effort": self.effort,
            "resumed": bool(self.resume), "success": not is_error,
            "attempts": self.attempts, "timeouts": self.timeouts,
            "failure": (self.failure or "cli") if is_error else None,
            "total_tokens": total, "tokens_missing": missing,
            **self._steps,
            **(counts or {"input_tokens": None, "output_tokens": None, "cache_tokens": None}),
        }
        if self._parent:
            self._parent._skills.append({"skill": self._skill, **record})
            return
        record.update(reply_id=self.reply_id, channel=self.channel, weekly=self.weekly,
                      timestamp=datetime.now(UTC).isoformat(), feedback=self.feedback, scheduled=self.scheduled,
                      experiment=self.experiment, onboarding=self.onboarding, probe=self.probe, review=self.review)
        if self._skills:
            # 親の経過時間にはスキルの待ち時間も含まれる。加算するのはトークンだけ。
            main = {key: record[key] for key in usage_report.TOKENS}
            record.update(main_tokens=main, skills=self._skills)
            if any(item["total_tokens"] is None for item in self._skills):
                missing = record["tokens_missing"] = missing or "partial_skill"
            for key in usage_report.TOKENS:
                record[key] = None if missing else main[key] + sum(item[key] for item in self._skills)
            total = record["total_tokens"]
        self.footer = summary(self.model, self.effort, record["duration_seconds"], total, skills=self._skills)
        try:
            path = threadstate.THREADS_FILE.with_name("usage.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as out:
                out.write(json.dumps(record) + "\n")
        except OSError:
            log.warning("could not append usage metrics reply_id=%s", self.reply_id)
        else:
            log.info("usage saved reply_id=%s outcome=%s tokens=%s", self.reply_id, record["failure"] or "ok",
                     missing or total)

    def reply_fields(self):
        """再送時も初回と同じ計測値を使う。"""
        return {"reply_id": self.reply_id, "footer": self.footer}
