"""JSON の状態ファイルを読み書きする。読み出しから更新までのロックは呼び出し側で持つ。"""

import json
import os
import tempfile
from pathlib import Path


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def write(path, state):
    """同じディレクトリに書き終えたファイルを置き換え、途中の内容を読ませない。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(json.dumps(state, ensure_ascii=False, separators=(",", ":")))
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
