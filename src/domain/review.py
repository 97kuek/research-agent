"""実験の根拠と振り返り。元の記録・研究者の判断・見直せる仮説を区別する。"""

import json
import re
from dataclasses import dataclass, replace

REVIEW_DIRECTIVE = "[[review]]"
MARKER = re.compile(r"^<!-- research-agent:([A-Z0-9]+:[0-9.]+:[0-9.]+) -->$", re.MULTILINE)
NEXT_SECTION = re.compile(r"^#{1,2} ", re.MULTILINE)
START = "<!-- review:start -->"
END = "<!-- review:end -->"
PROGRESS_START = "<!-- progress:start -->"
PROGRESS_END = "<!-- progress:end -->"


def evidence(ledger: str, channel: str, focus: str | None, *, nightly: bool = False) -> dict[str, str]:
    """同じチャンネルで記録した直近の実験と、今回の対象を渡す。"""
    parts = MARKER.split(ledger)
    entries = {}
    for key, body in zip(parts[1::2], parts[2::2], strict=True):
        if not key.startswith(channel + ":"):
            continue
        # 次の監視 ID より前に、監視外の集計や別の計画が追記されることがある。
        body = body.strip()
        offset = 1 if body.startswith("## ") else 0
        if section := NEXT_SECTION.search(body, offset):
            body = body[:section.start()].rstrip()
        entries[key] = body[:1200]
    items = list(entries.items())
    # 長期の傾向も追えるように、夜間だけ過去の期間からも最大20件を均等に抽出する。
    past = items[:-20] if nightly else []
    if len(past) > 20:
        past = [past[i * (len(past) - 1) // 19] for i in range(20)]
    recent = dict(past + items[-20:])
    if focus:
        if focus not in entries:
            raise ValueError("対象の実験が台帳にありません")
        recent[focus] = entries[focus]
    return recent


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

    @classmethod
    def parse(cls, text: str, entries: dict[str, str], focus: str | None) -> "Review | None":
        if match := re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", text, re.DOTALL):
            text = match[1]
        data = json.loads(text)
        if isinstance(data, dict) and set(data) == {"unchanged"} and data["unchanged"] is True:
            return None
        if not isinstance(data, dict):
            raise TypeError("振り返りの形式が不正です")

        def field(name: str) -> str:
            value = data.get(name)
            if not isinstance(value, str) or not value.replace("　", " ").isprintable() or any(c in value for c in "<>"):
                return ""
            return value.strip()

        def proposal(name: str) -> str:
            # Slack の確認画面で本人が全文を読める候補だけを出す。
            text = field(name)
            return text if len(text) <= 300 else ""

        finding = field("finding")
        if not finding:
            raise ValueError("finding")
        sources = data.get("sources")
        if not isinstance(sources, list) or not 1 <= len(sources) <= len(entries) or not all(isinstance(k, str) and k in entries for k in sources):
            raise ValueError("台帳にない実験です")
        if focus and focus not in sources:
            raise ValueError("対象の実験が抜けています")
        rule = proposal("rule")
        lesson = proposal("lesson")
        if len(set(sources)) < 2 or re.search(r"[/@#0-9０-９]|https?:|www\.", lesson, re.IGNORECASE):
            lesson = ""
        return cls(finding, field("caveat"), field("next"), tuple(dict.fromkeys(sources)), rule, lesson)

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
        points = (("注意点", self.caveat), ("次の問い", self.next_step), ("比較するときの参考", self.advice))
        details = "".join(f"\n\n**{label}**　{text}" for label, text in points if text)
        sources = "\n".join(f"- `{key}`" for key in self.sources)
        body = (f"{start}\n## {title}（{date}）\n\n{self.finding}{details}\n\n"
                f"<details>\n<summary>根拠となる実験（EXPERIMENTS.md）</summary>\n\n{sources}\n\n</details>\n{end}")
        if start not in research and end not in research:
            return (research or "# 研究の現在地\n").rstrip() + "\n\n" + body + "\n"
        return research.partition(start)[0] + body + research.partition(end)[2]
