"""Codex の専用アカウントで公開モデルを取得し、次のターンの選択に反映する。"""

import json
import logging
import subprocess
import threading
import time
from pathlib import Path

from ..settings.config import CODEX_BIN, CODEX_STATE_DIR
from ..settings.models import catalog
from .codex import cli_environment

log = logging.getLogger(__name__)
REFRESH_SECONDS = 3600


def visible_models(data: bytes) -> dict[str, str]:
    entries = json.loads(data)
    if not (isinstance(entries, dict) and isinstance(entries.get("models"), list) and entries["models"]):
        raise ValueError("モデル一覧の形式が不正")
    visible = {}
    for item in entries["models"]:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = item.get("slug")
        if isinstance(slug, str) and slug:
            label = item.get("display_name")
            visible[slug] = label if isinstance(label, str) and label.strip() else slug
    if not visible:
        raise ValueError("公開モデルがない")
    return visible


def refresh() -> None:
    result = subprocess.run([CODEX_BIN, "debug", "models"], env=cli_environment(None), cwd=Path.home(),  # noqa: S603
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=True)
    catalog.update_available(visible_models(result.stdout))


def start() -> None:
    # 初回の問い合わせを待つ間も、前回の CLI が取得した一覧で依頼を受けられる。
    try:
        catalog.update_available(visible_models((CODEX_STATE_DIR / "models_cache.json").read_bytes()))
    except (OSError, ValueError):
        pass

    def poll():
        while True:
            try:
                refresh()
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                log.warning("could not update the Codex model catalog (%s)", type(error).__name__)
            time.sleep(REFRESH_SECONDS)

    threading.Thread(target=poll, daemon=True, name="model-catalog").start()
