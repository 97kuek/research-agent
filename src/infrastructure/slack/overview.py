"""会話・予約・手元のプレビューで共通の研究レポート。"""

from datetime import datetime
from html import escape

from .dashboard import STYLE

FILENAME = "research-overview.html"


def _table(head, rows):
    def cells(tag, values):
        return "<tr>" + "".join(f"<{tag}>{escape(value)}</{tag}>" for value in values) + "</tr>"

    return "<table><thead>" + cells("th", head) + "</thead><tbody>" + "".join(cells("td", row) for row in rows) + "</tbody></table>"


def render(data: dict) -> tuple[str, tuple[str, str]]:
    notes, active = data["sections"], data["active"]
    question = notes.get("今の問い", "問いは未記入です")
    decision = notes.get("次の判断") or notes.get("未解決の課題") or "次の判断は未記入です"
    counts = {"実験台帳": data["count"], **{state: active.get(state, 0) for state in ("実行中", "承認待ち", "起動未確認")}}
    stats = "".join(f"<div>{label}<strong>{number} 件</strong></div>" for label, number in counts.items())
    summary = " ・ ".join(f"{label} {value}件" for label, value in counts.items())
    hypotheses = [(title, state, "、".join(keys) or "—") for title, state, keys in data["hypotheses"]]
    evidence = _table(("仮説", "検証状況", "根拠の実験 ID"), hypotheses) if hypotheses else "<p>検証状況は未記入です。</p>"
    rows = []
    for run in data["rows"]:
        values = "　".join(f"{k}={v if v is not None else '要確認'}" for k, v in run["metrics"].items())
        if run.get("omitted"):
            values += f"　ほか{run['omitted']}項目"
        rows.append((run["title"] or "名称未記入", run["status"], values or "—", run["id"]))
    reviews = "".join(f'<section><p>{escape(text)}</p><small>根拠　{escape("、".join(keys))}</small></section>' for text, keys in data["reviews"])
    history = _table(("実験", "状態", "台帳の数値", "実験 ID"), rows) if rows else "<p>実験の記録はまだありません。</p>"
    html = f"""<!doctype html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>研究の現在地</title>
<style>{STYLE}
td,th,td:last-child,th:last-child{{text-align:left;white-space:normal;overflow-wrap:anywhere;vertical-align:top}}
table{{table-layout:fixed}}p,h1{{white-space:pre-line;overflow-wrap:anywhere}}
@media(max-width:580px){{table{{font-size:12px}}td,th{{padding:6px 3px}}}}
</style><header><small>研究の現在地　{datetime.now().astimezone():%Y/%m/%d %H:%M %Z}</small>
<h1>{escape(question)}</h1></header>
<section><h2>次の判断</h2><p>{escape(decision)}</p></section>
<section class="grid">{stats}</section>
<section><h2>仮説と根拠</h2>{evidence}<p>{escape(notes.get("仮説・制約・評価条件", ""))}</p></section>{reviews}
<section><h2>最近の実験</h2>{history}
<small>登録順で直近12件。数値は台帳の記載で、横線は未確認です。条件の異なる実験や直接 CLI の申告は原文で確認してください。</small></section>
<section><h2>決めた方針と理由</h2><p>{escape(notes.get("決めた方針と理由", "未記入"))}</p></section>
<footer>研究メモと実験台帳を参照。判断・仮説はメモに記載された時点のものです。</footer></html>"""
    return f"*研究の現在地*\n{summary}\n次の判断と根拠は添付の研究レポートで確認できます。", (FILENAME, html)
