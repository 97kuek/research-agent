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
:root{--purple:#4930bc;--line:#d9d3f2;--paper:#f4f1fc;color-scheme:light}
*{box-sizing:border-box;min-width:0}
body{max-width:1200px;margin:auto;padding:28px 32px;background:white;color:#2f2c3b;
font:15px/1.7 "Noto Sans JP","Hiragino Sans","Yu Gothic",system-ui,sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
header,ul{display:flex;align-items:baseline;flex-wrap:wrap;gap:6px 22px}
header{justify-content:space-between}
h1,h2,dl,dd,p,ul{margin:0}
h1,h2,dt,a,strong,li::marker{color:var(--purple);font-weight:700}
h1{font-size:28px}h2{font-size:21px;margin-bottom:12px}dt{font-size:15px}
p,dd{white-space:pre-line}
footer{border-top:1px solid var(--line);margin-top:14px;padding-top:12px}
time,footer,li,table,.note{font-size:14px}
.topic{color:var(--purple);font-weight:bold;font-size:16px}
#hypotheses th:last-child{width:24%}
#hypotheses h3{color:inherit;font-size:17px}
#hypotheses h3 span{color:var(--purple);margin-right:12px}
details>summary{color:var(--purple);font-weight:600}
#runs>summary{font-size:17px}
#runs[open]>summary{margin-bottom:12px}
#summary .note{margin-top:10px}
.info{margin-top:18px}
.info summary{font-size:14px}
section,footer{margin-top:28px;scroll-margin-top:16px}
#summary{background:var(--paper);padding:20px 24px}
.topic+dl{margin-top:14px}
.question{color:#3724a3;font-size:21px;line-height:1.55;font-weight:700;margin:8px 0 16px}
dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));gap:14px 32px}
dd{margin-top:4px}
ul{list-style:square;padding:12px 0 0;margin-top:16px;border-top:1px solid var(--line);gap:6px 28px}
li{margin-left:17px}
a{color:var(--purple);text-underline-offset:3px}
table{width:100%;border-collapse:collapse;text-align:left;table-layout:fixed}
th,td{padding:9px 13px;vertical-align:top}
th{color:white;background:var(--purple);padding-block:6px}
td{border-bottom:1px solid var(--line)}
td:first-child{font-weight:600}
th:nth-child(2){width:16%}
#runs th:last-child{width:25%}
tr:last-child td{border-color:var(--purple)}
tr:target{background:var(--paper);outline:2px solid var(--purple)}
code{font:13px/1.6 "Noto Sans JP",sans-serif}
.note,article+article{margin-top:14px}summary{cursor:pointer}h3{font-size:16px;margin:24px 0 8px;color:var(--purple)}
@media(max-width:700px){
 body{padding:18px 16px}h1{font-size:clamp(17px,5.5vw,22px)}h2,.question{font-size:19px}
 section,footer{margin-top:26px}#summary{padding:16px}
 ul{column-gap:16px}
 thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
 table,tbody,tr{display:block}
 tr{border-bottom:1px solid var(--line);padding:10px 0}tr:first-child{border-top:2px solid var(--purple)}
 td{display:grid;grid-template-columns:7em 1fr;gap:8px;padding:3px 0;border:0}
 td::before{content:attr(data-label);color:var(--purple);font-weight:bold}
}
@media print{body{padding:0;print-color-adjust:exact}tr,article,dl{break-inside:avoid}h2{break-after:avoid}}
"""


def _table(head, rows, *, offset=None):
    headers = "".join(f'<th scope="col">{label}</th>' for label in head)
    body = []
    for index, row in enumerate(rows):
        anchor = f' id="run-{offset + index}"' if offset is not None else ""
        cells = "".join(f'<td data-label="{label}"><div>{value}</div></td>' for label, value in zip(head, row, strict=True))
        body.append(f"<tr{anchor}>{cells}</tr>")
    return f"<table><thead><tr>{headers}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def _updated(stamp):
    if stamp is None:
        return "ファイルなし"
    return datetime.fromtimestamp(stamp).astimezone().strftime("%Y/%m/%d %H:%M:%S %Z")


def render(data: dict) -> tuple[str, tuple[str, str]]:
    notes, active = data["sections"], data["active"]
    question = notes.get("今の問い", "")
    counts = {state: active[state] for state in ("実行中", "承認待ち", "起動未確認") if active.get(state)}
    stats = "".join(f"<li>{label} <strong>{number} 件</strong></li>" for label, number in counts.items())
    runs = data["rows"] + data["older"]
    index = {run["id"]: i for i, run in enumerate(runs)}

    def link(key, label=None):
        if key not in index:
            return label or escape(key)
        i = index[key]
        title = label or f'実験 {runs[i]["number"]}'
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
    freshness = f"研究メモ　{_updated(note_time)}<br>実験台帳　{_updated(ledger_time)}"
    if data["count"] and note_time is not None and ledger_time is not None and int(ledger_time) > int(note_time):
        stats += "<li>研究メモの更新後に台帳が変わりました。</li>"
    focus = ""
    if theme := notes.get("研究テーマ"):
        focus += f'<div class="topic">{escape(theme)}</div>'
    if question:
        focus += f'<p class="question">{escape(question)}</p>'
    if context:
        focus += f"<dl>{context}</dl>"
    if stats:
        focus += f"<ul>{stats}</ul>"
    if focus:
        focus = f'<section id="summary">{focus}</section>'

    def hypotheses(items):
        rows = [(escape(title), escape(state), sources(keys)) for title, state, keys in items]
        return _table(("仮説", "検証状況", "根拠"), rows) if rows else ""

    evidence = hypotheses(data["hypotheses"])
    for i, (title, items) in enumerate(data["questions"].items(), 1):
        evidence += f"<h3><span>RQ{i}</span>{escape(title)}</h3>" + hypotheses(items)
    if evidence:
        heading = "研究の問いと仮説" if data["questions"] else "仮説と根拠"
        evidence = f'<section id="hypotheses"><h2>{heading}</h2>{evidence}</section>'
    if conditions := notes.get("仮説・制約・評価条件"):
        evidence += f'<details class="info"><summary>評価条件と制約</summary><p>{prose(conditions)}</p></details>'
    rows = []
    for run in runs:
        values = "　".join(f"{k}={v if v is not None else '要確認'}" for k, v in run["metrics"].items())
        if run.get("omitted"):
            values += f"　ほか{run['omitted']}項目"
        status = escape(run["status"]) + ("<br>訂正・撤回あり" if run["corrected"] else "")
        if run.get("source") == "markers":
            status += "<br>監視記録から確認"
        name = f'実験 {run["number"]}　{escape(run["title"] or "名称未記入")}'
        rows.append((name, status, escape(values or "—"), f'<code>{escape(run["id"])}</code>'))
    history = ""
    if rows:
        headings = ("実験", "状態", "台帳の数値", "実験 ID")
        limit = len(data["rows"])
        history = _table(headings, rows[:limit], offset=0)
        history += '<p class="note">新しい順に最大12件を表示します。数値は台帳の記載で、横線は未確認です。実験条件や CLI から申告した値は元の記録で確認してください。</p>'
        if data["older"]:
            history += "<h3>根拠に使った過去の実験</h3>" + _table(headings, rows[limit:], offset=limit)
        total = data["count"]
        count = f"全{total}件中{len(rows)}件" if len(rows) < total else f"{total}件"
        history = f'<details class="info" id="runs"><summary>実験の記録を見る（{count}）</summary>{history}</details>'
    reviews = "".join(f'<article><p>{prose(text)}</p><p class="note">根拠　{sources(keys)}</p></article>' for text, keys in data["reviews"])
    if reviews:
        reviews = f'<details class="info"><summary>振り返り</summary>{reviews}</details>'
    if not (focus or evidence or history or reviews):
        focus = "<section>研究メモと実験台帳には、まだ記録がありません。</section>"
    html = f"""<!doctype html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>研究の現在地</title>
<style>{_fonts()}{STYLE}</style>
<header><h1>研究の現在地</h1><time>{datetime.now().astimezone():%Y/%m/%d %H:%M %Z} 時点</time></header>
<main>{focus}{evidence}{reviews}{history}</main>
<footer><details><summary>記録の更新日時</summary>{freshness}</details>
<details><summary>書体　Noto Sans JP</summary><pre style="white-space:pre-wrap" lang="en">{escape((FONTS / "OFL.txt").read_text(encoding="utf-8"))}</pre></details></footer></html>"""
    # 通知欄には研究メモや実験名を出さない。
    status = "、".join(f"{n}件が{label}" for label, n in counts.items())
    summary = f"実験は{status}です。" if status else ""
    if data["checks"]:
        summary += "研究方針の根拠に確認が必要な箇所があります。添付の「要確認」をご覧ください。"
    elif not notes and not evidence and not reviews and not rows:
        summary += "研究メモと実験台帳には、まだ記録がありません。"
    else:
        summary += "研究の進み具合を添付にまとめました。"
    return f"*研究の現在地*\n{summary}", (FILENAME, html)
