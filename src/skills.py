"""両 CLI が共通で使う手順。毎回説明だけを案内し、本文は要求されたときに読む。"""

import logging
import re
import stat
import sys
from functools import lru_cache

import yaml

from . import AGENTS_DIR, PACKAGED

log = logging.getLogger(__name__)
ROOT = AGENTS_DIR / "skills"
_HEADER = re.compile(r"---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", re.S)


def _contexts(context):
    if context.get("skill_library"):
        scopes = {"research", "experiment", "scheduled", "report"}
        if context.get("admin"):
            scopes.add("admin")
        return scopes
    if context.get("scheduled_research"):
        return {"scheduled"}
    scopes = {"report"} if context.get("report") else {key for key in ("research", "admin") if context.get(key)}
    if context.get("experiments") and scopes.intersection({"research", "report"}):
        scopes.add("experiment")
    return scopes


def _regular(path):
    # uv はインストール時に配布ファイルをキャッシュとハードリンクすることがある。
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and (PACKAGED or info.st_nlink == 1) and info.st_size <= 256 * 1024


def _metadata(path):
    # 本文を一覧やツールの引数に含めない。壊れたスキルはその一つだけを除外する。
    with path.open(encoding="utf-8") as source:
        header = source.read(8192)
    match = _HEADER.match(header)
    if not match:
        raise ValueError
    return _parse_metadata(path.parent.name, match[1])


@lru_cache(maxsize=32)
def _parse_metadata(name, header):
    """読み取った見出しだけを再利用し、ファイルの安全性と利用範囲は毎回確かめる。"""
    data = yaml.safe_load(header)
    if not isinstance(data, dict) or data.get("name") != name:
        raise ValueError
    description = data.get("description")
    meta = data.get("metadata", {})
    if not isinstance(description, str) or not description.strip() or not isinstance(meta, dict):
        raise ValueError
    scopes = meta.get("research-agent", "research admin scheduled")
    if not isinstance(scopes, str):
        raise ValueError
    return " ".join(description.split())[:1024], scopes.split()


def definitions(skill=None):
    """Bot 同梱の定義を読む。利用者が指定した文字列をファイルパスに使わない。"""
    if ROOT.is_symlink():
        return
    for folder in sorted(ROOT.glob("*")):
        if skill is not None and folder.name != skill:
            continue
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
        yield folder.name, description, path, allowed


def catalog(context, entries=None):
    """設定一覧と実行の権限は同じ定義からそれぞれ絞る。"""
    scopes = _contexts(context)
    if not scopes:
        return
    if entries is None:
        entries = definitions()
    for name, description, path, allowed in entries:
        if scopes.intersection(allowed) and name not in context.get("other_skills", ()):
            yield name, description, path


def instructions(context):
    routes = context.get("skill_models", {})
    local, delegated = [], []
    for name, description, _ in catalog(context):
        if choice := routes.get(name):
            delegated.append(f"- {name}（{choice['model']} / {choice['effort']}）　{description}")
        else:
            local.append(f"- {name}　{description}")
    parts = []
    if local:
        parts.append("## 自分で使うスキル\n必要な手順を read_research_guide で読む。\n" + "\n".join(local))
    if delegated:
        parts.append("## 本人が担当モデルを指定した作業\n以下に当てはまる部分は、手元の資料だけで答えられる場合も"
                     "必ず run_skill に任せる。根拠の確認までまとめて依頼し、結果を待つ。"
                     "返った根拠を点検し、結論に関わる不足や矛盾だけ追加で確かめる。"
                     "引用する結果には、担当が確認した版のURLと該当箇所をそのまま添える。複数の担当には必要な順に依頼する。"
                     "設定の相談だけなら作業は不要。\n" + "\n".join(delegated))
    return "".join("\n\n" + part for part in parts)


def guides(context, skill=None):
    """実際に読むスキルの手順と Markdown 資料だけを照合する。"""
    files = {}
    for name, _, path in catalog(context, definitions(skill)):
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
    return files


def _section(text, heading):
    """参考資料の導入と該当節（小見出しを含む）を返す。曖昧なときは全文を保つ。"""
    sections = re.split(r"(?m)(?=^##[ \t]+)", text)
    # コード例の中にある見出しで分割しそうな場合は例を丸ごと渡す。
    if any(len(re.findall(r"(?m)^ {0,3}(?:`{3,}|~{3,})", part)) % 2 for part in sections):
        return text
    matches = [part for part in sections[1:] if heading in part.partition("\n")[0][2:]]
    if len(matches) != 1:
        return text
    titles = "、".join(part.partition("\n")[0][2:].strip() for part in sections[1:])
    return f"{sections[0]}節一覧　{titles}\n\n{matches[0]}"


def read(files, topic, section=None):
    """同じ呼び出しで検査した一覧を使い、開く直前にもファイルの種類と場所を確かめる。"""
    path = files.get(topic)
    try:
        if path is None or not _regular(path) or path.resolve() != path.absolute():
            raise ValueError("この依頼では参照できない手順です。")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValueError("スキルの資料を読み取れません。") from None
    if match := _HEADER.match(text):
        text = text[match.end():].strip()
    if path.name == "SKILL.md":
        # 本文にリンクのない資料も、手順を読んだ時点で見つけられるようにする。
        extra = [key for key in files if key.startswith(topic + "/") and key.removeprefix(topic + "/") not in text]
        if extra:
            text += "\n\n参考資料　" + "、".join(extra)
    if section and path.parent.name == "references":
        text = _section(text, section)
    if path.parent.name == "assets":
        text += f"\n\nPython は {sys.executable}、assets は {path.parent}。"
    return text
