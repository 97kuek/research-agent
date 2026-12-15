"""会話で使うモデルと、既存セッションを続けるときの選択規則。"""

import re
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Model:
    backend: str
    id: str
    label: str


DEFAULT_MODEL = "opus"
DEFAULT_EFFORT = "high"
DEFAULT_CODEX_MODEL = "sol"
REPORTER_MODEL = DEFAULT_MODEL


def select_alias(models: Mapping[str, Model], backend: str | None, requested: str | None, channel_default: str | None, default: str = DEFAULT_MODEL) -> str:
    if requested:
        return requested
    if channel_default is not None and channel_default in models and (backend is None or models[channel_default].backend == backend):
        return channel_default
    if backend is None or models[default].backend == backend:
        return default
    return DEFAULT_CODEX_MODEL if backend == "codex" else DEFAULT_MODEL


def latest_in_family(family: str, fallback: Model, available: Mapping[str, str]) -> Model:
    """同じ系列の公開版を数値順に選ぶ。設定の基準版より古ければ更新しない。"""
    pattern = re.compile(rf"gpt-([0-9]+(?:\.[0-9]+)*)-{re.escape(family)}")

    def version(match):
        return tuple(map(int, match[1].split(".")))

    selected = fallback
    highest = version(pattern.fullmatch(fallback.id))
    for model_id, label in available.items():
        if (match := pattern.fullmatch(model_id)) and version(match) > highest:
            highest = version(match)
            selected = Model("codex", model_id, label)
    return selected
