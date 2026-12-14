"""チャンネルの作業場、実行役の指示、ツール権限を依頼ごとに組み合わせる。

未登録のチャンネルには専用の作業場を作り、閲覧権限を割り当てる。
config/access のガード規則は CLI の PreToolUse フックに渡す。
"""

import json
import logging
import os
import re
import shlex
import sys
import threading
import tomllib
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from ..domain.models import DEFAULT_EFFORT
from ..domain.profile import Profile, select_entry
from ..settings import prompts
from ..settings.config import ACCESS_DIR, ALLOWED_USER_IDS, CHANNELS_FILE, CLAUDE_MD_EXCLUDES, EFFORTS, ROOT_DIR, RUNTIME_DIR, SETTINGS_FILE, WORK_DIR
from ..settings.models import catalog
from . import memory
from .files import write_atomic

log = logging.getLogger(__name__)

DEFAULT_PROFILE = "default"
REGISTER_ROOT = Path(os.environ.get("AGENT_WORKSPACE_ROOT") or RUNTIME_DIR / "workspaces").expanduser().resolve()
READER_PROFILE = "reader"
_register_lock = threading.Lock()

def _mapping():
    return tomllib.loads(CHANNELS_FILE.read_text()) if CHANNELS_FILE.exists() else {}


def entries() -> Iterator[tuple[str, dict]]:
    """channels.toml のチャンネルの対応づけを、(チャンネル名, 表) で返す。"""
    for channel, entry in _mapping().items():
        # "チャンネル" = "プロファイル" と、"チャンネル" = { profile = …, work_dir = … } の 2 通りの書き方がある
        if isinstance(entry, str):
            entry = {"profile": entry}
        if "profile" in entry:
            yield channel, entry


def find(names: set[str], channel_id: str) -> Profile:
    if entry := select_entry(names, entries()):
        return load(entry["profile"], entry)
    work_dir = _channel_workspace(channel_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    return load(READER_PROFILE, {"work_dir": str(work_dir)})


def _channel_workspace(channel_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9]+", channel_id):
        raise ValueError("チャンネル ID が不正")
    return REGISTER_ROOT / channel_id


def register(channel_id: str, names: set[str]) -> tuple[str, Path, bool] | None:
    """登録していないチャンネルを channels.toml に足す。足したら (チャンネル名, 作業場, 作ったか) を返す。

    DM は設定に足さない。作業場の名前には安定したチャンネル ID を使う。
    """
    if not channel_id.startswith(("C", "G")):
        return None
    with _register_lock:
        if not names or select_entry(names, entries()):
            return None
        name = min(names)
        work_dir = _channel_workspace(channel_id)
        created = not work_dir.exists()
        work_dir.mkdir(parents=True, exist_ok=True)
        # Claude は CLAUDE.md しか読まないので、Codex と同じく AGENTS.md を読むようにする
        if not (claude_md := work_dir / "CLAUDE.md").exists():
            claude_md.write_text("@AGENTS.md\n")
        line = f'{json.dumps(name, ensure_ascii=False)} = {{ profile = "{READER_PROFILE}", work_dir = {json.dumps(str(work_dir), ensure_ascii=False)} }}'
        text = CHANNELS_FILE.read_text() if CHANNELS_FILE.exists() else ""
        CHANNELS_FILE.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(CHANNELS_FILE, _insert_channel(text, line))
        log.info("registered channel %s as %s", channel_id, name)
        return name, work_dir, created


def _insert_channel(text, line):
    """最初の表より前の、最後のチャンネルの行の後ろに line を入れる。"""
    lines = text.splitlines()
    header = next((i for i, item in enumerate(lines) if re.match(r"\s*\[", item)), len(lines))
    last = max((i for i, item in enumerate(lines[:header]) if item.startswith('"')), default=None)
    at = header if last is None else last + 1
    result = "\n".join([*lines[:at], line, *lines[at:]]) + "\n"
    tomllib.loads(result)  # 壊れた設定は書かない
    return result


def base_settings() -> dict:
    """共通の設定（config/claude-settings.json）に、リポジトリの CLAUDE.md を読ませない指定を足して返す。"""
    settings = json.loads(SETTINGS_FILE.read_text())
    settings["claudeMdExcludes"] = settings.get("claudeMdExcludes", []) + CLAUDE_MD_EXCLUDES
    deny = settings.setdefault("permissions", {}).setdefault("deny", [])
    path = RUNTIME_DIR / memory.DIRECTORY
    deny.extend((f"Read(/{path}/**)", f"Edit(/{path}/**)"))
    deny.extend((f"Read(/{RUNTIME_DIR}/traces.jsonl)", f"Edit(/{RUNTIME_DIR}/traces.jsonl)"))
    return settings


def load(name: str, channel: dict | None = None) -> Profile:
    """プロファイルを読む。channel は channels.toml のそのチャンネルの表（work_dir・model・effort・toolset・research_history・research_owner・auto_review・nightly_review）。"""
    channel = channel or {}
    settings = base_settings()
    if not name or Path(name).name != name or name == "..":
        raise ValueError("プロファイル名にパスは指定できません")
    prompt = [prompts.STATUS_HINT, prompts.common_instructions()]
    if instructions := prompts.executor_instructions(name):
        prompt.append(instructions)
    access = ACCESS_DIR / f"{name}.json"
    guard_file = ACCESS_DIR / f"{name}.guard.toml"
    if name in ("reader", "research") and not access.is_file():
        raise FileNotFoundError(access)
    if name == "research" and not guard_file.is_file():
        raise FileNotFoundError(guard_file)
    extra = {}
    if access.is_file():
        extra = json.loads(access.read_text())
        permissions = settings.setdefault("permissions", {})
        for kind in ("allow", "deny"):
            permissions[kind] = permissions.get(kind, []) + extra.get(kind, [])
    if guard := guard_file.exists():
        # ガードの規則や承認の状態を、Edit で書き換えさせない（// で始まる規則は絶対パス）
        permissions = settings.setdefault("permissions", {})
        permissions["deny"] = permissions.get("deny", []) + [f"Edit(/{ROOT_DIR}/**)"]
    work_dir = Path(channel["work_dir"]).expanduser() if "work_dir" in channel else WORK_DIR
    if (model := channel.get("model")) is not None and (not isinstance(model, str) or model not in catalog.current()):
        log.warning("unknown model %s for profile %s; using the default", model, name)
        model = None
    if (effort := channel.get("effort", DEFAULT_EFFORT)) not in EFFORTS:
        log.warning("unknown effort %s for profile %s; using the default", effort, name)
        effort = DEFAULT_EFFORT
    toolset = channel.get("toolset", "auto")
    if toolset not in ("auto", "current", "local"):
        raise ValueError("toolset は auto, current, local のいずれかを指定してください")
    owner = channel.get("research_owner")
    if owner is None and len(ALLOWED_USER_IDS) == 1:
        owner = next(iter(ALLOWED_USER_IDS))
    if not isinstance(owner, str) or owner not in ALLOWED_USER_IDS or not re.fullmatch(r"[UW][A-Z0-9]+", owner):
        owner = None
    return Profile(
        name,
        "\n\n".join(prompt),
        json.dumps(settings, ensure_ascii=False),
        work_dir,
        guard,
        model,
        effort,
        guard_file=guard_file if guard else None,
        toolset=toolset,
        research_owner=owner if name == "research" else None,
        auto_review=channel.get("auto_review", True) is True,
        builtin_tools=tuple(extra["builtin_tools"]) if "builtin_tools" in extra else None,
        research_history=channel.get("research_history") is True,
    )


def allow_edit(profile: Profile, folder: Path) -> Profile:
    """folder の下にだけファイルを書けるようにしたプロファイルを返す（// で始まる規則は絶対パス）。"""
    settings = json.loads(profile.settings)
    settings.setdefault("permissions", {}).setdefault("allow", []).append(f"Edit(/{folder}/**)")
    return replace(profile, settings=json.dumps(settings, ensure_ascii=False))


def claude_settings(profile: Profile) -> str:
    """Claude Code に assistant のツールとガードのフックを追加する。"""
    if not (profile.guard_file or profile.memory_file):
        return profile.settings
    settings = json.loads(profile.settings)
    if profile.memory_file:
        settings["autoMemoryEnabled"] = False
    command = shlex.join((sys.executable, "-I", "-m", "research_agent.cli.guard",
                          str(profile.guard_file.resolve()) if profile.guard_file else "", str(profile.memory_file or "")))
    hook = {"type": "command", "command": command, "timeout": 30, "onFailure": "block"}
    settings.setdefault("hooks", {}).setdefault("PreToolUse", []).append({"matcher": "Bash", "hooks": [hook]})
    return json.dumps(settings, ensure_ascii=False)
