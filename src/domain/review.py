"""実験の根拠と振り返り。元の記録・研究者の判断・見直せる仮説を区別する。"""

import json
import re
from dataclasses import dataclass

REVIEW_DIRECTIVE = "[[review]]"
MARKER = re.compile(r"^<!-- research-agent:([A-Z0-9]+:[0-9.]+:[0-9.]+) -->$", re.MULTILINE)
START = "<!-- review:start -->"
END = "<!-- review:end -->"


def evidence(ledger: str, channel: str, focus: str | None) -> dict[str, str]:
    """同じチャンネルで記録した直近の実験と、今回の対象を渡す。"""
    parts = MARKER.split(ledger)
    entries = {key: body.strip()[:1200] for key, body in zip(parts[1::2], parts[2::2], strict=True) if key.startswith(channel + ":")}
    recent = dict(list(entries.items())[-20:])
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

    @classmethod
    def parse(cls, text: str, entries: dict[str, str], focus: str | None) -> "Review | None":
        if match := re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", text, re.DOTALL):
            text = match[1]
        data = json.loads(text)
        if isinstance(data, dict) and set(data) == {"unchanged"} and data["unchanged"] is True:
            return None
        if not isinstance(data, dict):
            raise TypeError("振り返りの形式が不正です")

        def field(name: str, limit: int, *, optional: bool = False) -> str:
            value = data.get(name)
            if not isinstance(value, str) or not value.replace("　", " ").isprintable() or len(value) > limit or any(c in value for c in "<>"):
                raise ValueError(name)
            if not optional and not value.strip():
                raise ValueError(name)
            return value.strip()

        sources = data.get("sources")
        if not isinstance(sources, list) or not 1 <= len(sources) <= len(entries) or not all(isinstance(k, str) and k in entries for k in sources):
            raise ValueError("台帳にない実験です")
        if focus and focus not in sources:
            raise ValueError("対象の実験が抜けています")
        rule = field("rule", 160, optional=True)
        lesson = field("lesson", 160, optional=True)
        if len(set(sources)) < 2 or re.search(r"[/@#0-9０-９]|https?:|www\.", lesson, re.IGNORECASE):
            lesson = ""
        return cls(field("finding", 400), field("caveat", 300), field("next", 300), tuple(dict.fromkeys(sources)), rule, lesson)

    def update(self, research: str, date: str) -> str:
        """管理する部分だけを交換する。境界が壊れているときは原文を残す。"""
        body = (f"{START}\n## 実験からの見立て（{date}）\n\n"
                f"- 観測　{self.finding}\n- 反例・限界　{self.caveat}\n- 次の検討案　{self.next_step}\n"
                f"- 根拠（EXPERIMENTS.md）　{', '.join(self.sources)}\n{END}")
        if START not in research and END not in research:
            return (research or "# 研究の現在地\n").rstrip() + "\n\n" + body + "\n"
        if research.count(START) != 1 or research.count(END) != 1 or research.index(START) > research.index(END):
            raise ValueError("RESEARCH.md の振り返り欄が不正です")
        return research.partition(START)[0] + body + research.partition(END)[2]
