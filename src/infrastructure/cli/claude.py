"""claude -p の起動と JSONL イベントの変換。"""

import json
import logging
import re
import tempfile
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ...application.ports import ModelResult, SessionNotFound
from ...application.usage import Tokens
from ...domain.profile import Profile
from ..settings.config import CLAUDE_BIN, CLAUDE_ENV, PLAN_ENV, TIMEOUT_SEC
from ..settings.models import catalog
from . import guard
from .activity import ClaudeProgress
from .process import cli_failure, failure_kind, stream_json
from .toolsets import builtins, claude_tools, hook_command, runs_on_host, tool_environment

log = logging.getLogger(__name__)


def claude_settings(profile: Profile) -> str:
    """Claude Code に assistant のツールとガードのフックを追加する。"""
    if not (profile.guard_file or profile.memory_file):
        return profile.settings
    settings = json.loads(profile.settings)
    if runs_on_host(profile):
        settings.setdefault("sandbox", {})["enabled"] = False
    if profile.is_research or profile.memory_file:
        settings["autoMemoryEnabled"] = False
    hook = {"type": "command", "command": hook_command(profile), "timeout": 30, "onFailure": "block"}
    settings.setdefault("hooks", {}).setdefault("PreToolUse", []).append({"matcher": "Bash", "hooks": [hook]})
    return json.dumps(settings, ensure_ascii=False)


def _send_usage(event, on_event):
    usage = event.get("usage") or {}
    if isinstance(usage.get("input_tokens"), int) and isinstance(usage.get("output_tokens"), int):
        tokens = Tokens(usage["input_tokens"] + (usage.get("cache_creation_input_tokens") or 0),
                        usage["output_tokens"], usage.get("cache_read_input_tokens") or 0)
        on_event({"type": "usage", "tokens": tokens})


def _failure(progress: ClaudeProgress, result, stderr, model, code, session=None) -> ModelResult:
    # エラー種別を優先し、CLI の生の診断文は返さない。
    detail = str((result or {}).get("result") or "")
    error = progress.error or str((result or {}).get("error") or "")
    cause = error if failure_kind(error) else f"{detail} {stderr}"
    failure = cli_failure("Claude", model, code, cause, session)
    if failure.failure_kind != "limit":
        return failure
    if progress.reset_at:
        reset = datetime.fromtimestamp(progress.reset_at, ZoneInfo("Asia/Tokyo")).strftime("%m月%d日 %H:%M")
    elif match := re.search(r"\bresets (1[0-2]|[1-9]):([0-5]\d)(am|pm) \(Asia/Tokyo\)", detail):
        hour = int(match[1]) % 12 + (12 if match[3] == "pm" else 0)
        reset = f"{hour:02}:{match[2]}"
    else:
        return failure
    return replace(failure, text=f"Claude の利用上限に達しました。利用枠のリセット予定は日本時間 {reset} です。")


def run_claude(prompt: str, session_id: str | None, model: str, profile: Profile, on_event: Callable[[dict], None],
               env: dict[str, str] | None = None, *, timeout: int = TIMEOUT_SEC) -> ModelResult:
    """claude -p を stream-json で実行し、イベントを on_event に流しながら実行結果を返す。

    profile.work_dir で、profile.effort のエフォートで動かす。env は claude（とそのフック）に足す環境変数。
    """
    if profile.guard_file:
        guard.load_rules(profile.guard_file)
    if profile.role != "executor":
        session_id = None
    resume = session_id
    cmd = [
        CLAUDE_BIN, "-p",
        "--model", (profile.target or catalog.current()[model]).id,
        "--effort", profile.effort,
        "--output-format", "stream-json", "--verbose",
        "--settings", claude_settings(profile),
    ]
    cmd += claude_tools(builtins(profile), connectors=profile.is_research and profile.toolset != "local")
    if profile.is_research:
        # 同じスレッドでも、会話と終了報告では指示とツールが変わる。
        cmd += ["--system-prompt-snapshot", "off"]
    if profile.role != "executor":
        cmd.append("--no-session-persistence")
    if session_id:
        cmd += ["--resume", session_id]
    log.info("run claude (profile=%s, model=%s, effort=%s, resume=%s)", profile.name, model, profile.effort, session_id)

    result = None
    progress = ClaudeProgress()

    def collect(event):
        nonlocal session_id, result
        session_id = event.get("session_id") or session_id
        if event.get("type") == "result":
            result = event
        else:
            on_event(progress.translate(event))

    with tempfile.NamedTemporaryFile(mode="w", suffix=".md", encoding="utf-8") as system_prompt:
        # システムプロンプトは引数だと ps で他のユーザーに見えるので、本人だけが読める一時ファイルで渡す
        system_prompt.write(profile.prompt)
        system_prompt.flush()
        cmd += ["--append-system-prompt-file", system_prompt.name]
        cli_env = {**CLAUDE_ENV, **tool_environment(profile, env)}
        if profile.role == "executor":
            cli_env.update(PLAN_ENV)
        code, stderr = stream_json(cmd, prompt, profile.work_dir, cli_env, collect, timeout,
                                   finished=lambda event: event.get("type") == "result")
    if result is not None:
        _send_usage(result, on_event)
        usage = result.get("usage") or {}
        cached = usage.get("cache_read_input_tokens") or 0
        total = (usage.get("input_tokens") or 0) + cached + (usage.get("cache_creation_input_tokens") or 0)
        log.info("turn usage model=%s input=%d cached=%d output=%d", model, total, cached, usage.get("output_tokens") or 0)
    if result is None or result.get("is_error"):
        detail = str((result or {}).get("result") or "")
        if resume and "No conversation found" in f"{detail} {stderr}":
            raise SessionNotFound(resume)
        return _failure(progress, result, stderr, model, code, session_id)
    return ModelResult(result.get("result") or "(返答なし)", session_id)


READ_ONLY_TIMEOUT_SEC = 600


def write_without_tools(prompt: str, system_prompt: str, model: str, *, on_event: Callable[[dict], None] | None = None) -> str | None:
    """ツールも MCP も持たせずに claude -p を 1 回動かし、返答を返す。失敗や空の返答なら None。

    作業場の外（一時ディレクトリ）で動かすので、作業場の CLAUDE.md やコードは読まない。セッションも残さない。
    """
    result = None
    progress = ClaudeProgress()

    def collect(event):
        nonlocal result
        if event.get("type") == "result":
            result = event
            if on_event:
                _send_usage(event, on_event)
        else:
            update = progress.translate(event)
            if on_event:
                on_event(update)

    with tempfile.TemporaryDirectory() as cwd, tempfile.NamedTemporaryFile(mode="w", suffix=".md", encoding="utf-8") as system:
        system.write(system_prompt)
        system.flush()
        cmd = [
            CLAUDE_BIN, "-p", "--model", model,
            "--output-format", "stream-json", "--verbose",
            *claude_tools(()), "--no-session-persistence",
            "--append-system-prompt-file", system.name,
        ]
        log.info("run claude without tools (model=%s)", model)
        if on_event:
            on_event({"type": "model_started"})
        code, stderr = stream_json(cmd, prompt, Path(cwd), CLAUDE_ENV, collect, READ_ONLY_TIMEOUT_SEC,
                                   finished=lambda event: event.get("type") == "result")
    if result is None or result.get("is_error") or not (text := (result.get("result") or "").strip()):
        failure = _failure(progress, result, stderr, model, code)
        if on_event:
            on_event({"type": "model_failed", "failure_kind": failure.failure_kind})
        return None
    return text
