"""会話・予約・手元のプレビューで共通の研究レポート。"""

import re
from base64 import b64encode
from datetime import datetime
from html import escape
from pathlib import Path

from ...domain.verification import ENTRY_ID

FILENAME = "research-overview.html"

FONTS = Path(__file__).with_name("fonts")


def _fonts():
    # 研究資料を開いたときに外部への通信が発生しないようにする。
    faces = []
    for weight in (400, 700):
        data = b64encode((FONTS / f"noto-sans-jp-{weight}.woff2").read_bytes()).decode("ascii")
        faces.append(f'@font-face{{font-family:"Noto Sans JP";font-weight:{weight};src:url(data:font/woff2;base64,{data}) format("woff2")}}')
    return "".join(faces)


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


def _metrics(run, names):
    values = []
    for name in names:
        unit = "%" if name.endswith("%") else ""
        number = run["metrics"][name]
        value = f"{number}{unit}" if number is not None else "要確認"
        values.append(f'<span class="metric">{escape(name.removesuffix("%"))}={escape(value)}</span>')
    return "".join(values)


def _conditions(run):
    labels = {"dataset_version": "データ", "model_version": "モデル", "seed": "seed", "batch_size": "バッチサイズ",
              "epochs": "エポック数", "learning_rate": "学習率"}
    fields = run.get("declared", {})
    return "、".join(f"{label} {escape(str(fields[key]))}" for key, label in labels.items() if key in fields)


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
        # 台帳のリンクだけを添付内の実験行に変換する。任意の URL は開かない。
        pattern = rf"\[([^\]\n]+)\]\(EXPERIMENTS\.md#({ENTRY_ID})\)|({ENTRY_ID})"
        return re.sub(pattern, lambda m: link(m[2] or m[3], m[1]), escape(value))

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

    note_time, ledger_time = data["note_time"], data["ledger_time"]
    stamps = (("研究メモ", note_time), ("実験台帳", ledger_time))
    freshness = "　".join(f"<time>{name} {datetime.fromtimestamp(t).astimezone():%Y/%m/%d %H:%M %Z}</time>" for name, t in stamps if t is not None)
    if data["count"] and note_time is not None and ledger_time is not None and int(ledger_time) > int(note_time):
        stats += "　研究メモの更新後に台帳が変わりました。"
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
                condition = prose(run["condition"]) or _conditions(run) or "記載なし"
                rows.append((name, condition, _metrics(run, run.get("primary", ())) or "未確認"))
            if rows:
                content += _table(rows)
        return content

    evidence = ""
    for i, (title, items) in enumerate(data["questions"].items(), 1):
        evidence += f"<section><h2><span>RQ{i}</span>{prose(title)}</h2>{hypotheses(items)}</section>"
    if data["hypotheses"] or (question and not evidence):
        heading = "問いが未設定の仮説" if evidence else (prose(question) or "仮説")
        evidence += f'<section><h2>{heading}</h2>{hypotheses(data["hypotheses"])}</section>'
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
        detail = "<br>".join(filter(None, (prose(run["condition"]), _conditions(run), values, escape(run["period"]))))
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
        evidence = "<section>研究メモと実験台帳には、まだ記録がありません。</section>"
    theme = notes.get("研究テーマ")
    html = f"""<!doctype html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>研究の現在地</title>
<style>{_fonts()}{STYLE}</style>
<header><div><b>{"研究の現在地" if theme else ""}</b><span>{freshness}</span></div>
<h1>{prose(theme) if theme else "研究の現在地"}</h1>{stats}</header>
<main>{evidence}{context}{reviews}{history}</main>
<template id="font-license"><pre lang="en">{escape((FONTS / "OFL.txt").read_text(encoding="utf-8"))}</pre></template></html>"""
    # 通知欄には研究メモや実験名を出さない。
    status = "、".join(f"{n}件が{label}" for label, n in counts.items())
    summary = f"実験は{status}です。" if status else ""
    if data["checks"]:
        summary += "研究方針の根拠に確認が必要な箇所があります。添付の「要確認」をご覧ください。"
    elif empty:
        summary += "研究メモと実験台帳には、まだ記録がありません。"
    else:
        summary += "研究の進み具合を添付にまとめました。"
    return f"*研究の現在地*\n{summary}", (FILENAME, html)
