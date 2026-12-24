"""利用状況は Slack のモーダル、研究の現在地は持ち出せる HTML で届ける。"""

from datetime import date, datetime, timedelta

from ...application.dashboard import Week
from ...domain.schedule import DAYS
from . import replies

LATEST = "usage_latest"
WEEK = "usage_week"


def _period(week: Week) -> str:
    return f"{week.start:%Y/%m/%d} 〜 {week.start + timedelta(days=6):%m/%d}"


def _experiments(week: Week) -> str:
    if not week.experiments:
        return "終了記録なし"
    return "・".join(f"{label} {week.experiments[label]} 件" for label in ("完了", "中断", "失敗"))


def _plain(text: str) -> dict:
    return {"type": "plain_text", "text": text}


def blocks(week: Week, previous: Week, end: date | None = None) -> list[dict]:
    items = []
    if week.days or previous.days:
        labels = [DAYS[(week.start + timedelta(days=i)).weekday()] for i in range(7)]
        series = [{"name": name, "data": [{"label": label, "value": w.days[w.start + timedelta(days=i)]}
                                         for i, label in enumerate(labels)]} for name, w in (("対象週", week), ("前週", previous))]
        items.append({"type": "data_visualization", "title": "会話と自動報告の日別件数",
                      "chart": {"type": "line", "axis_config": {"categories": labels, "y_label": "件"}, "series": series}})
    actions = [{"type": "button", "action_id": LATEST, "text": _plain("最新の利用状況を開く")}]
    if end:
        actions.insert(0, {"type": "button", "action_id": WEEK, "value": end.isoformat(), "text": _plain("この週の内訳")})
    return [*items, {"type": "actions", "elements": actions}]


def send(client, channel: str, thread_ts: str | None, text: str, attachment: tuple[str, str] | list[dict], *, footer: str = "") -> None:
    if isinstance(attachment, list):
        replies.reply(client, channel, thread_ts, text, blocks=attachment, footer=footer)
        return
    filename, html = attachment
    client.files_upload_v2(channel=channel, thread_ts=thread_ts, initial_comment=f"{text}\n\n{footer}" if footer else text,
                           content=html, filename=filename, title="研究の現在地")


def summary(week: Week, previous: Week, jobs: dict[str, int], *, as_of: datetime | None = None) -> str:
    total, last = week.days.total(), previous.days.total()
    comparison = f"前週比 {total - last:+,} 件" if last else "前週の記録なし"
    stamp = f"　{as_of.astimezone():%m/%d %H:%M %Z} 時点（本日は途中集計）" if as_of else ""
    return (f"**Research Agent 利用レポート　{_period(week)}{stamp}**\n"
            f"会話と自動報告 {total:,} 件（{comparison}）・失敗 {week.outcomes['failed']:,} 件・応答時間の中央値 {week.response_time}\n"
            f"実験　{_experiments(week)}\n定期実行 {sum(jobs.values()):,} 件・失敗 {jobs.get('failed', 0) + jobs.get('partial', 0):,} 件")


def modal(message: str) -> dict:
    return {"type": "modal", "title": _plain("利用ダッシュボード"), "close": _plain("閉じる"),
            "blocks": [{"type": "section", "text": _plain(message)}]}


def view(week: Week, previous: Week, jobs: dict[str, int], *, as_of: datetime | None = None) -> dict:
    stamp = f"　{as_of.astimezone():%H:%M %Z} 時点の途中集計" if as_of else ""
    page = modal(f"{_period(week)}{stamp}\n前週　{_period(previous)}")
    blocks = page["blocks"]

    def section(title, lines):
        blocks.append({"type": "header", "text": _plain(title)})
        for start in range(0, len(lines) or 1, 12):
            blocks.append({"type": "section", "text": _plain("\n".join(lines[start:start + 12]) or "記録なし")})

    section("会話と自動報告", [
        f"{week.days.total():,} 件（前週 {previous.days.total():,} 件）　うち自動報告 {week.reports:,} 件",
        f"成功 {week.outcomes['success']:,} 件　失敗 {week.outcomes['failed']:,} 件　見送り {week.outcomes['skipped']:,} 件",
        f"応答時間の中央値　{week.response_time}（前週 {previous.response_time}）",
    ])
    section("実験", [f"対象週　{_experiments(week)}", f"前週　　{_experiments(previous)}"])
    now, before = week.report_summary, previous.report_summary
    section("自動報告の配信", [f"{k}　{now.get(k, '—')}（前週 {before.get(k, '—')}）" for k in now | before]
            + [f"所要時間の中央値　{week.report_time}（前週 {previous.report_time}）"])
    section("承認と追加投稿", [f"対象週　{week.intervention_summary}", f"前週　　{previous.intervention_summary}"])
    days = (week.start + timedelta(days=i) for i in range(7))
    section("日ごとの処理件数", [f"{d:%m/%d}（{DAYS[d.weekday()]}）　{week.days[d]:,} 件（前週 {previous.days[d - timedelta(days=7)]:,} 件）" for d in days])
    rows = []
    for name, count in week.models.most_common():
        stats = week.performance[name].summary()
        tokens = stats["トークン"]
        usage = f"{tokens:,} トークン（{stats['使用量記録']}回分）" if isinstance(tokens, int) else "使用量未計測"
        rows.append(f"{name}　{count:,} 回　{usage}\n中央値 {stats['中央値（秒）']} 秒　失敗率 {stats['失敗率']}（{stats['失敗数']}/{stats['成否記録']}）")
    section("モデル別の実行状況", rows)
    t = week.tokens
    section("トークン使用量", [f"入力 {t['input']:,}　出力 {t['output']:,}　キャッシュ {t['cache']:,}",
                        f"計測できた実行　{week.measured_runs:,} / {week.models.total():,} 回"] if week.measured_runs else ["未計測"])
    section("ツールの呼び出し", [f"{name}　{n:,} 回" for name, n in week.tools.most_common()])
    section("定期実行", [
        f"配信済み {jobs.get('delivered', 0)} 件　投稿なし {jobs.get('silent', 0)} 件　配信先なし {jobs.get('no_target', 0)} 件",
        f"失敗 {jobs.get('failed', 0)} 件　一部未配信 {jobs.get('partial', 0)} 件　配信未確認 {jobs.get('success', 0)} 件",
        f"結果不明 {jobs.get('unknown', 0)} 件　実行中 {jobs.get('running', 0)} 件",
    ])
    blocks.append({"type": "context", "elements": [_plain("全チャンネルを集計。会話と自動報告は終了日、定期実行は予定日で集計します。モデルの実行には再試行も含みます。保存されている記録だけを集計します。")]})
    return page
