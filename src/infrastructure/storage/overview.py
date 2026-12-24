"""作業場の現行メモと、訂正を反映した実験記録だけを集計する。"""

import hashlib
import json
import logging
import re
from collections import Counter
from pathlib import Path

from ...domain.experiments import activity
from ...domain.review import END, PROGRESS_END, PROGRESS_START, START, source_version
from ...domain.sessions import excerpt, research_sections
from ...domain.verification import ENTRY_ID, measurement_items
from . import ledger, manifests
from .experiment_state import inspect_experiment
from .files import read_note_with_time, write_atomic

log = logging.getLogger(__name__)

SECTIONS = ("研究テーマ", "今の問い", "分かったこと", "仮説・制約・評価条件", "仮説の検証状況", "次の判断", "未解決の課題", "決めた方針と理由")
LABELS = {"running": "実行中", "pending": "承認待ち", "unconfirmed": "起動未確認", "completed": "完了", "failed": "失敗", "stopped": "停止"}


def _row(work: Path, channel: str, key: str, body: str, *, for_display=False) -> dict:
    if not body.strip():
        return {"id": key, "status": "有効な記録なし", "metrics": {}}
    local = ":local:" in key
    try:
        run = manifests.lookup(work, channel, key, claims=body)
    except (ValueError, ArithmeticError):
        return {"id": key, "status": "測定値を要確認", "metrics": {}}
    result = run["result"] if run else {}
    status = LABELS.get(result.get("status"), "手動で追加" if local else "未確認")
    row = {"id": key, "status": status, "metrics": {}}
    if result.get("source") == "markers":
        row["source"] = "markers"
    if result.get("status") == "failed" and "exit_code" not in result:
        row["status"] = "中断"
    if run:
        row.update(observed=run["observed"], declared=run["declared"], missing=run["missing"], conflicts=run["conflicts"])
        if result.get("metrics_match") is False:
            row["status"] = "測定ファイル変更"
            return row
        if run["conflicts"]:
            row["status"] = "条件に矛盾"
            return row
    # 記録に数値がある場合に限る。同じ名前に複数の値がある場合は採用しない。
    if local or result.get("status") == "completed":
        values = {}
        for name, number, percent in measurement_items(body):
            values.setdefault(name + ("%" if percent else ""), set()).add(number)
        row["omitted"] = max(0, len(values) - 20)
        if for_display:
            # まず主要な数値を実験記録の順で載せ、同名指標の矛盾は本文全体で判定する。
            main = re.search(r"^(?:- )?主な数値[：:](.+)$", body, re.MULTILINE)
            names = dict.fromkeys(k + ("%" if pct else "") for k, _, pct in measurement_items(main[1])) if main else values
            row["primary"] = [k for k in names if k in values][:3]
            order = row["primary"] + [k for k in values if k not in row["primary"]]
        else:
            order = sorted(values)
        row["metrics"] = {k: str(next(iter(values[k]))) if len(values[k]) == 1 else None for k in order[:20]}
    return row


def compare(work: Path, channel: str, keys: list[str]) -> dict:
    if not 2 <= len(keys) <= 12 or len(keys) != len(set(keys)):
        raise ValueError("異なる実験 ID を2〜12件指定してください")
    entries = ledger.entries(work, channel)
    if not all(key in entries for key in keys):
        raise ValueError("このチャンネルの実験記録にない実験 ID です")
    rows = [_row(work, channel, key, entries[key]) for key in keys]
    for row in rows[1:]:
        if "observed" in rows[0] and "observed" in row:
            row["changes"] = manifests.difference(rows[0], row)
    return {"baseline": keys[0], "runs": rows, "note": "実験記録にある数値だけを表示します。値がない場合や複数ある場合は未確認です。条件の違いや不足、手動で追加した結果は元の記録を確認してください。"}


def differences(state: Path, scope: str, data: dict):
    """表示・配信に成功した時だけ比較元を進める。本文やファイル ID は保存しない。"""
    path = state / "overviews" / hashlib.sha256(scope.encode()).hexdigest()

    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, default=str).encode()).hexdigest()

    sections = data["sections"]
    runs = data["rows"] + data["older"]
    current = {
        "研究メモ": digest(({k: v for k, v in sections.items() if k not in ("次の判断", "未解決の課題")}, data["reviews"])),
        "仮説": digest((data["questions"], data["hypotheses"])),
        "次の判断": digest((sections.get("次の判断") or sections.get("未解決の課題"), data["checks"])),
        "実験記録": [digest(row) for row in runs],
        "稼働状況": digest(data["active"]),
    }
    try:
        previous = json.loads(path.read_text())
    except (OSError, ValueError):
        previous = None

    def save():
        try:
            write_atomic(path, json.dumps(current, ensure_ascii=False))
        except OSError:
            log.warning("could not save overview comparison")

    if not isinstance(previous, dict):
        return None, save
    changed = {key: [] for key, value in current.items() if value != previous.get(key)}
    if "実験記録" in changed and isinstance(previous.get("実験記録"), list):
        before = {v for v in previous["実験記録"] if isinstance(v, str)}
        changed["実験記録"] = [run["title"] for run, version in zip(runs, current["実験記録"]) if version not in before][:3]
    return changed, save if changed else None


def snapshot(work: Path, channel: str, records: dict, *, include=None) -> dict:
    corrected: set[str] = set()
    if not re.fullmatch(r"[CG][A-Z0-9]{1,30}", channel):
        raise ValueError("チャンネル ID が不正です")
    entries, ledger_time = ledger.read_entries(work, channel, corrected=corrected)
    indexed = {}

    def row(key):
        if key not in indexed:
            indexed[key] = _row(work, channel, key, entries[key], for_display=True)
        return indexed[key]

    def display(key):
        body = entries[key]
        title = body.partition("\n")[0].removeprefix("## ")[:100]
        title = re.sub(r"^(?:\d\d/\d\d \d\d:\d\d |不明 |CLI 記録　)", "", title)
        if key in corrected and not body.startswith("## "):
            title = "訂正・撤回の記録"
        condition = re.search(r"^(?:- )?(?:比較条件|条件)[：:][ \t]*(.+)$", body, re.MULTILINE)
        period = re.search(r"^- 期間：[ \t]*(.+)$", body, re.MULTILINE)
        item = row(key)
        figure = records.get(key, {}).get("figure")
        if (isinstance(figure, dict) and records[key].get("notified") and item["status"] == "完了" and key not in corrected
                and figure.get("basis") == ledger.figure_basis(work, key, body)
                and isinstance(figure.get("id"), str) and re.fullmatch(r"F[A-Z0-9]+", figure["id"])):
            item["figure"] = figure["id"]
        if item["status"] in ("中断", "失敗") and key not in corrected and manifests.ID.fullmatch(key):
            # 実験メモに貼られた任意の URL をリンクとして使わない。
            stamp = key.split(":")[1].replace(".", "")
            link = re.search(rf"^- スレッド：https://[\w-]+\.slack\.com/archives/{channel}/p{stamp}$", body, re.MULTILINE)
            if link:
                item["thread_url"] = link[0].split("：", 1)[1]
        finding = ""
        if include is not None and item["status"] in ("完了", "手動で追加"):
            if result := re.search(r"^(?:- )?結果[：:][ \t]*(.+)$", body, re.MULTILINE):
                finding = result[1][:500] + ("…" if len(result[1]) > 500 else "")
        return {**item, "finding": finding, "title": title, "corrected": key in corrected, "condition": condition[1].strip() if condition else "",
                "period": period[1] if period else ""}

    if include is not None:
        return {"ledger_time": ledger_time, "note_time": None,
                "rows": [display(k) for k in reversed(entries) if include(k)]}

    sections = {}
    decisions = {}
    note, note_time = read_note_with_time(work / "RESEARCH.md")
    for title, section in research_sections(note):
        if title in SECTIONS:
            body = section.partition("\n")[2]
            body = body.split("<!--", 1)[0].strip()
            if body:
                # 仮説は本文全体の読み込み上限内で、問いごとに全行を扱う。
                sections[title] = body if title == "仮説の検証状況" else excerpt(body, 1000)
                if title in ("分かったこと", "次の判断", "未解決の課題", "決めた方針と理由"):
                    decisions[title] = re.findall(ENTRY_ID, body)
    if "次の判断" in decisions:
        decisions.pop("未解決の課題", None)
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
    def reliable(key):
        return key in entries and not entries[key].endswith("- 結果：") and row(key)["status"] in ("完了", "手動で追加")

    def needs_check(keys):
        return any(key in corrected or not reliable(key) for key in keys)

    recent = list(entries)[-12:][::-1]
    cited = set()
    stale = False
    # 以前の振り返りを新しい結論として流用しない。参照した版を確認できるものだけ表示。
    reviews = []
    for start, end in ((PROGRESS_START, PROGRESS_END), (START, END)):
        block, closing, _ = note.partition(start)[2].partition(end)
        basis = re.search(r"<!-- basis:([0-9a-f]{64}) -->", block)
        text, _, refs = block.partition("<details>")
        keys = re.findall(r"^- `(" + ENTRY_ID + r")`$", refs, re.MULTILINE)
        if closing and basis and 0 < len(keys) <= 40 and all(map(reliable, keys)) and source_version(entries, keys) == basis[1]:
            reviews.append((excerpt(text.partition("## ")[2].strip(), 800), keys))
            cited.update(keys)
        elif closing and basis:
            stale = True
    hypotheses = []
    questions = {}
    group = hypotheses
    lines = sections.pop("仮説の検証状況", "")
    for line in lines.splitlines():
        if line.startswith("### ") and line[4:].strip():
            group = questions.setdefault(line[4:].strip(), [])
            continue
        fields = [x.strip() for x in line.removeprefix("- ").split("｜")]
        if len(fields) != 3 or not fields[0]:
            continue
        question, state, source = fields
        ids = re.findall(ENTRY_ID, source)
        status = re.split(r"[（(]", state, maxsplit=1)[0].strip()
        if status not in ("支持", "支持されず", "検証中", "未検証", "保留"):
            state = "未確認"
        cited.update(ids)
        if status in ("支持", "支持されず") and (not ids or needs_check(ids)):
            stale = True
            state = "根拠を要確認"
        group.append((question, state, list(dict.fromkeys(k for k in ids if k in entries))))

    # 明示された根拠を優先。出典のない旧メモは、影響範囲を断定せず確認を促す。
    checks = {}
    for title, ids in decisions.items():
        cited.update(ids)
        if ids and needs_check(ids):
            checks[title] = "引用した実験に訂正があるか、結果を確認できません。"
        elif not ids and (stale or corrected):
            checks[title] = "実験 ID の記載がなく、根拠を照合できません。"

    # 直近の実験と仮説から外れても、送信済みの図を実験詳細から開けるようにする。
    older = []
    extra = 0
    for key in reversed(entries):
        if key in recent:
            continue
        if key in cited:
            older.append(display(key))
        elif extra < 12 and key not in corrected and records.get(key, {}).get("figure"):
            run = display(key)
            if run.get("figure"):
                older.append(run)
                extra += 1
    return {"sections": sections, "reviews": reviews, "hypotheses": hypotheses, "questions": questions,
            "active": dict(active), "count": len(entries),
            "rows": [display(key) for key in recent], "older": older, "checks": checks,
            "sources": {title: list(dict.fromkeys(k for k in ids if k in entries)) for title, ids in decisions.items()},
            "note_time": note_time, "ledger_time": ledger_time}
