"""チャンネルの作業場、実行役の指示、ツール権限を依頼ごとに組み合わせる。

招待時にチャンネルごとの研究用作業場を用意する。
.agents/access のガード規則は CLI の PreToolUse フックに渡す。
"""

import json
import logging
import os
import re
import threading
import tomllib
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from ...domain.models import DEFAULT_EFFORT
from ...domain.profile import Profile, select_entry
from ..settings import prompts
from ..settings.config import ACCESS_DIR, ALLOWED_USER_IDS, CHANNELS_FILE, CLAUDE_MD_EXCLUDES, EFFORTS, ROOT_DIR, RUNTIME_DIR, SETTINGS_FILE, WORK_DIR
from ..settings.models import catalog
from . import memory, research
from .files import write_atomic

log = logging.getLogger(__name__)

DEFAULT_PROFILE = "research"
REGISTER_ROOT = Path(os.environ.get("AGENT_WORKSPACE_ROOT") or "~/research").expanduser().resolve()
_register_lock = threading.Lock()

def _mapping():
    return tomllib.loads(CHANNELS_FILE.read_text()) if CHANNELS_FILE.exists() else {}


def entries() -> Iterator[tuple[str, dict]]:
    """channels.toml のチャンネルの対応づけを、(チャンネル名, 表) で返す。"""
    for channel, entry in _mapping().items():
        # 旧設定の明示的なプロファイル名は維持する。
        if isinstance(entry, str):
            entry = {"profile": entry}
        if isinstance(entry, dict) and ("work_dir" in entry or "profile" in entry):
            entry.setdefault("profile", DEFAULT_PROFILE)
            yield channel, entry


class UnknownChannel(ValueError):
    """自動登録できる未設定のチャンネル。既存設定の不備とは区別する。"""


def find(names: set[str]) -> Profile:
    if entry := select_entry(names, entries()):
        _prepare_workspace(entry)
        return load(entry["profile"], entry)
    raise UnknownChannel("チャンネルの作業場を確認できません")


def _prepare_workspace(entry: dict) -> None:
    if entry.get("profile") == "research" and entry.get("work_dir"):
        try:
            research.initialize(Path(entry["work_dir"]).expanduser())
        except (OSError, ValueError, RuntimeError) as error:
            log.warning("could not initialize research workspace (%s)", type(error).__name__)


def prepare_workspaces() -> None:
    for _, entry in entries():
        _prepare_workspace(entry)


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
        if not names:
            return None
        if select_entry(names, entries()):
            return None
        name = min(names)
        work_dir = _channel_workspace(channel_id)
        if work_dir.is_symlink():
            raise ValueError("自動登録する作業場にシンボリックリンクは使えません")
        created = not work_dir.exists()
        research.initialize(work_dir)
        text = CHANNELS_FILE.read_text() if CHANNELS_FILE.exists() else ""
        table = f'[{json.dumps(name, ensure_ascii=False)}]\nwork_dir = {json.dumps(str(work_dir), ensure_ascii=False)}\n'
        updated = text.rstrip() + "\n\n" + table if text.strip() else table
        tomllib.loads(updated)
        write_atomic(CHANNELS_FILE, updated)
        log.info("registered channel %s as %s", channel_id, name)
        return name, work_dir, created


def _read_settings(path: Path) -> dict:
    # 旧形式で指定した独自の権限ファイルも引き続き使える。
    text = path.read_text()
    return tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)


def base_settings() -> dict:
    """共通の設定（.agents/access/base.toml）に、リポジトリの CLAUDE.md を読ませない指定を足して返す。"""
    settings = _read_settings(SETTINGS_FILE)
    settings["claudeMdExcludes"] = settings.get("claudeMdExcludes", []) + CLAUDE_MD_EXCLUDES
    deny = settings.setdefault("permissions", {}).setdefault("deny", [])
    for directory in (memory.DIRECTORY, "logs", "state"):
        path = RUNTIME_DIR / directory
        deny.extend((f"Read(/{path}/**)", f"Edit(/{path}/**)"))
    return settings


def research_owner(channel: dict) -> str | None:
    owner = channel.get("research_owner")
    if owner is None and len(ALLOWED_USER_IDS) == 1:
        owner = next(iter(ALLOWED_USER_IDS))
    if not isinstance(owner, str) or owner not in ALLOWED_USER_IDS or not re.fullmatch(r"[UW][A-Z0-9]+", owner):
        owner = None
    return owner


def load(name: str, channel: dict | None = None) -> Profile:
    """権限プロファイルと channels.toml のチャンネル設定を組み合わせる。"""
    channel = channel or {}
    if name == "reader":
        raise ValueError("旧 reader 設定では実行できません。専用の work_dir を設定し、profile を削除してください。")
    settings = base_settings()
    if not name or Path(name).name != name or name == "..":
        raise ValueError("プロファイル名にパスは指定できません")
    prompt = [prompts.common_instructions()]
    if instructions := prompts.executor_instructions(name):
        prompt.append(instructions)
    access = ACCESS_DIR / f"{name}.toml"
    guard_file = ACCESS_DIR / f"{name}.guard.toml"
    if name != "research" and not access.exists() and not guard_file.exists():
        legacy = ROOT_DIR / "config" / "access"
        access, guard_file = legacy / f"{name}.json", legacy / f"{name}.guard.toml"
    if name == "research" and not access.is_file():
        raise FileNotFoundError(access)
    if name == "research" and not guard_file.is_file():
        raise FileNotFoundError(guard_file)
    extra = {}
    if access.is_file():
        extra = _read_settings(access)
        if access.suffix == ".toml" and (set(extra) - {"permissions", "builtin_tools"} or not isinstance(extra.get("permissions"), dict)):
            raise ValueError(f"{access.name} の権限は [permissions] に書いてください")
        additions = extra.get("permissions", extra)
        permissions = settings.setdefault("permissions", {})
        for kind in ("allow", "deny"):
            permissions[kind] = permissions.get(kind, []) + additions.get(kind, [])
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
        research_owner=research_owner(channel) if name == "research" else None,
        auto_review=channel.get("auto_review") is True,
        research_canvas=channel.get("research_canvas"),
        builtin_tools=tuple(extra["builtin_tools"]) if "builtin_tools" in extra else None,
        research_history=channel.get("research_history") is True,
        operations=channel.get("operations") is True,
    )


def allow_edit(profile: Profile, folder: Path) -> Profile:
    """folder の下にだけファイルを書けるようにしたプロファイルを返す（// で始まる規則は絶対パス）。"""
    settings = json.loads(profile.settings)
    settings.setdefault("permissions", {}).setdefault("allow", []).append(f"Edit(/{folder}/**)")
    return replace(profile, settings=json.dumps(settings, ensure_ascii=False))
