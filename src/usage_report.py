"""python -m src.usage_report で実行記録と最新の評価を読み取り専用で集計する。"""

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

TASKS = {"probe": "モデル確認", "review": "夜間の棚卸し", "feedback": "改善", "weekly": "週報", "scheduled": "定期実行",
         "experiment": "実験分析", "onboarding": "初回案内"}
FAILURES = {"timeout": "時間切れ", "unavailable": "CLI なし", "execution": "実行例外", "cli": "CLI エラー"}
TOKENS = ("input_tokens", "output_tokens", "cache_tokens", "total_tokens")
_MODEL_ID = re.compile(r"[a-z0-9._+\[\]:-]{1,100}")


def _ratings(path):
    # ratings は投稿・評価者ごとに最新の1票。先に回答単位でまとめて実行時間やトークンの重複を防ぐ。
    if not path.exists():
        return {}, "評価ファイルなし"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if "reply_id" not in {row[1] for row in db.execute("PRAGMA table_info(replies)")}:
                return {}, "回答 ID のある評価記録なし"
            rows = db.execute("""
                SELECT reply_id, COUNT(*) FILTER (WHERE value='up'), COUNT(*) FILTER (WHERE value='down')
                FROM replies LEFT JOIN ratings USING(channel, message_ts)
                WHERE reply_id <> '' GROUP BY reply_id
            """)
            return {key: (up, down) for key, up, down in rows}, ""
    except sqlite3.Error:
        return {}, "評価ファイルを読み取れませんでした"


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
    """対象チャンネルで期間内に完了した回答をモデル別に数え、回数順で返す。"""
    if not channel:
        return []
    legacy = None
    replies = {}
    try:
        with (runtime / "usage.jsonl").open("rb") as source:
            for line in source:
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or row.get("success") is not True:
                        continue
                    if any(row.get(flag) for flag in ("probe", "review", "onboarding", "feedback", "weekly")):
                        continue
                    when = datetime.fromisoformat(row["timestamp"])
                    if when.tzinfo is None or not start <= when.timestamp() < end:
                        continue
                    rid, model = row["reply_id"], row["model"]
                    if not isinstance(rid, str) or not rid.strip() or not _MODEL_ID.fullmatch(model):
                        continue
                except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                    continue
                if "channel" not in row:
                    if legacy is None:
                        legacy = _reply_channels(runtime / "ratings.sqlite3")
                    row["channel"] = legacy.get(rid)
                # 再記録は1件。投稿先やモデルが食い違う回答はどちらにも入れない。
                item = (row["channel"], model)
                if replies.setdefault(rid, item) != item:
                    replies[rid] = None
    except OSError:
        return []
    counts = Counter(item[1] for item in replies.values() if item and item[0] == channel)
    return sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))


def _add(groups, record, ratings):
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
    votes = ratings.pop(record.get("reply_id"), None)
    stats = groups[task, provider, model, effort]
    stats["runs"] += 1
    stats["seconds"] += duration
    if not success:
        failure = record.get("failure")
        stats[failure if failure in tuple(FAILURES) else "unknown"] += 1
    if _number(record.get("attempts")) and _number(record.get("timeouts")):
        stats["tracked"] += 1
        stats["attempts"] += record["attempts"]
        stats["timeouts"] += record["timeouts"]
    if counts[-1] is not None:
        stats["measured"] += 1
        stats.update(dict(zip(TOKENS, counts)))
    if votes is None:
        stats["unmatched"] += 1
    else:
        stats["up"] += votes[0]
        stats["down"] += votes[1]
        stats["rated" if any(votes) else "unrated"] += 1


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
        yield (f"  ボタン評価 {stats['rated']}件（👍 {stats['up']}票、👎 {stats['down']}票）"
               f"　票なし {stats['unrated']}件")


def report(runtime):
    groups = defaultdict(Counter)
    ratings, notice = _ratings(runtime / "ratings.sqlite3")
    skipped = 0
    try:
        with (runtime / "usage.jsonl").open("rb") as source:
            for line in source:
                try:
                    _add(groups, json.loads(line), ratings)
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
    if ratings:
        output.append(f"実行記録を照合できない回答 {len(ratings)}件")
    for key, stats in sorted(groups.items()):
        output.extend(_lines(key, stats))
    return "\n".join(output)


if __name__ == "__main__":
    print(report(Path(__file__).resolve().parents[1] / "runtime"))
