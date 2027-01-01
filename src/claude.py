"""Claude Code の引数と stream-json を共通のターンに変換する。"""

import json
import tempfile

from . import memory_protection
from .cli import request_server, stream
from .config import CLAUDE_BIN, ROOT_DIR, TIMEOUT_SEC


def _command(model, effort, *, isolated):
    cmd = [CLAUDE_BIN, "-p", "--model", model, "--effort", effort]
    if isolated:
        cmd += ["--setting-sources", "", "--strict-mcp-config", "--tools", ""]
    return cmd


def probe_command(model, effort):
    return _command(model, effort, isolated=True) + ["--no-session-persistence", "--output-format", "json"]


def succeeded(code, result):
    """上限で打ち切られた場合は、途中の本文が返っても完了扱いにしない。"""
    return code == 0 and not result.get("is_error") and result.get("subtype", "success") == "success"


def run_claude(prompt, session_id, model, profile, on_event, env=None):
    """claude -p を stream-json で実行し、イベントを on_event に流しながら (返答, セッションID, エラーか) を返す。

    profile.work_dir で、profile.effort のエフォートで動かす。env は claude（とそのフック）に足す環境変数。
    """
    isolated = profile.name in ("nightly-review", "onboarding")
    cmd = _command(model, profile.effort, isolated=isolated)
    cmd += [
        "--output-format", "stream-json", "--verbose",
        "--settings", (json.dumps({**json.loads(profile.settings), "autoMemoryEnabled": False})
                       if profile.transient else profile.settings),
    ]
    if profile.name.endswith("+feedback") or profile.name == "experiment-report":
        cmd += ["--setting-sources", "user", "--strict-mcp-config"]
    elif not isolated and profile.work_dir.resolve().is_relative_to(ROOT_DIR):
        # Bot 配下の作業場でも、開発用の .claude/skills を別経路で読み込まない。
        cmd += ["--setting-sources", "user"]
    if profile.transient:
        cmd.append("--no-session-persistence")
    if profile.request_dir:
        server, names = request_server(profile.request_dir)
        cmd += ["--mcp-config", json.dumps({"mcpServers": {"requests": server}}),
                "--allowedTools", ",".join(f"mcp__requests__{name}" for name in names)]
    if session_id:
        cmd += ["--resume", session_id]
    result = None

    def receive(event):
        nonlocal result, session_id
        session_id = event.get("session_id") or session_id
        if event.get("type") == "result":
            result = event
        on_event(event)

    with tempfile.NamedTemporaryFile(mode="w", suffix=".md") as instructions:
        instructions.write(profile.prompt)
        instructions.flush()
        cmd += ["--append-system-prompt-file", instructions.name]
        options = {"timeout": 25} if profile.name == "onboarding" else {}
        code = stream(memory_protection.command(cmd), profile.turn_input(prompt), profile.work_dir,
                      {"MCP_CONNECTION_NONBLOCKING": "0", "MCP_TOOL_TIMEOUT": str(TIMEOUT_SEC * 1000),
                       **(env or {})}, receive, **options)
    if result is None:
        return f"Claude Code が結果を返さずに終了しました (exit {code})。", session_id, True
    text = result.get("result") or ""
    failed = not succeeded(code, result)
    if not failed and not text.strip():
        from .request_tools import has_proposal
        return "", session_id, not has_proposal(profile)
    return text, session_id, failed
