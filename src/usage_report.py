"""python -m src.usage_report で実行記録と Slack 本文の投稿状況を読み取り専用で集計する。"""

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from . import reply_records

TASKS = {"probe": "モデル確認", "review": "夜間の棚卸し", "feedback": "改善", "weekly": "週報", "scheduled": "定期実行",
         "experiment": "実験分析", "onboarding": "初回案内", "skill": "スキル"}
FAILURES = {"timeout": "時間切れ", "unavailable": "CLI なし", "execution": "実行例外", "cli": "CLI エラー"}
TOKENS = ("input_tokens", "output_tokens", "cache_tokens", "total_tokens")
STEPS = {"claude_turns": "Claude のターン", "web_search": "Web 検索", "mcp_tool_call": "MCP 呼び出し"}
_MODEL_ID = re.compile(r"[a-z0-9._+\[\]:-]{1,100}")
_POST_TS = re.compile(r"[0-9]{1,16}\.[0-9]{1,6}")
_PROMPT = re.compile(r"approved|nightly|(?:persona|codex|feedback|research/nightly|(?:research|profile)/prompt)\.md"
                     r"|turns\.toml#(?:interactive\.)?[a-z_]{1,48}")
_SOURCES = {"shared_memory", "personal_memory", "reply_style", "experiment_notes", "experiment_history"}


def _task(record):
    if "task" not in record:
        # 旧形式の定期週報では weekly と scheduled の両方が立つ。週報を優先する。
        return next((key for key in TASKS if record.get(key) is True), "normal")
    task = record["task"]
    if task != "normal" and task not in TASKS:
        raise ValueError
    return task


def _number(value):
    return type(value) is int and value >= 0


def _records(runtime):
    """破損行も1件として返し、週報と全体集計で欠損を区別できるようにする。"""
    with (runtime / "usage.jsonl").open("rb") as source:
        for line in source:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            yield row if isinstance(row, dict) else {}


def weekly_models(runtime, channel, start, end, *, active=False):
    """集計できた回答数と欠損の有無を返す。他の研究や対象期間外の欠損は除く。"""
    channels = {channel} if isinstance(channel, str) else channel
    if not channels:
        return [], False
    legacy = None
    replies = {}
    incomplete = False
    try:
        for row in _records(runtime):
            try:
                if row.get("success") is False or _task(row) not in ("normal", "experiment", "scheduled"):
                    continue
                when = datetime.fromisoformat(row["timestamp"])
                if when.tzinfo is None:
                    raise ValueError
                if not start <= when.timestamp() < end:
                    continue
                # 同じモデルで複数のスキルを実行しても、週報では回答ごとに1回。
                rid = row["reply_id"]
                models = {row["model"]}
                models.update(item["model"] for item in row.get("skills", ()) if item["success"] is True)
                if (row.get("success") is not True or not isinstance(rid, str)
                        or not rid.strip() or not all(map(_MODEL_ID.fullmatch, models))):
                    raise ValueError
            except (KeyError, TypeError, ValueError, OverflowError):
                if not isinstance(row.get("channel"), str) or row["channel"] in channels:
                    incomplete = True
                continue
            if "channel" not in row:
                if legacy is None:
                    legacy = reply_records.channels(runtime)
                row["channel"] = legacy.get(rid)
            if not isinstance(row["channel"], str) or not row["channel"]:
                incomplete = True
                continue
            # 再記録は1件。投稿先やモデルが食い違う回答はどちらにも入れない。
            item = (row["channel"], models)
            previous = replies.setdefault(rid, item)
            if previous != item:
                replies[rid] = None
                if item[0] in channels or previous and previous[0] in channels:
                    incomplete = True
    except FileNotFoundError:
        # 初めての利用前はファイルが存在しない。返信や実験などの実績があれば欠損とする。
        return [], active or not channels.isdisjoint(reply_records.channels(runtime).values())
    except OSError:
        return [], True
    counts = Counter(model for item in replies.values() if item and item[0] in channels for model in item[1])
    return sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])), incomplete


def _tokens(record):
    if not isinstance(record, dict):
        raise ValueError
    counts = [record.get(key) for key in TOKENS]
    if any(n is not None for n in counts) and (not all(map(_number, counts)) or sum(counts[:3]) != counts[3]):
        raise ValueError
    return dict(zip(TOKENS, counts))


def _guide_read(item):
    """取得時に確かめた相対名と版だけを返す。古い記録や壊れた行から本文を転記しない。"""
    if not isinstance(item, dict) or type(item.get("success")) is not bool:
        return None
    skill, file, version = (item.get(k) for k in ("skill", "file", "version"))
    for value, pattern in ((skill, r"[a-z0-9-]{1,64}"), (file, r"SKILL\.md|(?:references|assets)/[\w. -]{1,255}\.md"),
                           (version, r"[0-9a-f]{16}")):
        if value is None and not item["success"]:
            continue
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            return None
    return dict(skill=skill, file=file, version=version, success=item["success"])


def references(versions, sources):
    """実行ごとに固定の指示の版と参照した資料の種類だけを残す。本文や識別子は含めない。"""
    result = {}
    if isinstance(versions, dict):
        known = {key: value for key, value in versions.items()
                 if isinstance(key, str) and _PROMPT.fullmatch(key)
                 and isinstance(value, str) and re.fullmatch(r"[0-9a-f]{16}", value)}
        if known:
            result["prompt_versions"] = known
    if isinstance(sources, (list, set)):
        names = {name for name in sources if isinstance(name, str) and name in _SOURCES}
        result["sources"] = sorted(names)
    return result


def _metrics(record, *, skill=False):
    """表示できる項目だけに絞る。本文、エラーの詳細、照合用 ID は含めない。"""
    provider, model, effort = (record[key] for key in ("provider", "model", "effort"))
    duration, success = record["duration_seconds"], record["success"]
    if (provider not in ("claude", "codex") or not _MODEL_ID.fullmatch(model)
            or effort not in ("low", "medium", "high", "xhigh", "max") or type(success) is not bool
            or type(duration) not in (float, int) or not math.isfinite(duration) or duration < 0):
        raise ValueError
    metrics = dict(task=_task(record), provider=provider, model=model, effort=effort, duration_seconds=duration,
                   success=success, **_tokens(record))
    metrics.update({key: record[key] for key in STEPS if _number(record.get(key))})
    if isinstance(record.get("guide_reads"), list):
        metrics["guide_reads"] = [read for item in record["guide_reads"] if (read := _guide_read(item))]
    metrics.update(references(record.get("prompt_versions"), record.get("sources")))
    if _number(record.get("attempts")) and _number(record.get("timeouts")):
        metrics.update(attempts=record["attempts"], timeouts=record["timeouts"])
    if skill:
        if not re.fullmatch(r"[a-z0-9-]{1,64}", record["skill"]):
            raise ValueError
        metrics.update(task="skill", skill=record["skill"])
    elif record.get("skills"):
        metrics["main_tokens"] = _tokens(record["main_tokens"])
        metrics["skills"] = [_metrics(item, skill=True) for item in record["skills"]]
    return metrics


def _matching_records(runtime, channel, wanted):
    """指定した返信の明細だけを保持し、重複する記録が食い違うときは未取得とする。"""
    records = {}
    if not wanted:
        return records
    try:
        for row in _records(runtime):
            try:
                rid = row["reply_id"]
                if rid not in wanted:
                    continue
                metrics = _metrics(row) if row.get("channel", channel) == channel else None
                if records.setdefault(rid, metrics) != metrics:
                    records[rid] = None
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
    except OSError:
        return {}
    return records


def experiment_reports(runtime, channel, threads):
    """分析が成功した実験ごとに、報告の到着時刻と実際に使ったモデルを返す。"""
    if not threads:
        return {}
    try:
        posts = {rid: (thread, float(ts)) for thread, ts, rid in reply_records.posts(runtime, channel)
                 if rid and thread in threads and isinstance(ts, str) and _POST_TS.fullmatch(ts)}
    except sqlite3.Error:
        return {}
    records = _matching_records(runtime, channel, posts)
    reports = {}
    for rid, (thread, ts) in posts.items():
        record = records.get(rid)
        if record and record["task"] == "experiment" and record["success"]:
            reports[thread] = (ts, record["model"], record["effort"]) if thread not in reports else None
    return reports


def thread_records(runtime, channel, thread, before=None):
    """Slack に届いた順に10件ずつさかのぼる。欠けた明細を別の回答で埋めない。"""
    if not _POST_TS.fullmatch(thread) or (before is not None and not _POST_TS.fullmatch(before)):
        raise ValueError("Slack の投稿時刻を確認してください。")
    try:
        rows = reply_records.posts(runtime, channel, thread)
        posts = [(ts, rid) for _, ts, rid in rows if isinstance(ts, str) and _POST_TS.fullmatch(ts)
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


def _add_run(groups, metrics, failure):
    stats = groups[metrics["task"], metrics.get("skill", ""), metrics["provider"], metrics["model"], metrics["effort"]]
    stats["runs"] += 1
    stats["seconds"] += metrics["duration_seconds"]
    if not metrics["success"]:
        stats[failure if failure in tuple(FAILURES) else "unknown"] += 1
    if "attempts" in metrics:
        stats["tracked"] += 1
        stats["attempts"] += metrics["attempts"]
        stats["timeouts"] += metrics["timeouts"]
    if metrics["total_tokens"] is not None:
        stats["measured"] += 1
        stats.update({key: metrics[key] for key in TOKENS})
    for key in STEPS:
        if key in metrics:
            stats[key] += metrics[key]
            stats[key + "_runs"] += 1
    return stats


def _add(groups, record, posted):
    metrics = _metrics(record)
    reply_id = record.get("reply_id")
    matched = reply_id in posted
    # 回答の合計から、モデルごとの集計にはそれぞれが使った分だけを計上する。
    if "skills" in metrics:
        metrics.update(metrics["main_tokens"])
        for item, run in zip(metrics["skills"], record["skills"]):
            _add_run(groups, item, run.get("failure"))
    stats = _add_run(groups, metrics, record.get("failure"))
    if matched:
        posted.remove(reply_id)
    else:
        stats["unmatched"] += 1


def _lines(key, stats):
    task, skill, provider, model, effort = key
    n = stats["runs"]
    failed = sum(stats[k] for k in FAILURES) + stats["unknown"]
    label = TASKS.get(task, "対話")
    if skill:
        label += f" {skill}"
    yield f"{label} / {provider} / {model} / {effort}"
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
    for field, label in STEPS.items():
        if tracked := stats[field + "_runs"]:
            yield f"  {label} {stats[field]}回（記録 {tracked}/{n}件）"
    if task not in ("probe", "review", "skill"):
        yield f"  Slack 本文の投稿確認 {n - stats['unmatched']}/{n}件　照合なし {stats['unmatched']}件"


def report(runtime):
    groups = defaultdict(Counter)
    posted, notice = reply_records.posted_ids(runtime)
    skipped = 0
    seen = set()
    try:
        for row in _records(runtime):
            try:
                # 同一回答の同一行だけを除く。回答 ID のない古い記録は区別できない。
                if row.get("reply_id"):
                    key = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).digest()
                    if key in seen:
                        continue
                    seen.add(key)
                _add(groups, row, posted)
            except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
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
