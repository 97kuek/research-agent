"""python -m src.usage_report で実行記録と Slack 本文の投稿状況を読み取り専用で集計する。"""

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

TASKS = {"probe": "モデル確認", "review": "夜間の棚卸し", "feedback": "改善", "weekly": "週報", "scheduled": "定期実行",
         "experiment": "実験分析", "onboarding": "初回案内"}
FAILURES = {"timeout": "時間切れ", "unavailable": "CLI なし", "execution": "実行例外", "cli": "CLI エラー"}
TOKENS = ("input_tokens", "output_tokens", "cache_tokens", "total_tokens")
_MODEL_ID = re.compile(r"[a-z0-9._+\[\]:-]{1,100}")
_POST_TS = re.compile(r"[0-9]{1,16}\.[0-9]{1,6}")


def _reply_ids(path):
    """過去の評価に関係なく、投稿を確認できた回答を一度だけ数える。"""
    if not path.exists():
        return set(), "返信記録なし"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return {row[0] for row in db.execute("SELECT reply_id FROM replies WHERE reply_id <> ''")}, ""
    except sqlite3.Error:
        return set(), "返信記録を読み取れませんでした"


def _number(value):
    return type(value) is int and value >= 0


def _reply_channels(path):
    """旧記録は回答 ID に対応する投稿先が一意のときだけ集計できる。"""
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return dict(db.execute("""
                SELECT reply_id, MIN(channel) FROM replies WHERE reply_id <> '' GROUP BY reply_id
                HAVING MIN(channel) = MAX(channel) AND COUNT(channel) = COUNT(*)
            """))
    except sqlite3.Error:
        return {}


def weekly_models(runtime, channel, start, end):
    """完了した回答をモデル別に集計する。0件を確認できたら空配列、確認できなければ None。"""
    if not channel:
        return None
    legacy = None
    replies = {}
    incomplete = False
    try:
        with (runtime / "usage.jsonl").open("rb") as source:
            for line in source:
                try:
                    row = json.loads(line)
                    if not isinstance(row["success"], bool):
                        raise ValueError
                    if not row["success"] or any(row.get(flag) for flag in (
                            "probe", "review", "onboarding", "feedback", "weekly")):
                        continue
                    when = datetime.fromisoformat(row["timestamp"])
                    if when.tzinfo is None:
                        raise ValueError
                    if not start <= when.timestamp() < end:
                        continue
                    rid, model = row["reply_id"], row["model"]
                    if not isinstance(rid, str) or not rid.strip() or not _MODEL_ID.fullmatch(model):
                        raise ValueError
                except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                    incomplete = True
                    continue
                if "channel" not in row:
                    if legacy is None:
                        legacy = _reply_channels(runtime / "ratings.sqlite3")
                    row["channel"] = legacy.get(rid)
                if not isinstance(row["channel"], str) or not row["channel"]:
                    incomplete = True
                # 再記録は1件。投稿先やモデルが食い違う回答はどちらにも入れない。
                item = (row["channel"], model)
                if replies.setdefault(rid, item) != item:
                    replies[rid] = None
                    incomplete = True
    except OSError:
        return None
    counts = Counter(item[1] for item in replies.values() if item and item[0] == channel)
    if not counts and incomplete:
        return None
    return sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))


def _metrics(record):
    """表示できる項目だけに絞る。本文、エラーの詳細、照合用 ID は含めない。"""
    provider, model, effort = (record[key] for key in ("provider", "model", "effort"))
    duration, success = record["duration_seconds"], record["success"]
    task = next((key for key in TASKS if record.get(key) is True), "normal")
    if (provider not in ("claude", "codex") or not _MODEL_ID.fullmatch(model)
            or effort not in ("low", "medium", "high", "xhigh", "max") or type(success) is not bool
            or type(duration) not in (float, int) or not math.isfinite(duration) or duration < 0):
        raise ValueError
    counts = [record.get(key) for key in TOKENS]
    if any(n is not None for n in counts) and (not all(map(_number, counts)) or sum(counts[:3]) != counts[3]):
        raise ValueError
    metrics = dict(task=task, provider=provider, model=model, effort=effort, duration_seconds=duration,
                   success=success, **dict(zip(TOKENS, counts)))
    if _number(record.get("attempts")) and _number(record.get("timeouts")):
        metrics.update(attempts=record["attempts"], timeouts=record["timeouts"])
    return metrics


def _matching_records(runtime, channel, wanted):
    """指定した返信の明細だけを保持し、重複する記録が食い違うときは未取得とする。"""
    records = {}
    if not wanted:
        return records
    try:
        with (runtime / "usage.jsonl").open("rb") as source:
            for line in source:
                try:
                    row = json.loads(line)
                    rid = row["reply_id"]
                    if rid not in wanted:
                        continue
                    metrics = _metrics(row) if row.get("channel", channel) == channel else None
                    if records.setdefault(rid, metrics) != metrics:
                        records[rid] = None
                except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                    continue
    except OSError:
        return {}
    return records


def thread_records(runtime, channel, thread, before=None):
    """Slack に届いた順に10件ずつさかのぼる。欠けた明細を別の回答で埋めない。"""
    if not _POST_TS.fullmatch(thread) or (before is not None and not _POST_TS.fullmatch(before)):
        raise ValueError("Slack の投稿時刻を確認してください。")
    path = runtime / "ratings.sqlite3"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            # 複数の投稿に結び付いた実行の明細は公開しない。
            rows = db.execute("""
                WITH posted AS (
                    SELECT channel, thread_ts, message_ts, reply_id, COUNT(*) OVER (PARTITION BY reply_id) AS n
                    FROM replies
                )
                SELECT message_ts, CASE WHEN n = 1 THEN reply_id END FROM posted
                WHERE channel = ? AND thread_ts = ?
            """, (channel, thread))
            posts = [(ts, rid) for ts, rid in rows if isinstance(ts, str) and _POST_TS.fullmatch(ts)
                     and (before is None or Decimal(ts) < Decimal(before))]
    except sqlite3.Error:
        return {"replies": [], "incomplete": True}
    posts.sort(key=lambda post: Decimal(post[0]), reverse=True)
    result = {"replies": []}
    if len(posts) > 10:
        posts = posts[:10]
        result["next_before"] = posts[-1][0]
    records = _matching_records(runtime, channel, {rid for _, rid in posts if rid})
    for ts, rid in posts:
        details = records.get(rid)
        if details is None:
            result["incomplete"] = True
            details = {"unavailable": True}
        result["replies"].append({"message_ts": ts, **details})
    return result


def _add(groups, record, posted):
    metrics = _metrics(record)
    reply_id = record.get("reply_id")
    matched = reply_id in posted
    stats = groups[metrics["task"], metrics["provider"], metrics["model"], metrics["effort"]]
    stats["runs"] += 1
    stats["seconds"] += metrics["duration_seconds"]
    if not metrics["success"]:
        failure = record.get("failure")
        stats[failure if failure in tuple(FAILURES) else "unknown"] += 1
    if "attempts" in metrics:
        stats["tracked"] += 1
        stats["attempts"] += metrics["attempts"]
        stats["timeouts"] += metrics["timeouts"]
    if metrics["total_tokens"] is not None:
        stats["measured"] += 1
        stats.update({key: metrics[key] for key in TOKENS})
    if matched:
        posted.remove(reply_id)
    else:
        stats["unmatched"] += 1


def _lines(key, stats):
    task, provider, model, effort = key
    n = stats["runs"]
    failed = sum(stats[k] for k in FAILURES) + stats["unknown"]
    yield f"{TASKS.get(task, '対話')} / {provider} / {model} / {effort}"
    yield f"  モデル実行成功 {n - failed}/{n}件　合計 {stats['seconds']:.3f}秒　平均 {stats['seconds']/n:.3f}秒"
    if failed:
        reasons = {**FAILURES, "unknown": "理由不明"}
        yield "  失敗　" + "、".join(f"{label} {stats[k]}件" for k, label in reasons.items() if stats[k])
    if stats["tracked"]:
        yield f"  試行 {stats['attempts']}回　時間切れ {stats['timeouts']}回（記録 {stats['tracked']}/{n}件）"
    tokens = "未取得"
    if stats["measured"]:
        incoming, outgoing, cache, total = (stats[k] for k in TOKENS)
        tokens = f"{total:,}（入力 {incoming:,}、出力 {outgoing:,}、キャッシュ {cache:,}）"
    yield f"  トークン {tokens}　計測 {stats['measured']}/{n}件"
    if task not in ("probe", "review"):
        yield f"  Slack 本文の投稿確認 {n - stats['unmatched']}/{n}件　照合なし {stats['unmatched']}件"


def report(runtime):
    groups = defaultdict(Counter)
    posted, notice = _reply_ids(runtime / "ratings.sqlite3")
    skipped = 0
    try:
        with (runtime / "usage.jsonl").open("rb") as source:
            for line in source:
                try:
                    _add(groups, json.loads(line), posted)
                except (KeyError, TypeError, ValueError, OverflowError):
                    skipped += 1
    except FileNotFoundError:
        return "実行記録はまだありません。"
    except OSError:
        return "実行記録を読み取れませんでした。"
    output = [f"実行 {sum(s['runs'] for s in groups.values())}件"]
    if skipped:
        output.append(f"形式不正で除外 {skipped}行")
    if notice:
        output.append(notice)
    if posted:
        output.append(f"実行記録を照合できない回答 {len(posted)}件")
    for key, stats in sorted(groups.items()):
        output.extend(_lines(key, stats))
    return "\n".join(output)


if __name__ == "__main__":
    print(report(Path(__file__).resolve().parents[1] / "runtime"))
