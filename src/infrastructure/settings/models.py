"""モデル設定の検証と読み直し。単独で実行すると候補ファイルを検証する。"""

import argparse
import logging
import re
import shutil
import threading
import tomllib
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from ...domain.models import DEFAULT_CODEX_MODEL, DEFAULT_MODEL, Model, latest_in_family
from .config import CLAUDE_BIN, CODEX_BIN, PREFERRED_MODEL
from .contracts import AGENTS_DIR

MODEL_FILE = AGENTS_DIR / "models.toml"
log = logging.getLogger(__name__)


def parse(data: bytes, available: Mapping[str, str] | None = None) -> Mapping[str, Model]:
    raw = tomllib.loads(data.decode("utf-8"))
    models = {}
    for alias, spec in raw.items():
        if alias == "gpt" or not re.fullmatch(r"[a-z][a-z0-9_-]*", alias):
            raise ValueError(f"モデルの別名が不正: {alias!r}")
        if not isinstance(spec, dict) or set(spec) - {"family", "pinned"} != {"backend", "id", "label"}:
            raise ValueError(f"{alias} には backend・id・label が必要")
        family = spec.pop("family", None)
        pinned = spec.pop("pinned", False)
        model = Model(**spec)
        if model.backend not in ("claude", "codex"):
            raise ValueError(f"{alias} の backend は claude または codex を指定する")
        if not isinstance(model.id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", model.id):
            raise ValueError(f"{alias} の id が不正")
        if not isinstance(model.label, str) or not model.label.strip() or not model.label.isprintable():
            raise ValueError(f"{alias} の label が不正")
        if type(pinned) is not bool or (pinned and family is not None):
            raise ValueError(f"{alias} の pinned は真偽値で指定し、旧形式の family と併用しない")
        match = re.fullmatch(r"gpt-[0-9]+(?:\.[0-9]+)*-([a-z0-9]+(?:-[a-z0-9]+)*)", model.id) if model.backend == "codex" else None
        # 旧形式では別名と異なる系列も明示できた。既存の独自設定はそのまま使う。
        if family is not None and (not match or family != match[1]):
            raise ValueError(f"{alias} の family と基準の id が一致しない")
        if match and not pinned and (family or alias) == match[1]:
            model = latest_in_family(match[1], model, available or {})
        models[alias] = model
    if not models:
        raise ValueError("モデルを1つ以上指定してください")
    for alias, backend in {DEFAULT_MODEL: "claude", DEFAULT_CODEX_MODEL: "codex"}.items():
        required = any(m.backend == backend for m in models.values())
        if (alias in models and models[alias].backend != backend) or (required and alias not in models):
            raise ValueError(f"{alias} には {backend} のモデルが必要")
    return MappingProxyType(models)


class ModelCatalog:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._active = None
        self._previous = None
        self._available = {}

    def default(self, models=None) -> str:
        models = models or self.current()
        alias = PREFERRED_MODEL
        if not alias:
            codex_only = not shutil.which(CLAUDE_BIN) and shutil.which(CODEX_BIN)
            alias = DEFAULT_CODEX_MODEL if DEFAULT_MODEL not in models or (codex_only and DEFAULT_CODEX_MODEL in models) else DEFAULT_MODEL
        if alias not in models:
            raise ValueError("AGENT_DEFAULT_MODEL を .agents/models.toml の別名に合わせてください")
        return alias

    def resolve(self, alias: str | None = None) -> Model:
        models = self.current()
        return models[alias or self.default(models)]

    def current(self) -> Mapping[str, Model]:
        # 読み取りから入れ替えまでを直列化し、並行する依頼が古い版を後から有効にするのを防ぐ。
        with self._lock:
            try:
                data = self.path.read_bytes()
                if self._active is None or data != self._previous:
                    candidate = parse(data, self._available)
                    self._active = candidate
                    self._previous = data
            except (ValueError, OSError) as error:
                if self._active is None:
                    raise
                log.warning("keeping the previous model configuration: %s", error)
            return self._active


    def update_available(self, available: Mapping[str, str]) -> None:
        """最後に受理した設定で新しい一覧を解決し、全系列を一度に切り替える。"""
        with self._lock:
            if self._previous is not None and self._active is not None:
                updated = parse(self._previous, available)
                for alias, model in updated.items():
                    if model != self._active[alias]:
                        log.info("model update %s: %s -> %s", alias, self._active[alias].id, model.id)
                self._active = updated
            self._available = dict(available)


catalog = ModelCatalog(MODEL_FILE)


def main() -> None:
    parser = argparse.ArgumentParser(description="Slack assistant のモデル設定を検証する")
    parser.add_argument("file", nargs="?", type=Path, default=MODEL_FILE)
    args = parser.parse_args()
    try:
        models = parse(args.file.read_bytes())
    except (ValueError, OSError) as error:
        parser.exit(1, f"モデル設定エラー: {error}\n")
    for alias, model in models.items():
        print(f"{alias} -> {model.backend} / {model.id} ({model.label})")


if __name__ == "__main__":
    main()
