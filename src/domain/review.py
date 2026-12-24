"""実験の根拠と振り返り。元の記録・研究者の判断・見直せる仮説を区別する。"""

import hashlib
import json
import re
from dataclasses import dataclass, replace

from .sessions import RESOLVED, excerpt
from .verification import ENTRY_ID, grounded

REVIEW_DIRECTIVE = "[[review]]"
MARKER = re.compile(rf"^<!-- research-agent:({ENTRY_ID}) -->$", re.MULTILINE)
NEXT_SECTION = re.compile(r"^#{1,2} ", re.MULTILINE)
CORRECTION = re.compile(r"^<!-- correction -->[ \t]*$", re.MULTILINE)
START = "<!-- review:start -->"
END = "<!-- review:end -->"
PROGRESS_START = "<!-- progress:start -->"
PROGRESS_END = "<!-- progress:end -->"
EVIDENCE_LIMIT = 1200
FOCUS_LIMIT = 24_000


# 例外名だけを記録し、生成文や研究内容はログに残さない。
class InvalidFinding(ValueError):
    """知見が空か、安全に表示できない。"""


class InvalidReviewSource(ValueError):
    """引用先と対象が一致しない。"""


class UnverifiedMeasurement(ValueError):
    """根拠にない数値を含む。"""


class ReviewConflict(ValueError):
    """生成中に研究メモか実験記録が変わった。"""


def ledger_entries(ledger: str, channel: str, *, corrected: set[str] | None = None) -> dict[str, str]:
    """検索と引用で同じ境界を使い、監視外の記録を混ぜない。"""
    parts = MARKER.split(ledger)
    entries = {}
    for key, body in zip(parts[1::2], parts[2::2], strict=True):
        if not key.startswith(channel + ":"):
            continue
        # 次の監視 ID より前に、監視外の集計や別の計画が追記されることがある。
        body = body.strip().removeprefix(f'<a id="{key}"></a>\n')
        offset = 1 if body.startswith("## ") else 0
        if section := NEXT_SECTION.search(body, offset):
            body = body[:section.start()].rstrip()
        if key in entries:
            raise ValueError("実験 ID が重複しています")
        # 訂正前の原文は実験記録に残し、照合と検索には最後の訂正以降だけを使う。
        revisions = CORRECTION.split(body)
        if corrected is not None and len(revisions) > 1:
            corrected.add(key)
        entries[key] = revisions[-1].strip()
    return entries


def find_entries(ledger: str, channel: str, query: str) -> dict[str, str]:
    """語をすべて含む実験を新しい順に返す。訂正は元の実験の末尾に残す。"""
    terms = query.casefold().split()
    if not 1 <= len(terms) <= 8 or len(query) > 200:
        raise ValueError("検索語の数または長さが不正です")
    matches = {}
    for key, body in reversed(ledger_entries(ledger, channel).items()):
        text = body.casefold()
        if all(term in text or term in key.casefold() for term in terms):
            snippet = excerpt(body, 900)
            for term in terms:
                if term in text and term not in snippet.casefold():
                    at = text.index(term)
                    snippet = body[:130] + "\n…\n" + body[max(0, at-100):at+320] + "\n…\n" + body[-320:]
                    break
            matches[key] = snippet
            if len(matches) == 5:
                break
    return matches


def evidence(ledger: str, channel: str, focus: str | None, *, nightly: bool = False) -> dict[str, str]:
    """同じチャンネルで記録した直近の実験と、今回の対象を渡す。"""
    entries = ledger_entries(ledger, channel)
    items = list(entries.items())
    # 長期の傾向も追えるように、夜間だけ過去の期間からも最大20件を均等に抽出する。
    past = items[:-20] if nightly else []
    if len(past) > 20:
        past = [past[i * (len(past) - 1) // 19] for i in range(20)]
    recent = dict(past + items[-20:])
    if focus:
        if focus not in entries:
            raise InvalidReviewSource("対象の実験が実験記録にありません")
        recent[focus] = entries[focus]
    # 今回の測定値は途中の表にあることが多い。巨大な節だけは従来の版付き抜粋に戻す。
    return {key: body if key == focus and len(body) <= FOCUS_LIMIT else excerpt(body, EVIDENCE_LIMIT)
            for key, body in recent.items()}


def review_version(snapshot: tuple[str, str], entries: dict[str, str]) -> str:
    """手動で取得した資料が保存時にも同じかを確かめる。"""
    return hashlib.sha256(json.dumps([snapshot, entries]).encode()).hexdigest()[:16]


def source_version(entries: dict[str, str], keys) -> str:
    return hashlib.sha256(json.dumps([(k, excerpt(entries[k], EVIDENCE_LIMIT)) for k in keys]).encode()).hexdigest()


def _fold_resolved(text: str, resolved: tuple[str, ...]) -> str:
    """夜間に照合できた単独の箇条書きだけを同じ節に折りたたむ。原文は残す。"""
    section = re.search(r"(?ms)^## 未解決の課題\n(.*?)(?=^#|^<!--|\Z)", text)
    if not section:
        return text
    current, marker, history = section[1].partition(RESOLVED)
    lines = current.splitlines(keepends=True)
    if (marker and "</details>" not in history) or any(line.strip() and not line.startswith("- ") for line in lines):
        return text
    moved = [line for line in lines if line.rstrip("\n") in resolved]
    if not moved:
        return text
    kept = [line for line in lines if line not in moved]
    archive = history.lstrip("\n") if marker else "\n</details>\n\n"
    body = "".join(kept).rstrip() + "\n\n" + RESOLVED + "\n\n" + "".join(moved).rstrip() + "\n" + archive
    return text[:section.start(1)] + body + text[section.end(1):]


@dataclass(frozen=True)
class Review:
    finding: str
    caveat: str
    next_step: str
    sources: tuple[str, ...]
    rule: str
    lesson: str
    progress: bool = False
    advice: str = ""
    basis: str = ""
    resolved: tuple[str, ...] = ()
    save: bool = False

    @property
    def summary(self) -> str:
        """確認済みの文章だけを返す。保存候補は別途ボタンで提示する。"""
        return "\n".join(filter(None, (self.finding, self.caveat, self.next_step)))

    @classmethod
    def parse(cls, text: str, entries: dict[str, str], focus: str | None, *, nightly: bool = False) -> "Review | None":
        if match := re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", text, re.DOTALL):
            text = match[1]
        data = json.loads(text)
        if isinstance(data, dict) and set(data) == {"unchanged"} and data["unchanged"] is True:
            return None
        if not isinstance(data, dict):
            raise TypeError("振り返りの形式が不正です")

        def field(name: str) -> str:
            value = data.get(name)
            if not isinstance(value, str) or any(c in value for c in "<>"):
                return ""
            # JSON 文字列内の折り返しは一行に戻し、その後で数値も検査する。
            line = re.sub(r"[\t\r\n]+", " ", value) if name in ("finding", "caveat") else value
            line = line.strip(" 　")
            return line if line.replace("　", " ").isprintable() else ""

        def proposal(name: str) -> str:
            # Slack の確認画面で本人が全文を読める候補だけを出す。
            text = field(name)
            return text if len(text) <= 300 else ""

        finding = field("finding")
        if not finding:
            raise InvalidFinding("finding")
        sources = data.get("sources")
        if not isinstance(sources, list) or not 1 <= len(sources) <= len(entries) or not all(isinstance(k, str) and k in entries for k in sources):
            raise InvalidReviewSource("実験記録にない実験です")
        if focus and focus not in sources:
            raise InvalidReviewSource("対象の実験が抜けています")
        source = {key: entries[key] for key in sources}
        if not grounded(finding + "\n" + field("caveat"), source):
            raise UnverifiedMeasurement("引用した実験で確認できない数値です")
        # 手動の総括は回答だけが既定。夜間と実験終了時の保存は呼び出し側の設定に従う。
        save = nightly or focus is not None or data.get("save") is True
        rule = proposal("rule") if save else ""
        if not grounded(rule, source):
            rule = ""
        lesson = proposal("lesson") if save else ""
        if len(set(sources)) < 2 or re.search(r"[/@#0-9０-９]|https?:|www\.", lesson, re.IGNORECASE):
            lesson = ""
        keys = tuple(dict.fromkeys(sources))
        lines = data.get("resolved") if nightly else None
        resolved = tuple(s for s in lines if isinstance(s, str) and s.startswith("- ")) if isinstance(lines, list) else ()
        next_step = field("next")
        return cls(finding, field("caveat"), next_step if grounded(next_step, source) else "", keys, rule, lesson,
                   basis=source_version(entries, keys), resolved=resolved, save=save)

    def for_experiment(self) -> "Review":
        return replace(self, rule="", lesson="", progress=True)

    def for_night(self, rules: str) -> "Review":
        """夜間の提案は研究メモの参考情報にとどめ、原則の承認候補を作らない。"""
        return replace(self, rule="", advice="" if self.rule in rules else self.rule)

    def update(self, research: str, date: str) -> str:
        """管理する部分だけを交換する。境界が壊れているときは原文を残す。"""
        start, end, title = START, END, "実験から分かったこと"
        if self.progress:
            start, end, title = PROGRESS_START, PROGRESS_END, "直近の実験"
        # 二つの管理欄が重なっていると一方の更新がもう一方の記録を消してしまう。
        for left, right in ((START, END), (PROGRESS_START, PROGRESS_END)):
            if left not in research and right not in research:
                continue
            if research.count(left) != 1 or research.count(right) != 1 or research.index(left) > research.index(right):
                raise ValueError("RESEARCH.md の振り返り欄が不正です")
        if START in research and PROGRESS_START in research and not (research.index(END) < research.index(PROGRESS_START) or research.index(PROGRESS_END) < research.index(START)):
            raise ValueError("RESEARCH.md の振り返り欄が重複しています")
        if self.resolved:
            research = _fold_resolved(research, self.resolved)
        points = (("注意点", self.caveat), ("次の問い", self.next_step), ("比較するときの参考", self.advice))
        details = "".join(f"\n\n**{label}**　{text}" for label, text in points if text)
        sources = "\n".join(f"- `{key}`" for key in self.sources)
        body = (f"{start}\n<!-- basis:{self.basis} -->\n## {title}（{date}）\n\n{self.finding}{details}\n\n"
                f"<details>\n<summary>根拠となる実験（EXPERIMENTS.md）</summary>\n\n{sources}\n\n</details>\n{end}")
        if start not in research and end not in research:
            return (research or "# 研究の現在地\n").rstrip() + "\n\n" + body + "\n"
        return research.partition(start)[0] + body + research.partition(end)[2]
