"""Codex CLI の JSON Lines を Slack のターンとして扱う。"""

import json
import logging
import shutil
from pathlib import Path
from uuid import UUID

from . import memory_protection
from .cli import environment, python_server, request_server, stream
from .config import ATTACHMENTS_DIR, CODEX_BIN, PROFILES_DIR, ROOT_DIR, TIMEOUT_SEC
from .guarded_shell import shell_environment

log = logging.getLogger(__name__)


def _quote(value):
    return json.dumps(str(value), ensure_ascii=False)


def _mcp_config(name, server, tools):
    # Codex 本体は自身のファイル制限を使い、ホストで動く研究ツールだけに隔離を加える。
    executable, *args = memory_protection.mcp_command([server["command"], *server["args"]])
    server = {**server, "command": executable, "args": args}
    options = [f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in server.items()]
    options.append("required=true")
    options.extend(f'tools.{tool}.approval_mode="approve"' for tool in tools)
    return f"mcp_servers.{name}={{" + ",".join(options) + "}"


def _filesystem(binary, profile):
    """作業場・この依頼の添付・返信用の書き込み先だけを許す。"""
    root = profile.work_dir.resolve()
    if root == ROOT_DIR or ROOT_DIR.is_relative_to(root):
        raise ValueError("Bot やホームディレクトリを含まない専用の work_dir を指定してください。")
    allow = json.loads(profile.settings).get("permissions", {}).get("allow", [])
    if profile.guard and "Bash" not in allow:
        raise ValueError("ガード付き Codex には Bash を使用できるプロファイルが必要です。")
    editable = profile.guard and {"Edit", "Write"}.issubset(allow)
    access = "write" if editable or profile.edit_dir == profile.work_dir else "read"
    entries = [
        "glob_scan_max_depth=12",
        '":minimal"="read"',
        f'{_quote(binary)}="read"',
        f'":workspace_roots"={{"."="{access}","**/.env"="deny","**/.ssh"="deny","**/.codex"="deny",".git"="read"}}',
    ]
    if profile.edit_dir is not None and access == "read":
        if not profile.edit_dir.resolve().is_relative_to(root):
            raise ValueError("返信用フォルダが作業場の外を指しています。")
        profile.edit_dir.mkdir(parents=True, exist_ok=True)
        entries.append(f'{_quote(profile.edit_dir.resolve())}="write"')
    for path in dict.fromkeys(profile.attachments):
        path = Path(path)
        if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(ATTACHMENTS_DIR.resolve()):
            entries.append(f'{_quote(path.resolve())}="read"')
    entries.extend(f'{_quote(path)}="deny"' for path in memory_protection.hidden)
    return "permissions.slack.filesystem={" + ",".join(entries) + "}"


def _command(binary, model_id, effort, *, disable_shell):
    args = [
        binary, "exec", "--json", "--ignore-user-config", "--skip-git-repo-check", "--model", model_id,
        "-c", f"model_reasoning_effort={_quote(effort)}",
        "--disable", "apps", "--disable", "plugins", "--disable", "hooks", "--disable", "computer_use",
    ]
    if disable_shell:
        args += ["--disable", "shell_tool", "--disable", "unified_exec"]
    return args


def probe_command(model_id, effort):
    return _command(CODEX_BIN, model_id, effort, disable_shell=True) + [
        "--ephemeral", "--sandbox", "read-only", "-c", 'web_search="disabled"', "-",
    ]


def command(model_id, profile, session_id):
    binary = shutil.which(CODEX_BIN)
    if not binary:
        raise FileNotFoundError("Codex CLI が見つかりません。CODEX_BIN を確認してください。")
    binary = str(Path(binary).resolve())
    filesystem = _filesystem(binary, profile)
    isolated = profile.name in ("nightly-review", "onboarding")
    args = _command(binary, model_id, profile.effort,
                    disable_shell=profile.guard or isolated or profile.name == "experiment-report")
    args += [
        "--strict-config", "-C", str(profile.work_dir.resolve()),
        # runtime/workspace の親にある Bot 開発用の AGENTS.md を取り込まない。
        "-c", "project_root_markers=[]",
        "-c", 'approval_policy="never"', "-c", 'default_permissions="slack"', "-c", filesystem,
        "-c", 'permissions.slack.network.enabled=false', "-c", 'shell_environment_policy.inherit="core"',
        "-c", 'shell_environment_policy.set.CUDA_VISIBLE_DEVICES=""',
    ]
    if isolated:
        args += ["-c", 'web_search="disabled"']
    if profile.transient:
        args.append("--ephemeral")
    if profile.research:
        # 研究用コマンドだけ、ガードを通した後で Claude と同じ作業場から実行する。
        # 値を CLI の引数に記録しないよう、引き継ぐ環境変数の名前だけを指定する。
        server = python_server("src.guarded_shell", profile.work_dir.resolve())
        names = shell_environment(environment()).keys() | {"AGENT_THREAD", "AGENT_SCOPE", "AGENT_OWNER"}
        server["env_vars"] = sorted(names)
        server["tool_timeout_sec"] = 150
        args += ["-c", _mcp_config("research", server, ["run_command"])]
    if profile.request_dir:
        server, tools = request_server(profile.request_dir)
        server["tool_timeout_sec"] = TIMEOUT_SEC
        if profile.research or profile.name == "experiment-report" or (profile.request_dir / "reader.sock").is_socket():
            from .request_tools import READER_KEY
            server["env_vars"] = [READER_KEY]
        args += ["-c", _mcp_config("requests", server, tools)]
    if session_id:
        args += ["resume", str(UUID(session_id))]
    return [*args, "-"]


def final_text(event):
    """CLI の利用確認でも、途中経過は最終回答と区別する。"""
    if event.get("type") == "item.completed":
        item = event.get("item") or {}
        if item.get("type") == "agent_message" and item.get("phase") in (None, "final_answer"):
            return item.get("text", "")


def run_codex(prompt, session_id, model, profile, on_event, env=None):
    """同じ Slack スレッドで保存した ID だけを再開する。途中報告やエラーの生データは送らない。"""
    cmd = command(model, profile, session_id)
    instructions = profile.prompt
    if profile.research:
        instructions += "\n" + (PROFILES_DIR / "codex.md").read_text()
    text = f"{instructions}\n\n## 今回の入力\n\n{profile.turn_input(prompt)}"
    reply = None
    completed = failed = False

    def receive(event):
        nonlocal session_id, reply, completed, failed
        kind = event.get("type")
        if kind == "thread.started":
            session_id = str(UUID(event["thread_id"]))
            event["session_id"] = session_id
        elif (message := final_text(event)) is not None:
            reply = message
        elif kind == "turn.completed":
            completed = True
        elif kind == "turn.failed":
            failed = True
        on_event(event)

    options = {"timeout": 25} if profile.name == "onboarding" else {}
    if profile.cancel:
        options["cancel"] = profile.cancel
    code = stream(cmd, text, profile.work_dir, env, receive, **options)
    # ツールが提案を保存したターンでは、本文を返さず正常終了することがある。
    if not reply and not code and completed and not failed and profile.request_dir and profile.name != "experiment-report":
        from .request_tools import has_proposal
        if has_proposal(profile.request_dir):
            return "追加の回答を取得できませんでした。", session_id, False
    if code or failed or not completed or not reply:
        log.warning("Codex turn incomplete (model=%s exit=%d completed=%s)", model, code, completed)
        return f"Codex から最終回答を受け取れませんでした。CLI のログインと {model} の利用可否を確認してください。", session_id, True
    return reply, session_id, False
