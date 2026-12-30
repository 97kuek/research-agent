"""両 CLI が共通で使う手順。毎回説明だけを案内し、本文は要求されたときに読む。"""

import logging
import re
import stat
import sys
from pathlib import Path

import yaml

from .prompts import AGENTS_DIR, PROFILES_DIR

log = logging.getLogger(__name__)
ROOT = AGENTS_DIR / "skills"
# uv はインストール時に配布ファイルをキャッシュとハードリンクすることがある。
_PACKAGED = AGENTS_DIR == Path(__file__).resolve().with_name(".agents")
EXPERIMENT = "実験の準備"
_HEADER = re.compile(r"---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", re.S)


def _contexts(context):
    if context.get("report"):
        return {"report"}
    if context.get("scheduled_research"):
        return {"scheduled"}
    return {key for key in ("research", "admin") if context.get(key)}


def _regular(path):
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and (_PACKAGED or info.st_nlink == 1) and info.st_size <= 256 * 1024


def _metadata(path):
    # 本文を一覧やツールの引数に含めない。壊れたスキルはその一つだけを除外する。
    with path.open(encoding="utf-8") as source:
        header = source.read(8192)
    match = _HEADER.match(header)
    if not match:
        raise ValueError
    data = yaml.safe_load(match[1])
    if not isinstance(data, dict) or data.get("name") != path.parent.name:
        raise ValueError
    description = data.get("description")
    meta = data.get("metadata", {})
    if not isinstance(description, str) or not description.strip() or not isinstance(meta, dict):
        raise ValueError
    scopes = meta.get("research-agent", "research admin scheduled")
    if not isinstance(scopes, str):
        raise ValueError
    return " ".join(description.split())[:1024], scopes.split()


def catalog(context):
    """Bot に同梱した手順を列挙する。作業場や利用者が指定したパスは探索しない。"""
    scopes = _contexts(context)
    if not scopes or ROOT.is_symlink():
        return
    for folder in sorted(ROOT.glob("*")):
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", folder.name) or len(folder.name) > 64:
            continue
        if folder.is_symlink() or not folder.is_dir():
            continue
        path = folder / "SKILL.md"
        try:
            if not _regular(path):
                continue
            description, allowed = _metadata(path)
        except (OSError, ValueError, yaml.YAMLError, RecursionError):
            log.warning("スキルの定義を読み取れません (%s)", folder.name)
            continue
        if scopes.intersection(allowed):
            yield folder.name, description, path


def instructions(context):
    lines = [f"- {name}　{description}" for name, description, _ in catalog(context)]
    if not lines:
        return ""
    return ("\n\n## スキル\n依頼に合うときは read_research_guide の topic に名前を指定して手順を読む。"
            "参考資料は名前に続けて相対パスを指定する。\n" + "\n".join(lines))


def guides(context):
    """表示したスキルと配下の Markdown 資料だけをツールの選択肢にする。"""
    files = {}
    for name, _, path in catalog(context):
        files[name] = path
        for subdir in ("references", "assets"):
            folder = path.parent / subdir
            if folder.is_symlink():
                continue
            for item in sorted(folder.glob("*.md")):
                try:
                    if not item.name.startswith(".") and _regular(item):
                        files[item.relative_to(ROOT).as_posix()] = item
                except OSError:
                    continue
    if context.get("experiments") and (context.get("research") or context.get("report")):
        files[EXPERIMENT] = PROFILES_DIR / "research" / "experiment.md"
    return files


def read(context, topic):
    path = guides(context).get(topic)
    try:
        if path is None or not _regular(path) or path.resolve() != path.absolute():
            raise ValueError("この依頼では参照できない手順です。")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValueError("スキルの資料を読み取れません。") from None
    if match := _HEADER.match(text):
        text = text[match.end():].strip()
    if path.parent.name == "assets":
        text += f"\n\nPython は {sys.executable}、assets は {path.parent}。"
    return text
