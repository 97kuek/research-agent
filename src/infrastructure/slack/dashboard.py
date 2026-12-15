"""Slack の本文に要点を載せ、ブラウザーで開ける単独の HTML を添付する。"""

from collections import Counter
from datetime import datetime, timedelta
from html import escape

from ...application.dashboard import Week
from ...domain.schedule import DAYS

STYLE = """
*{box-sizing:border-box}
body{margin:auto;padding:32px 5%;max-width:1060px;font:14px/1.6 system-ui,sans-serif;color:#221e40;font-variant-numeric:tabular-nums}
header,section{border-top:2px solid #5c38cf;padding:16px 0 22px}
header{border-width:6px}
h1,h2,p{margin:0}h1{font-size:clamp(22px,4vw,31px)}h2{font-size:18px;margin-bottom:12px}
h1,h2,strong{color:#4a2bb5}small,p,footer{color:#605f78}
strong{display:block;font-size:25px;line-height:1.5}
.grid,.pair{display:grid;gap:22px;grid-template-columns:repeat(2,minmax(0,1fr))}
.grid{grid-template-columns:repeat(4,1fr);gap:12px}
.grid div{border-left:2px solid #e0dafa;padding-left:12px}
.day{display:grid;align-items:center;grid-template-columns:85px 1fr 52px 52px;gap:8px;padding:4px 0;text-align:right}
.day span:first-child{text-align:left}
i{display:block;height:9px;background:#5837c9;border-radius:2px}
.day i+i{margin-top:2px;background:#c8baf7}
.row{display:grid;align-items:center;grid-template-columns:minmax(120px,2fr) 2fr 65px;gap:10px;margin:7px 0}
.row span{overflow-wrap:anywhere}.row b{text-align:right}
table{width:100%;border-collapse:collapse;text-align:right;font-variant-numeric:tabular-nums}
td,th{padding:8px;border-bottom:1px solid #e0dafa}td:first-child,th:first-child{text-align:left}
footer{border-top:1px solid #c8baf7;padding:12px 0;font-size:12px}
@media(max-width:720px){body{padding:18px}.grid{grid-template-columns:repeat(2,1fr)}.pair{grid-template-columns:1fr;gap:0}}
@media print{body{padding:0;font-size:12px}*{print-color-adjust:exact}section{break-inside:avoid}}
"""


def _period(week: Week) -> str:
    return f"{week.start:%Y/%m/%d} 〜 {week.start + timedelta(days=6):%m/%d}"


def _days(current: Week, previous: Week) -> str:
    maximum = max([1, *current.days.values(), *previous.days.values()])
    rows = []
    for index in range(7):
        day = current.start + timedelta(days=index)
        counts = (current.days[day], previous.days[day - timedelta(days=7)])
        bars = "".join(f'<i style="width:{n / maximum:.2%}"></i>' for n in counts)
        rows.append(f'<div class="day"><span>{day:%m/%d}（{DAYS[day.weekday()]}）</span><div>{bars}</div>'
                    f'<b>{counts[0]:,}</b><small>{counts[1]:,}</small></div>')
    return "".join(rows)


def _ranking(counts: Counter) -> str:
    maximum = max(counts.values(), default=1)
    return "".join(f'<div class="row"><span>{escape(name)}</span><i style="width:{count / maximum:.2%}"></i><b>{count:,}</b></div>'
                   for name, count in counts.most_common()) or "<p>記録なし</p>"


def _experiments(week: Week) -> str:
    if not week.experiments:
        return "終了記録なし"
    return "・".join(f"{label} {week.experiments[label]} 件" for label in ("完了", "中断", "失敗"))


def _models(week: Week) -> str:
    rows = []
    for name, count in week.models.most_common():
        stats = week.performance[name].summary()
        rows.append(f"<tr><td>{escape(name)}</td><td>{count}</td><td>{stats['中央値（秒）']}</td>"
                    f"<td>{stats['失敗率']}（{stats['失敗数']}/{stats['成否記録']}）</td>"
                    f"<td>{stats['トークン']}（{stats['使用量記録']}回分）</td></tr>")
    return "".join(rows) or '<tr><td colspan="5">記録なし</td></tr>'


def send(client, channel: str, thread_ts: str | None, text: str, attachment: tuple[str, str]) -> None:
    filename, html = attachment
    client.files_upload_v2(channel=channel, thread_ts=thread_ts, initial_comment=text, content=html,
                           filename=filename, title="Research Agent 利用ダッシュボード")


def render(week: Week, previous: Week, jobs: dict[str, int], *, as_of: datetime | None = None) -> tuple[str, str]:
    total, last = week.days.total(), previous.days.total()
    failed = week.outcomes["failed"]
    comparison = f"前週比 {total - last:+,} 件" if last else "前週の記録なし"
    tokens = week.tokens
    stamp = f"　{as_of.astimezone():%m/%d %H:%M %Z} 時点（本日は途中集計）" if as_of else ""
    title = f"Research Agent 利用レポート　{_period(week)}{stamp}"
    text = (f"*{title}*\n会話と自動報告 {total:,} 件（{comparison}）・失敗 {failed:,} 件・応答時間の中央値 {week.response_time}\n"
            f"実験　{_experiments(week)}\n定期実行 {sum(jobs.values()):,} 件・失敗 {jobs.get('failed', 0):,} 件")
    html = f"""<!doctype html>
<html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>{STYLE}</style>
<header><h1>Research Agent 利用ダッシュボード</h1><p>{_period(week)}　比較期間　{_period(previous)}{stamp}</p></header>
<section class="grid">
<div>会話と自動報告<strong>{total:,} 件</strong><small>{comparison}</small></div>
<div>処理成功<strong>{week.outcomes['success']:,} 件</strong><small>失敗 {failed:,} 件・見送り {week.outcomes['skipped']:,} 件</small></div>
<div>応答時間の中央値<strong>{week.response_time}</strong><small>成功した処理のみ</small></div>
<div>ツール呼び出し<strong>{week.tools.total():,} 回</strong><small>モデル実行 {week.models.total():,} 回</small></div>
</section>
<section><h2>日ごとの処理件数</h2>
<div class="day"><span>日付</span><span></span><b>対象週</b><small>前週</small></div>{_days(week, previous)}
</section>
<div class="pair"><section><h2>モデル別の実行回数</h2>{_ranking(week.models)}</section>
<section><h2>ツール別の呼び出し回数</h2>{_ranking(week.tools)}</section></div>
<section style="overflow-x:auto"><h2>モデルごとの処理結果</h2>
<table><thead><tr><th>モデル</th><th>回数</th><th>成功時の中央値（秒）</th><th>失敗率（失敗/計測）</th><th>トークン</th></tr></thead>
<tbody>{_models(week)}</tbody></table><small>再試行と報告役も1回ずつ計測。トークンはキャッシュを含みます。</small></section>
<section><h2>実験の終了結果</h2><p>対象週　{_experiments(week)}</p><p>前週　{_experiments(previous)}</p>
<small>終了を検知した日で集計。手動停止と終了日時のない旧記録は含みません。</small></section>
<section><h2>トークン使用量</h2><div class="grid">
<div>入力<strong>{tokens['input']:,}</strong></div><div>出力<strong>{tokens['output']:,}</strong></div>
<div>キャッシュ<strong>{tokens['cache']:,}</strong></div><div>計測できた実行<strong>{week.measured_runs:,} / {week.models.total():,}</strong></div>
</div></section>
<section><h2>自動処理</h2><div class="grid">
<div>実験の自動報告<strong>{week.reports:,} 件</strong><small>会話と自動報告の内数</small></div>
<div>定期実行の成功<strong>{jobs.get('success', 0):,} 件</strong></div>
<div>定期実行の失敗<strong>{jobs.get('failed', 0):,} 件</strong></div>
<div>結果不明・実行中<strong>{jobs.get('unknown', 0) + jobs.get('running', 0):,} 件</strong></div>
</div></section>
<footer>全チャンネルの実行記録を集計しています。会話と自動報告は終了日、定期実行は予定日で数えます。
処理成功は返信処理の成否を示します。モデルとツールには再試行・報告役も含みます。
記録のない日や未取得の使用量は集計に含みません。導入直後やログ退避後は一部の期間しか比較できません。</footer></html>"""
    return text, html
