"""会話の本文を使わず、直近の成否と対応が必要な状態を判定する。"""

from collections.abc import Iterable
from datetime import datetime

from .dashboard import experiment_results

REASONS = {"auth": "認証", "limit": "利用上限", "model": "モデル設定", "context": "会話長"}


def assess(records: Iterable[dict], experiments: Iterable[dict], since: float) -> tuple[dict, dict]:
    latest = {}
    issues = {}
    delivery = None
    for record in records:
        try:
            when = datetime.fromisoformat(record["finished_at"])
            stamp = when.timestamp()
        except (TypeError, KeyError, ValueError, OverflowError, OSError):
            continue
        if not record.get("background") and (record.get("failure_stage") == "delivery" or record.get("outcome") == "success"):
            if delivery is None or delivery[0] <= stamp:
                delivery = stamp, record.get("failure_stage") == "delivery"
        if not isinstance(record.get("runs"), list):
            continue
        for run in record["runs"]:
            if not isinstance(run, dict) or run.get("backend") not in ("claude", "codex") or type(run.get("failed")) is not bool:
                continue
            if run.get("failure_kind") == "review":
                continue  # 応答後の検査失敗は CLI の障害に含めない。
            provider = "Claude Code" if run["backend"] == "claude" else "Codex"
            if provider in latest and latest[provider][0] > stamp:
                continue
            reason = run.get("failure_kind")
            outcome = "成功" if not run["failed"] else "失敗"
            if run["failed"] and isinstance(reason, str) and reason in REASONS:
                outcome = f"失敗（{REASONS[reason]}に関するエラー）"
            latest[provider] = stamp, outcome
    if delivery and delivery[0] >= since and delivery[1]:
        issues["Slack返信"] = "返信の配送で失敗しました。アプリの参加状態と投稿権限を確認してください。"
    values = {}
    for provider, (stamp, outcome) in latest.items():
        key = f"{provider}の直近の実行"
        values[key] = f"{datetime.fromtimestamp(stamp):%m/%d %H:%M} {outcome}"
        if stamp >= since and outcome != "成功":
            issues[key] = f"{provider} の実行が{outcome}しました。サーバーで該当時刻のCLIの記録を確認してください。"
    experiments = list(experiments)
    pending = sum(not item.get("notified") and item.get("delivery") in ("partial", "unknown", "attachments") for item in experiments)
    held = sum(not item.get("notified") and item.get("delivery") == "held" for item in experiments)
    if held:
        issues["実験報告の保留"] = f"送信先を確認できない実験報告が{held}件あります。依頼者の権限と作業場を確認してください。"
    if pending:
        issues["実験報告"] = f"届いたか確認できない実験報告が{pending}件あります。元のスレッドに本文と添付があるか確認してください。"
    results = sorted((stamp, status) for stamp, status, _ in experiment_results(experiments) if stamp >= since)
    if len(results) >= 2 and all(status != "完了" for _, status in results[-2:]):
        labels = "、".join(status for _, status in results[-2:])
        issues["実験"] = f"直近2件の実験が正常に終わりませんでした（{labels}）。終了の記録がなければ「中断」、エラーで終われば「失敗」と表示します。"
    return values, issues
