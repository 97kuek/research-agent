"""チャンネルごとのプロファイル（追加の指示と権限）。

システムプロンプトには、どのチャンネルでも .agents/profiles/persona.md（共通のペルソナ）を入れる。
そのうえで config/channels.toml でチャンネル名とプロファイル名を対応づけ、
.agents/profiles/<名前>/prompt.md（システムプロンプトに追記）と permissions.json（許可・禁止を追加）を読む。
guard.toml があるプロファイルでは、それを規則にしたガード（guard.py）を Claude の PreToolUse または Codex の run_command から使う。
channels.toml では、チャンネルごとに作業場（work_dir）と、既定のモデル（model）とエフォート（effort）も決められる。
招待時に作成した作業場はチャンネル ID で探し、手動設定の研究はチャンネル名で探す。
ファイルは依頼のたびに読み直すので、編集は再起動なしで反映される。
"""

import json
import logging
import shlex
import sys
import tomllib
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import config, prompts, registry, slack_reader, threadstate
from .prompts import render
from .config import (
    CHANNELS_FILE,
    CLAUDE_MD_EXCLUDES,
    DEFAULT_EFFORT,
    EFFORTS,
    MODELS,
    PERSONA_FILE,
    PROFILES_DIR,
    ROOT_DIR,
    SETTINGS_FILE,
    WORK_DIR,
)

log = logging.getLogger(__name__)

DEFAULT_PROFILE = "default"


@dataclass
class Profile:
    name: str
    prompt: str  # 両 CLI に渡す共通の指示
    settings: str  # claude --settings に渡す JSON
    work_dir: Path = WORK_DIR  # CLI を動かすディレクトリ
    guard: bool = False  # ガードを付けている（承認を受け付けるスレッドを CLI に渡す）
    model: str | None = None  # このチャンネルの既定のモデル（スレッドで未指定のとき）
    effort: str = DEFAULT_EFFORT
    edit_dir: Path | None = None
    attachments: tuple[Path, ...] = ()
    external: bool = False  # 外部共有または共有範囲が分からないチャンネル
    request_dir: Path | None = None  # この依頼だけで使う MCP ツールの受け渡し先
    experiments: bool = True  # Bot の開始カードによる新規実験だけを切り替える。
    turn_hint: str = ""
    transient: bool = False  # 一度だけ実行する処理は CLI の履歴に残さない。
    prompt_versions: dict = field(default_factory=dict, compare=False, repr=False)

    def turn_input(self, text):
        """再開時も、変わり得る設定と添付先を依頼本文と一緒に渡す。"""
        return f"{text}\n\n{self.turn_hint}" if self.turn_hint else text

    @property
    def research(self) -> bool:
        return self.name == "research" and self.guard and not self.external


def workspace_key(profile):
    """内部の既存記録と互換性を保ち、共有範囲が違う場合は別の作業場として照合する。"""
    fields = [str(profile.work_dir.resolve()), profile.name]
    if profile.external:
        fields.append("external")
    return fields


def _normalize(name):
    # 全角・半角や大文字・小文字の違いで一致しなくならないようにそろえる
    return unicodedata.normalize("NFKC", name).lower()


def _mapping():
    # 導入先のチャンネル名と作業場を Git に含めず、配布用の設定例とも混ぜない。
    local = CHANNELS_FILE.with_suffix(".local.toml")
    if local.exists():
        return tomllib.loads(local.read_text())
    return tomllib.loads(CHANNELS_FILE.read_text()) if CHANNELS_FILE.exists() else {}


def entries():
    """channels.toml のチャンネルの対応づけを、(チャンネル名, 表) で返す。"""
    for channel, entry in _mapping().items():
        # "チャンネル" = "プロファイル" と、"チャンネル" = { profile = …, work_dir = … } の 2 通りの書き方がある
        if isinstance(entry, str):
            entry = {"profile": entry}
        if "profile" in entry:
            yield channel, entry


def for_channel(client, channel_id):
    """対話とボタン操作では、照会に失敗したときも作業場を選ばずに戻る。"""
    try:
        return current(client, channel_id)
    except Exception as exc:
        log.warning("チャンネルの作業場を確認できませんでした (%s)", type(exc).__name__)
        return None


def current(client, channel):
    """毎回 Slack で参加状況と現在の名前を照合する。通信失敗時の再試行は呼び出し元が決める。"""
    info = slack_reader.member_channel(client, channel)
    profile = from_info(info) if info is not None else None
    if profile and info.get("is_ext_shared") is not False:
        return replace(profile, external=True)
    return profile


def configured(info):
    """管理者が明示した設定を探す。"""
    names = {_normalize(info[k]) for k in ("name", "name_normalized") if info.get(k)}
    for channel, entry in entries():
        if _normalize(channel) in names:
            return entry
    return None


def from_info(info, *, setup_admin=False):
    """招待時に作った研究は改名後もチャンネル ID で探す。"""
    if not (info.get("name") or info.get("name_normalized")):
        return None
    if folder := registry.lookup(info.get("id")):
        if info.get("is_ext_shared") is not False:
            return None
        # 自動作成した研究は改名後も同じ ID で設定する。作業場は登録済みの場所を保つ。
        options = _mapping().get(info["id"], {})
        enabled = options.get("experiments", True) if isinstance(options, dict) else True
        return load("research", {"work_dir": folder, "experiments": enabled})
    if entry := configured(info):
        if entry["profile"] == "research" and info.get("is_ext_shared") is not False:
            return None
        return load(entry["profile"], entry)
    # 管理先を待つ研究やフォルダ作成に失敗した研究を、共通の作業場で実行しない。
    channel = info.get("id")
    if channel and (setup := threadstate.get(channel + ":setup")):
        if setup.get("blocked") or (not setup_admin and channel != config.ADMIN_CHANNEL_ID):
            return None
    return load(DEFAULT_PROFILE)


def base_settings():
    """Claude Code の共通設定に、Bot の開発文書を除外する指定を足す。"""
    settings = json.loads(SETTINGS_FILE.read_text())
    settings["claudeMdExcludes"] = settings.get("claudeMdExcludes", []) + CLAUDE_MD_EXCLUDES
    return settings


def persona(*, versions=None):
    """研究用の指示を含まない、Slack の共通の返信方針。"""
    return prompts.read(PERSONA_FILE, target=versions).strip() if PERSONA_FILE.exists() else ""


def load(name, channel=None):
    """プロファイルを読む。channel はそのチャンネルの作業場・モデル・実験の設定。"""
    channel = channel or {}
    settings = base_settings()
    # 権限照合でもプロファイルを読む。実行に選んだものだけを Usage に渡す。
    versions = {}
    prompt = [persona(versions=versions)]
    profile_dir = PROFILES_DIR / name
    if (profile_dir / "prompt.md").exists():
        prompt.append(prompts.read(profile_dir / "prompt.md", target=versions))
    if (profile_dir / "permissions.json").exists():
        extra = json.loads((profile_dir / "permissions.json").read_text())
        permissions = settings.setdefault("permissions", {})
        for kind in ("allow", "deny"):
            permissions[kind] = permissions.get(kind, []) + extra.get(kind, [])
    guard_file = profile_dir / "guard.toml"
    if guard := guard_file.exists():
        # bot と同じ python で動かす。フックが落ちたり時間切れになったりしたら、コマンドを止める
        command = f"{shlex.quote(sys.executable)} -I -m src.guard {shlex.quote(str(guard_file))}"
        hook = {"type": "command", "command": command, "timeout": 30, "onFailure": "block"}
        settings.setdefault("hooks", {}).setdefault("PreToolUse", []).append({"matcher": "Bash", "hooks": [hook]})
        # ガードの規則や承認の状態を、Edit で書き換えさせない（// で始まる規則は絶対パス）
        permissions = settings.setdefault("permissions", {})
        permissions["deny"] = permissions.get("deny", []) + [f"Edit(/{ROOT_DIR}/**)"]
    work_dir = Path(channel["work_dir"]).expanduser() if "work_dir" in channel else WORK_DIR
    model = channel.get("model", "").lower() or None
    if model and model not in MODELS:
        log.warning("unknown model %s for profile %s; using the default", model, name)
        model = None
    if (effort := channel.get("effort", DEFAULT_EFFORT)) not in EFFORTS:
        log.warning("unknown effort %s for profile %s; using the default", effort, name)
        effort = DEFAULT_EFFORT
    return Profile(
        name,
        "\n\n".join(prompt).strip(),
        json.dumps(settings, ensure_ascii=False),
        work_dir,
        guard,
        model,
        effort,
        experiments=channel.get("experiments", True) is True,
        prompt_versions=versions,
    )


def allow_edit(profile, folder):
    """folder の下にだけファイルを書けるようにしたプロファイルを返す（// で始まる規則は絶対パス）。"""
    settings = json.loads(profile.settings)
    settings.setdefault("permissions", {}).setdefault("allow", []).append(f"Edit(/{folder}/**)")
    return replace(profile, settings=json.dumps(settings, ensure_ascii=False), edit_dir=folder)


def with_outbox(profile, folder):
    """対話と定期実行で、添付先の書き込み権限と案内を一致させる。"""
    return replace(allow_edit(profile, folder), turn_hint=render("outbox", dir=folder))
