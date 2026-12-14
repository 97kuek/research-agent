"""研究用 CLI に提示するローカル作業向けのツール。承認と読み書きの権限は別に検査する。"""

from dataclasses import replace

from ..domain.models import Model
from ..domain.profile import Profile

LOCAL_TOOLS = ("Read", "Glob", "Grep", "Bash", "Edit", "Write", "TaskCreate", "TaskUpdate", "TaskGet", "TaskList", "TodoWrite")


def for_turn(profile: Profile, target: Model, *, report: bool) -> Profile:
    return replace(profile, target=target, toolset=profile.toolset_for(report=report))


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
    return f"{backend}|{profile.toolset}|{tools}|{profile.settings}"
