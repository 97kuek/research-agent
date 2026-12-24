"""同じ研究記録を Slack の最新表示と CLI の HTML 出力に使う。"""

import re
from datetime import datetime
from html import escape

from ...application.trace import fingerprint
from ...domain.verification import ENTRY_ID
from . import dashboard, report_fonts
from .messages import unwrap_local_links

RECORDS = (("研究メモ", "note_time"), ("実験記録", "ledger_time"))
LATEST = "research_latest"
DETAILS = "research_details"
EVIDENCE = "research_evidence"
FILENAME = "research-overview.html"

STYLE = """
:root{--ink:#252236;--accent:#513ca3;--muted:#625e73;--line:#e2dfed;--wash:#f6f5fb;color-scheme:light}
*{box-sizing:border-box;min-width:0}
body{max-width:1080px;margin:auto;padding:32px 40px 64px;color:var(--ink);background:white;
font:15px/1.65 "Noto Sans JP","Hiragino Sans","Yu Gothic",system-ui,sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
h1,h2,h3,p,dl,dd{margin:0}
header>div,h3{display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 16px}
header>div{justify-content:space-between;color:var(--muted);font-size:12px}
header time{display:inline-block}
header b,h2 span,h3 span,dt,a,summary{color:var(--accent)}
h1{font-size:28px;line-height:1.45;margin:8px 0}
header p{color:var(--muted);font-size:14px}
section,dl,.info{border-top:1px solid var(--line);margin-top:24px;padding-top:18px}
h2{font-size:21px}
h2 span{font-size:18px;margin-right:16px}
h3{font-size:16px;margin:18px 0 9px;gap:5px 12px}
h3 span,small{font-size:13px}
h3 small{padding:1px 8px;background:var(--wash);font-weight:400}
dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:18px 28px}
dt{font-weight:700;margin-bottom:4px}
p,dd{white-space:pre-line}
a{text-decoration-thickness:1px;text-underline-offset:4px}
a:hover{text-decoration-thickness:2px}
table{width:100%;border-collapse:collapse;text-align:left;table-layout:fixed;font-size:14px}
th,td{padding:8px 12px;vertical-align:top}
th{font-size:12px;background:var(--wash);color:var(--muted);padding-block:5px}
th:first-child{width:29%}th:last-child{width:34%}
td{border-bottom:1px solid var(--line)}
tr:last-child td{border-bottom:none}
td small,article small{display:block;color:var(--muted)}
.metric{display:inline-block;margin-right:14px;font-weight:700}
summary{cursor:pointer;font-weight:700}
.info{font-size:14px}
.info+.info{margin-top:12px;padding-top:12px}
.info p{margin-top:6px}
article{scroll-margin-block:16px;border-bottom:1px solid var(--line);padding:14px 12px}
article:target{background:var(--wash);outline:1px solid var(--accent)}
article h3{margin:0}
@media(max-width:700px){
 body{padding:16px 16px 40px}
 h1{font-size:22px}h2,h2 span{font-size:18px}
 h3{gap:6px;font-size:15px}h3 b{flex:1 1 60%}
 h3 span,h3 small{font-size:12px}
 thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
 table,tbody,tr{display:block}
 tr{padding:6px 0;border-top:1px solid var(--line)}
 td{display:grid;grid-template-columns:5em 1fr;gap:6px;padding:3px 0;border:0}
 td::before{content:attr(data-label);color:var(--muted);font-size:13px}
}
@media print{body{padding:0;print-color-adjust:exact}tr,article,dl{break-inside:avoid}h2,h3{break-after:avoid}}
"""


def _table(rows):
    head = ("実験名", "比較条件", "主な数値")
    headers = "".join(f'<th scope="col">{label}</th>' for label in head)
    body = []
    for row in rows:
        cells = "".join(f'<td data-label="{label}"><div>{value}</div></td>' for label, value in zip(head, row, strict=True))
        body.append(f"<tr>{cells}</tr>")
    return f"<table><thead><tr>{headers}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def _metrics(run, names, *, html=True):
    values = []
    for name in names:
        unit = "%" if name.endswith("%") else ""
        number = run["metrics"][name]
        value = f"{number}{unit}" if number is not None else "要確認"
        label = f'{name.removesuffix("%")}={value}'
        values.append(f'<span class="metric">{escape(label)}</span>' if html else label)
    return ("" if html else "　").join(values)


def _conditions(run):
    labels = {"dataset_version": "データ", "model_version": "モデル", "seed": "seed", "batch_size": "バッチサイズ",
              "epochs": "エポック数", "learning_rate": "学習率"}
    fields = run.get("declared", {})
    return "、".join(f"{label} {fields[key]}" for key, label in labels.items() if key in fields)


def _references(value, link):
    pattern = rf"\[([^\]\n]+)\]\(EXPERIMENTS\.md#({ENTRY_ID})\)|({ENTRY_ID})"
    return re.sub(pattern, lambda m: link(m[2] or m[3], m[1]), value)


def _stamps(data):
    for name, key in RECORDS:
        if (t := data[key]) is not None:
            yield f"{name} {datetime.fromtimestamp(t).astimezone():%Y/%m/%d %H:%M %Z}"


def _newer(data):
    return data["count"] and data["note_time"] is not None and int(data["ledger_time"] or 0) > int(data["note_time"])


def _groups(data):
    for i, (title, items) in enumerate(data["questions"].items(), 1):
        yield f"RQ{i}", title, items
    question = data["sections"].get("今の問い")
    if data["hypotheses"] or (question and not data["questions"]):
        yield "", "問いが未設定の仮説" if data["questions"] else (question or "仮説"), data["hypotheses"]


def summary(data, changed=None):
    # 通知には研究内容や実験名を載せない。
    status = "、".join(f"{n}件が{label}" for label, n in data["active"].items() if n)
    lines = ["**研究の現在地**"]
    if changed:
        lines.append("、".join(changed) + "が更新されました。")
    if status:
        lines.append(f"実験は{status}です。")
    if data["checks"] or any(state == "根拠を要確認" for _, _, items in _groups(data) for _, state, _ in items):
        lines.append("根拠を確認できない箇所に「要確認」と付けました。")
    elif not (status or data["sections"] or data["questions"] or data["hypotheses"] or data["reviews"] or data["rows"]):
        lines.append("研究メモも実験記録もまだありません。")
    return "\n".join(lines)


def scope(channel, work):
    return fingerprint(f"{channel}:{work.resolve()}")


def evidence_button(channel, work, sources):
    # ボタンにはパスや記録の内容を含めない。参照先は開くときに同じ作業場で引き直す。
    refs = dict.fromkeys(fingerprint(k) for k in sources if k.startswith(channel + ":"))
    if not refs:
        return ()
    value = "|".join([scope(channel, work), *list(refs)[:40]])
    return ({"type": "actions", "elements": [{"type": "button", "action_id": EVIDENCE,
             "text": dashboard.plain("根拠を見る"), "value": value}]},)


def buttons(key: str) -> list[dict]:
    return [{"type": "actions", "elements": [
        {"type": "button", "action_id": action, "value": key, "text": dashboard.plain(label)}
        for action, label in ((LATEST, "最新の研究状況を開く"), (DETAILS, "実験の詳細"))]}]


def view(data: dict, *, details=False, cited=0, changed=None, waiting=()) -> dict:
    runs = {row["id"]: row for row in data["rows"] + data.get("older", [])}
    title = "根拠となる実験" if cited else "実験の詳細" if details else "研究の現在地"
    page = dashboard.modal("　".join(_stamps(data)) or "まだ記録がありません。", title)
    blocks = page["blocks"]

    def add(text, *, heading=False):
        if not text or len(blocks) >= 100:
            return
        if len(blocks) == 99:
            text, heading = "続きは研究メモと実験記録で確認できます。", False
        value = _references(text, lambda key, label: label or runs.get(key, {}).get("title") or "参照先を確認できません")
        value = unwrap_local_links(value)
        if len(value) > 3000:
            value = value[:2980] + "…（以下省略）"
        kind = "header" if heading and len(value) <= 150 else "section"
        blocks.append({"type": kind, "text": dashboard.plain(value)})

    def experiment(run, full):
        status = run["status"] + ("・訂正あり" if run["corrected"] else "")
        names = run["metrics"] if full else run.get("primary", ())
        title = run["title"] or "実験名なし"
        condition = run["condition"] or _conditions(run)
        values = _metrics(run, names, html=False)
        extra = (run["period"], _conditions(run) if run["condition"] else "") if full else ()
        return "\n".join(filter(None, (f"• {title}（{status}）", condition, values, *extra)))

    shown = set()

    def comparison(run):
        add(experiment(run, details))
        if details and (url := run.get("thread_url")) and len(blocks) < 99:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"<{url}|元のスレッドで再開方法を相談する>"}})
        image = run.get("figure")
        if image and image not in shown and len(blocks) < 99:
            shown.add(image)
            blocks.append({"type": "image", "slack_file": {"id": image}, "alt_text": f"{run['title']}の実測図"})

    if cited:
        if len(runs) != cited:
            add("元の実験記録を確認できない箇所があります。")
        for run in runs.values():
            add(experiment(run, True))
            add(run["finding"])
        return page

    notes = data["sections"]
    add(notes.get("研究テーマ"), heading=True)
    if details:
        if not runs:
            add("実験記録はまだありません。")
        for run in runs.values():
            comparison(run)
        if conditions := notes.get("仮説・制約・評価条件"):
            add("評価条件と制約", heading=True)
            add(conditions)
        for text, keys in data["reviews"]:
            add("振り返り", heading=True)
            add(text + "\n根拠　" + "、".join(runs[k]["title"] for k in keys if k in runs))
        return page

    def note(title):
        if title in notes:
            reason = data["checks"].get(title)
            add(title + ("（要確認）" if reason else ""), heading=True)
            add(reason or notes[title])

    if changed:
        add("前回開いてからの変更　" + "、".join(changed))
        if changed.get("実験記録"):
            add("更新した実験　" + "、".join(changed["実験記録"]))
    if waiting:
        add(f"あなたの承認待ち（{len(waiting)}件）", heading=True)
        for label, url in waiting[:5]:
            add(label)
            if url:
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"<{url}|承認依頼を開く>"}})
        if len(waiting) > 5:
            add("最初の5件を表示しています。")
    add(summary(data).partition("\n")[2])
    if _newer(data):
        add("研究メモより新しい実験記録があります。")
    if data["questions"] and notes.get("今の問い") not in data["questions"]:
        add(notes.get("今の問い"))
    # 図や仮説で表示上限に達しても、次の判断と訂正の警告は残す。
    note("次の判断" if "次の判断" in notes else "未解決の課題")
    for label, title, items in _groups(data):
        add(f"{label}　{title}" if label else title, heading=True)
        for n, (hypothesis, state, keys) in enumerate(items, 1):
            add(f"仮説{n}　{hypothesis}（{state}）")
            for key in keys:
                if key in runs:
                    comparison(runs[key])
    if not data["questions"] and not data["hypotheses"] and runs:
        add("最近の実験", heading=True)
        for run in data["rows"][:3]:
            comparison(run)
    note("分かったこと")
    note("決めた方針と理由")
    return page


def render(data: dict) -> tuple[str, tuple[str, str]]:
    notes, active = data["sections"], data["active"]
    question = notes.get("今の問い", "")
    counts = {state: active[state] for state in ("実行中", "承認待ち", "起動未確認") if active.get(state)}
    stats = "　".join(f"{label} {number} 件" for label, number in counts.items())
    runs = data["rows"] + data["older"]
    index = {run["id"]: i for i, run in enumerate(runs)}

    def link(key, label=None):
        if label and re.fullmatch(r"実験\s*\d+|" + ENTRY_ID, label):
            label = None
        if key not in index:
            return label or "参照先未確認"
        i = index[key]
        title = label or escape(runs[i]["title"] or "名称未記入")
        return f'<a href="#run-{i}">{title}</a>'

    def prose(value):
        # 実験記録のリンクだけを添付内の実験行に変換する。任意の URL は開かない。
        return _references(escape(value), link)

    def sources(keys):
        return "、".join(map(link, keys)) or "—"

    decision = "未解決の課題" if "次の判断" not in notes and "未解決の課題" in notes else "次の判断"
    context = ""
    for title in ("分かったこと", decision, "決めた方針と理由"):
        if title not in notes:
            continue
        value = prose(notes[title])
        if reason := data["checks"].get(title):
            refs = sources(data["sources"][title])
            value = f'{escape(reason)}<details><summary>記録時の内容</summary>{value}</details>'
            if refs != "—":
                value += f"根拠　{refs}"
            label = title + "（要確認）"
        else:
            label = title
        context += f"<div><dt>{label}</dt><dd>{value}</dd></div>"

    freshness = "　".join(f"<time>{stamp}</time>" for stamp in _stamps(data))
    if _newer(data):
        stats += "　研究メモより新しい実験記録があります。"
    if stats:
        stats = f"<p>{stats.strip()}</p>"

    def hypotheses(items):
        content = ""
        for n, (title, state, keys) in enumerate(items, 1):
            content += f"<h3><span>仮説{n}</span><b>{prose(title)}</b><small>{escape(state)}</small></h3>"
            rows = []
            for key in keys:
                if key not in index:
                    continue
                run = runs[index[key]]
                name = link(key)
                if run["status"] != "完了" or run["corrected"]:
                    name += f'<small>{escape(run["status"])}{"・訂正あり" if run["corrected"] else ""}</small>'
                condition = prose(run["condition"]) or escape(_conditions(run)) or "記載なし"
                rows.append((name, condition, _metrics(run, run.get("primary", ())) or "未確認"))
            if rows:
                content += _table(rows)
        return content

    evidence = ""
    for label, title, items in _groups(data):
        prefix = f"<span>{label}</span>" if label else ""
        evidence += f"<section><h2>{prefix}{prose(title)}</h2>{hypotheses(items)}</section>"
    if question and data["questions"] and question not in data["questions"]:
        context = f"<div><dt>今の問い</dt><dd>{prose(question)}</dd></div>" + context
    if context:
        context = f"<dl>{context}</dl>"
    if conditions := notes.get("仮説・制約・評価条件"):
        context += f'<details class="info"><summary>評価条件と制約</summary><p>{prose(conditions)}</p></details>'

    history = ""
    for i, run in enumerate(runs):
        values = _metrics(run, run["metrics"])
        if run.get("omitted"):
            values += f"　ほか{run['omitted']}項目"
        status = escape(run["status"]) + ("・訂正・撤回あり" if run["corrected"] else "")
        if run.get("source") == "markers":
            status += "・監視記録から確認"
        detail = "<br>".join(filter(None, (prose(run["condition"]), escape(_conditions(run)), values, escape(run["period"]))))
        history += (f'<article id="run-{i}"><h3>{escape(run["title"] or "名称未記入")}<small>{status}</small></h3>'
                    f'<p>{detail}</p></article>')
    if history:
        total = data["count"]
        count = f"全{total}件中{len(runs)}件" if len(runs) < total else f"{total}件"
        history = f'<details class="info" id="runs"><summary>実験の詳細（{count}）</summary>{history}</details>'
    reviews = "".join(f'<article><p>{prose(text)}</p><p>根拠　{sources(keys)}</p></article>' for text, keys in data["reviews"])
    if reviews:
        reviews = f'<details class="info"><summary>振り返り</summary>{reviews}</details>'
    empty = not (notes or evidence or reviews or runs or stats)
    if empty:
        evidence = "<section>研究メモも実験記録もまだありません。</section>"
    theme = notes.get("研究テーマ")
    html = f"""<!doctype html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>研究の現在地</title>
<style>{report_fonts.faces(400, 700)}{STYLE}</style>
<header><div><b>{"研究の現在地" if theme else ""}</b><span>{freshness}</span></div>
<h1>{prose(theme) if theme else "研究の現在地"}</h1>{stats}</header>
<main>{evidence}{context}{reviews}{history}</main>
{report_fonts.license_html()}</html>"""
    return summary(data), (FILENAME, html)
