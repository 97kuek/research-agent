"""セッションを切り替えるときに引き継ぐ履歴の範囲。"""

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal

IDLE_SECONDS = 7 * 86400


def excerpt(text: str, limit: int) -> str:
    """長い原文の変更もセッションの差分判定に含める。"""
    if len(text) <= limit:
        return text
    version = hashlib.sha256(text.encode()).hexdigest()[:12]
    gap = f"\n…（抜粋・版 {version}）…\n"
    size = (limit - 2 * len(gap)) // 3
    middle = (len(text) - size) // 2
    return gap.join((text[:size], text[middle:middle + size], text[-size:]))


RESOLVED = "<details><summary>整理済みの課題</summary>"

# 旧メモの見出しだけを読み替える。本文や過去の決定は書き換えない。
_LEGACY_HEADINGS = {
    "研究の問い": "今の問い",
    "今の比較基準": "仮説・制約・評価条件",
    "決めたことと理由": "決めた方針と理由",
    "まだ決めていないこと": "未解決の課題",
}


def research_sections(text: str):
    for section in re.split(r"(?=^## )", text, flags=re.MULTILINE):
        heading, newline, body = section.partition("\n")
        if not heading.startswith("## "):
            yield "", section
            continue
        title = heading[3:].strip()
        title = _LEGACY_HEADINGS.get(title, title)
        if title == "未解決の課題" and RESOLVED in body:
            before, _, archive = body.partition(RESOLVED)
            if "</details>" in archive:
                body = before + archive.partition("</details>")[2]
        yield title, f"## {title}{newline}{body}"


def research_context(text: str, *, compact: bool = False) -> dict[str, str]:
    """合意した方針を独立に差分送信。旧形式でも本文を捨てない。"""
    constraints, decisions, other = [], [], []
    for title, section in research_sections(text):
        if title and not section.partition("\n")[2].strip():
            continue
        if title in ("合意事項", "仮説・制約・評価条件"):
            constraints.append(section)
        elif title in ("研究テーマ", "今の問い", "分かったこと", "次の判断") or (not compact and title == "決めた方針と理由"):
            decisions.append(section)
        elif title == "判断の履歴" and section.partition("\n")[2].lstrip().startswith("<details>"):
            continue
        else:
            other.append(section)
    # 長い採否の履歴の途中にある現行の制約を埋もれさせない。
    history = "".join(decisions)
    current = excerpt("".join(constraints), 2400 - min(len(history), 600))
    current += excerpt(history, 2400 - len(current))
    # 会話では現在の問いと合意だけを渡す。旧メモは本文を残す。
    details = "" if compact and current else excerpt("".join(other), 2400 if compact else 3600)
    return {"decisions": current, "research": details}


@dataclass(frozen=True)
class Session:
    """同じ依頼で参照する実行先の状態。保存するときは最新の記録に反映する。"""

    id: str | None = None
    handoff: tuple[bool, str | None] = (False, None)
    renewal_due: bool = False
    note_versions: dict[str, str] | None = None
    seen: str | None = None


def renewal_due(entry: dict, backend: str, ts: str) -> bool:
    """使用中の会話の圧縮は CLI に任せ、長く離れた場合だけ引き継ぐ。"""
    seen = entry.get("seen", {}).get(backend)
    return bool(entry.get(backend)) and seen is not None and Decimal(ts) - Decimal(seen) >= IDLE_SECONDS


def handoff_since(entry: dict, mine: str) -> tuple[bool, str | None]:
    other = "claude" if mine == "codex" else "codex"
    own_seen, other_seen = entry["seen"].get(mine), entry["seen"].get(other)
    other_ran = other_seen is not None or entry.get(other) is not None
    if not other_ran:
        return False, None
    if own_seen is None:
        return True, None
    # 時刻を記録する前に動いた実行先には時刻がない。自分の記録があれば、そのときにもう渡している
    return other_seen is not None and Decimal(other_seen) > Decimal(own_seen), own_seen
