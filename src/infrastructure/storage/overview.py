"""作業場の現行メモと、訂正を反映した台帳だけを集計する。"""

import re
from collections import Counter
from pathlib import Path

from ...domain.experiments import activity
from ...domain.review import END, PROGRESS_END, PROGRESS_START, START, source_version
from ...domain.sessions import excerpt
from ...domain.verification import ENTRY_ID, measurements
from . import ledger, manifests
from .experiment_state import inspect_experiment
from .files import read_note

SECTIONS = ("今の問い", "仮説・制約・評価条件", "仮説の検証状況", "次の判断", "未解決の課題", "決めた方針と理由")
LABELS = {"running": "実行中", "pending": "承認待ち", "unconfirmed": "起動未確認", "completed": "完了", "failed": "失敗", "stopped": "停止"}


def _row(work: Path, channel: str, key: str, body: str) -> dict:
    local = ":local:" in key
    try:
        run = manifests.lookup(work, channel, key, claims=body)
    except (ValueError, ArithmeticError):
        return {"id": key, "status": "測定値を要確認", "metrics": {}}
    result = run["result"] if run else {}
    status = LABELS.get(result.get("status"), "CLI 申告" if local else "未確認")
    row = {"id": key, "status": status, "metrics": {}}
    if run:
        row.update(observed=run["observed"], declared=run["declared"], missing=run["missing"], conflicts=run["conflicts"])
        if result.get("metrics_match") is False:
            row["status"] = "測定ファイル変更"
            return row
        if run["conflicts"]:
            row["status"] = "条件に矛盾"
            return row
    # 台帳の明示値に限る。同じ名前に複数の値がある場合は採用しない。
    if local or result.get("status") == "completed":
        values = {}
        for percent in (False, True):
            for name, number in measurements(body, percent=percent):
                values.setdefault(name + ("%" if percent else ""), set()).add(number)
        row["omitted"] = max(0, len(values) - 20)
        row["metrics"] = {k: str(next(iter(v))) if len(v) == 1 else None for k, v in sorted(values.items())[:20]}
    return row


def compare(work: Path, channel: str, keys: list[str]) -> dict:
    if not 2 <= len(keys) <= 12 or len(keys) != len(set(keys)):
        raise ValueError("異なる実験 ID を2〜12件指定してください")
    entries = ledger.entries(work, channel)
    if not all(key in entries for key in keys):
        raise ValueError("このチャンネルの台帳にない実験 ID です")
    rows = [_row(work, channel, key, entries[key]) for key in keys]
    for row in rows[1:]:
        if "observed" in rows[0] and "observed" in row:
            row["changes"] = manifests.difference(rows[0], row)
    return {"baseline": keys[0], "runs": rows, "note": "台帳の明示値。欠測・複数値は未確認。条件差・不足・CLI 申告は原文を確認してから比較。"}


def snapshot(work: Path, channel: str, records: dict) -> dict:
    corrected: set[str] = set()
    if not re.fullmatch(r"[CG][A-Z0-9]{1,30}", channel):
        raise ValueError("チャンネル ID が不正です")
    entries = ledger.entries(work, channel, corrected=corrected)
    sections = {}
    note = read_note(work / "RESEARCH.md")
    for section in re.split(r"(?=^## )", note, flags=re.MULTILINE):
        heading, _, body = section.partition("\n")
        title = heading.removeprefix("## ").strip()
        if title in SECTIONS:
            body = body.split("<!--", 1)[0].strip()
            if body:
                sections[title] = excerpt(body, 1000)
    # 状態は監視の有無を区別し、同じチャンネルでも移転前の作業場を含めない。
    active = Counter()
    for key, record in records.items():
        if record.get("notified") or record.get("channel") != channel or not manifests.ID.fullmatch(key):
            continue
        owner, thread, ts = key.split(":")
        if owner == channel and record.get("folder") == str(work / "outbox" / thread / ".experiments" / channel / ts):
            state = activity(inspect_experiment(record))
            if state in ("running", "unconfirmed", "pending"):
                active[LABELS[state]] += 1
    recent = list(entries)[-12:][::-1]
    rows = [_row(work, channel, key, entries[key]) for key in recent]
    for row in rows:
        body = entries[row["id"]]
        row["title"] = body.partition("\n")[0].removeprefix("## ")[:100]
    indexed = {row["id"]: row for row in rows}

    def reliable(key):
        if key not in entries or not entries[key]:
            return False
        if key not in indexed:
            indexed[key] = _row(work, channel, key, entries[key])
        return indexed[key]["status"] in ("完了", "CLI 申告")

    # 以前の振り返りを新しい結論として流用しない。参照した版を確認できるものだけ表示。
    reviews = []
    for start, end in ((PROGRESS_START, PROGRESS_END), (START, END)):
        block, closing, _ = note.partition(start)[2].partition(end)
        basis = re.search(r"<!-- basis:([0-9a-f]{64}) -->", block)
        text, _, refs = block.partition("<details>")
        keys = re.findall(r"^- `(" + ENTRY_ID + r")`$", refs, re.MULTILINE)
        if closing and basis and 0 < len(keys) <= 40 and all(map(reliable, keys)) and source_version(entries, keys) == basis[1]:
            reviews.append((excerpt(text.partition("## ")[2].strip(), 800), keys))
    hypotheses = []
    for line in sections.pop("仮説の検証状況", "").splitlines():
        fields = [x.strip() for x in line.removeprefix("- ").split("｜")]
        if len(fields) != 3 or not fields[0]:
            continue
        question, state, source = fields
        ids = re.findall(ENTRY_ID, source)
        if state not in ("支持", "支持されず", "検証中", "未検証"):
            state = "未確認"
        if state in ("支持", "支持されず") and (not ids or any(k in corrected or not reliable(k) for k in ids)):
            state = "根拠を要確認"
        hypotheses.append((question, state, [k for k in ids if k in entries]))
    return {"sections": sections, "reviews": reviews, "hypotheses": hypotheses, "active": dict(active), "count": len(entries), "rows": rows}
