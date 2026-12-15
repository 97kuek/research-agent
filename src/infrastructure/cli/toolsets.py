"""両 CLI の実行場所とフックを決め、モデルに提示するツールを選ぶ。"""

import json
import shlex
import sys
from dataclasses import replace
from pathlib import Path

from ...domain.models import Model
from ...domain.profile import Profile
from ..settings.contracts import AGENTS_DIR, ROOT_DIR

LOCAL_TOOLS = ("Read", "Glob", "Grep", "Bash", "Edit", "Write", "TaskCreate", "TaskUpdate", "TaskGet", "TaskList", "TodoWrite")


def for_turn(profile: Profile, target: Model, *, report: bool) -> Profile:
    return replace(profile, target=target, toolset=profile.toolset_for(report=report))


def runs_on_host(profile: Profile) -> bool:
    """信頼した研究用の作業場と実行権限がそろう場合だけ、両 CLI のシェルを直接動かす。"""
    if not profile.is_research or not profile.guard:
        return False
    work, root = profile.work_dir.resolve(), ROOT_DIR.resolve()
    if work.is_relative_to(root) or root.is_relative_to(work):
        return False
    permissions = json.loads(profile.settings).get("permissions", {})
    required = {"Bash", "Edit", "Write"}
    return required.issubset(permissions.get("allow", ())) and required.isdisjoint(permissions.get("deny", ()))


def hook_command(profile: Profile, thread: str = "", journal: Path | None = None) -> str:
    """フックには依頼ごとのパスだけを渡し、どちらの CLI でも同じ規則を読む。"""
    script = AGENTS_DIR / "hooks" / "pre_tool_use.py"
    if not script.is_file():
        raise FileNotFoundError(script)
    return shlex.join((sys.executable, "-I", str(script), str(profile.guard_file.resolve()) if profile.guard_file else "",
                       str(profile.memory_file or ""), str(profile.work_dir.resolve()), thread, str(journal or "")))


def builtins(profile: Profile) -> tuple[str, ...] | None:
    if profile.builtin_tools is not None:
        return profile.builtin_tools
    return LOCAL_TOOLS if profile.toolset == "local" else None


def claude_tools(tools: tuple[str, ...] | None) -> list[str]:
    if tools is None:
        return []
    return ["--tools", ",".join(tools), "--strict-mcp-config"]


def codex_web(enabled: bool) -> str:
    return 'web_search = "live"' if enabled else 'web_search = "disabled"'


CODEX_LOCAL = (codex_web(False), "features.apps=false")


def version_input(profile: Profile, backend: str) -> str:
    """CLI に渡すツール指定と権限を版の計算に使う。"""
    if backend == "codex":
        tools = CODEX_LOCAL if profile.toolset == "local" else profile.builtin_tools
    else:
        tools = builtins(profile)
    return f"{backend}|{profile.toolset}|{tools}|{runs_on_host(profile)}|{profile.settings}"
