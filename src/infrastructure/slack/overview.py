"""会話・予約・手元のプレビューで共通の研究レポート。"""

from base64 import b64encode
from datetime import datetime
from html import escape
from pathlib import Path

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
header,nav,ul{display:flex;align-items:baseline;flex-wrap:wrap;gap:6px 22px}
header{justify-content:space-between}
h1,h2,dl,dd,p,ul{margin:0}
h1,h2,dt,a,strong,li::marker{color:var(--purple);font-weight:700}
h1{font-size:28px}h2{font-size:21px;margin-bottom:12px}dt{font-size:15px}
p,dd{white-space:pre-line}
nav,footer{border-top:1px solid var(--line);margin-top:14px;padding-top:12px}
nav,time,footer,li,table,.note{font-size:14px}
nav a{text-decoration:none}nav a:hover{text-decoration:underline}
section,footer{margin-top:38px;scroll-margin-top:16px}
#summary{background:var(--paper);padding:20px 24px}
#summary h2{font-size:15px;margin:0}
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
.note,article+article{margin-top:14px}
@media(max-width:700px){
 body{padding:18px 16px}h1{font-size:clamp(17px,5.5vw,22px)}h2,.question{font-size:19px}
 section,footer{margin-top:26px}#summary{padding:16px}
 nav{gap:6px 14px}ul{display:grid;grid-template-columns:1fr 1fr;column-gap:10px}
 thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
 table,tbody,tr{display:block}
 tr{border-bottom:1px solid var(--line);padding:10px 0}tr:first-child{border-top:2px solid var(--purple)}
 td{display:grid;grid-template-columns:7em 1fr;gap:8px;padding:3px 0;border:0}
 td::before{content:attr(data-label);color:var(--purple);font-weight:bold}
}
@media print{body{padding:0;print-color-adjust:exact}nav{display:none}tr,article,dl{break-inside:avoid}h2{break-after:avoid}}
"""


def _table(head, rows, *, anchors=False):
    headers = "".join(f'<th scope="col">{label}</th>' for label in head)
    body = []
    for index, row in enumerate(rows):
        anchor = f' id="run-{index}"' if anchors else ""
        cells = "".join(f'<td data-label="{label}"><div>{value}</div></td>' for label, value in zip(head, row, strict=True))
        body.append(f"<tr{anchor}>{cells}</tr>")
    return f"<table><thead><tr>{headers}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def render(data: dict) -> tuple[str, tuple[str, str]]:
    notes, active = data["sections"], data["active"]
    question = notes.get("今の問い", "問いは未記入です")
    decision = notes.get("次の判断") or notes.get("未解決の課題") or "次の判断は未記入です"
    topics = {"次の判断": decision, "決めた方針と理由": notes.get("決めた方針と理由", "未記入"), "仮説・制約・評価条件": notes.get("仮説・制約・評価条件")}
    context = "".join(f"<div><dt>{label}</dt><dd>{escape(value)}</dd></div>" for label, value in topics.items() if value)
    counts = {"実験台帳": data["count"], **{state: active.get(state, 0) for state in ("実行中", "承認待ち", "起動未確認")}}
    stats = "".join(f"<li>{label} <strong>{number} 件</strong></li>" for label, number in counts.items())
    recent = {run["id"]: i for i, run in enumerate(data["rows"])}

    def sources(keys):
        links = []
        for key in keys:
            label = f"<code>{escape(key)}</code>"
            links.append(f'<a href="#run-{recent[key]}">{label}</a>' if key in recent else label)
        return "、".join(links) or "—"

    hypotheses = [(escape(title), escape(state), sources(keys)) for title, state, keys in data["hypotheses"]]
    evidence = _table(("仮説", "検証状況", "根拠の実験 ID"), hypotheses) if hypotheses else "<p>検証状況は未記入です。</p>"
    rows = []
    for run in data["rows"]:
        values = "　".join(f"{k}={v if v is not None else '要確認'}" for k, v in run["metrics"].items())
        if run.get("omitted"):
            values += f"　ほか{run['omitted']}項目"
        rows.append((escape(run["title"] or "名称未記入"), escape(run["status"]), escape(values or "—"), f'<code>{escape(run["id"])}</code>'))
    history = "<p>実験の記録はまだありません。</p>"
    if rows:
        history = _table(("実験", "状態", "台帳の数値", "実験 ID"), rows, anchors=True)
        history += '<p class="note">新しい順に最大12件を表示します。数値は台帳の記載で、横線は未確認です。実験条件や CLI から申告した値は元の記録で確認してください。</p>'
    reviews = "".join(f'<article><p>{escape(text)}</p><p class="note">根拠　{sources(keys)}</p></article>' for text, keys in data["reviews"])
    sections = {"summary": "今の問い", "hypotheses": "仮説と根拠"}
    if reviews:
        sections["reviews"] = "振り返り"
        reviews = f'<section id="reviews"><h2>振り返り</h2>{reviews}</section>'
    sections["runs"] = "最近の実験"
    nav = "".join(f'<a href="#{key}">{name}</a>' for key, name in sections.items())
    html = f"""<!doctype html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>研究の現在地</title>
<style>{_fonts()}{STYLE}</style>
<header><h1>Research Agent　研究の現在地</h1><time>{datetime.now().astimezone():%Y/%m/%d %H:%M %Z} 時点</time></header>
<nav aria-label="目次">{nav}</nav>
<section id="summary"><h2>今の問い</h2><p class="question">{escape(question)}</p><dl>{context}</dl><ul>{stats}</ul></section>
<section id="hypotheses"><h2>仮説と根拠</h2>{evidence}</section>{reviews}
<section id="runs"><h2>最近の実験</h2>{history}</section>
<footer>研究メモと実験台帳を参照。判断・仮説はメモに記載された時点のものです。
<details><summary>書体　Noto Sans JP</summary><pre style="white-space:pre-wrap" lang="en">{escape((FONTS / "OFL.txt").read_text(encoding="utf-8"))}</pre></details></footer></html>"""
    # 通知欄には研究メモや実験名を出さない。
    status = "、".join(f"{n}件が{label}" for label, n in counts.items() if label != "実験台帳" and n)
    summary = f"実験は{status}です。" if status else ""
    if not notes and not data["hypotheses"] and not reviews and not rows:
        summary += "研究メモと実験台帳には、まだ記録がありません。"
    else:
        summary += "研究の進み具合を添付にまとめました。"
    return f"*研究の現在地*\n{summary}", (FILENAME, html)
