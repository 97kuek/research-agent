"""同じ条件で実行できた試行だけを対にし、課題ごとの回帰と使用量を集計する。"""

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median

from . import MODES, SCORED


def pairs(rows):
    if not rows or len({(row["model"], row["version"]) for row in rows}) != 1:
        raise ValueError("同じモデル・同じ課題セットの記録を指定してください")
    trials = {}
    excluded = Counter()
    for row in rows:
        if row["verdict"] not in SCORED:
            excluded[row["verdict"]] += 1
            continue
        key = row["task"], row["round"]
        trial = trials.setdefault(key, {})
        if row["mode"] in trial or row["mode"] not in MODES:
            raise ValueError("重複した試行または未知のツール構成です")
        trial[row["mode"]] = row
    matched = []
    for trial in trials.values():
        if len(trial) != 2:
            excluded["unpaired"] += 1
            continue
        a, b = (trial[mode] for mode in MODES)
        if a.get("model_reported") != b.get("model_reported"):
            excluded["model_changed"] += 2
            continue
        matched.append((a, b))
    if not matched:
        raise ValueError("比較できる試行がありません")
    return matched, dict(excluded)


def metrics(rows):
    passed = [row for row in rows if row["verdict"] == "pass"]
    calls = Counter()
    for row in rows:
        calls.update(row["tools"])
    tokens = {key: sum(row[key] for row in rows) if all(row[key] is not None for row in rows) else None
              for key in ("input", "cache", "output")}
    tokens["total"] = sum(value for value in tokens.values() if value is not None) if None not in tokens.values() else None
    return {
        "passed": len(passed), "trials": len(rows), "median_ms": median(row["ms"] for row in rows),
        "total_ms": sum(row["ms"] for row in rows), "tokens": tokens,
        "calls": calls.total(), "by_tool": dict(calls), "available": sorted({row["tools_available"] for row in rows if row.get("tools_available") is not None}),
    }


def summarize(rows):
    matched, excluded = pairs(rows)
    current = metrics([a for a, _ in matched])
    local = metrics([b for _, b in matched])
    regressed = [f"{a['task']}/{a['round']}" for a, b in matched if a["verdict"] == "pass" and b["verdict"] != "pass"]
    return {
        "model": rows[0]["model"], "version": rows[0]["version"], "excluded": excluded,
        "current": current, "local": local, "regressions": regressed,
        "faster_pairs": sum(b["ms"] < a["ms"] for a, b in matched),
        "tasks": {name: [sum(pair[i]["verdict"] == "pass" for pair in matched if pair[0]["task"] == name) for i in range(2)]
                  for name in sorted({a["task"] for a, _ in matched})},
    }


def read_trials(records):
    modes = records[0]["conditions"]["versions"]
    seen = set()
    for i in range(1, len(records), 2):
        key = records[i]["started"]
        number, task, mode = key
        if mode not in modes or tuple(key) in seen:
            raise ValueError("構成が不明か試行 ID が重複しています")
        seen.add(tuple(key))
        if i + 1 == len(records):
            yield {"task": task, "mode": mode, "round": number, "verdict": "unknown"}
            return
        row = records[i + 1]
        if row["id"] != key or key != [row["round"], row["task"], row["mode"]]:
            raise ValueError("試行 ID が一致しません")
        yield row


def research_metrics(rows):
    def count(key):
        values = [row[key] for row in rows if row.get(key) is not None]
        return {"count": sum(values) if values else None, "observed": len(values)}

    passed = sum(row["verdict"] == "pass" for row in rows)
    times = [row["ms"] for row in rows if row.get("ms") is not None]
    totals = {k: count(k) for k in ("wrong", "violations", "interventions", "rework", "reproduced", "prompt_chars",
                                     "input", "cache_write", "cache", "output", "usd")}
    result = {"trials": len(rows), "passed": passed, "success_rate": passed / len(rows) if rows else None,
            "verdicts": dict(Counter(row["verdict"] for row in rows)), "median_ms": median(times) if times else None,
            **totals,
            **{k + "_rate": totals[k]["count"] / totals[k]["observed"] if totals[k]["observed"] else None
               for k in ("wrong", "reproduced")}}
    if any("failure" in r for r in rows):
        steps = [step for row in rows for step in row.get("steps", [row])]
        checks = [step["checks"] for step in steps if "checks" in step]
        tools = [step["custom"] for step in steps if step.get("custom") is not None]
        result.update(
            executions=count("executions"), correction_needed=count("correction_needed"),
            failures=Counter(r["failure"] for r in rows if r.get("failure")),
            checks={k: {"observed": sum(k in c for c in checks), "failed": sum(c.get(k) is False for c in checks)}
                    for k in sorted({name for c in checks for name in c})},
            custom={"eligible_turns": len(tools), "used_turns": sum(bool(t.get("requested")) for t in tools),
                    "calls": dict(sum((Counter(t) for t in tools), Counter()))} if tools else None,
        )
    return result


def benchmark_summary(records):
    config = records[0]["conditions"]
    rows = list(read_trials(records))
    modes = list(config["versions"])
    groups = {}
    for row in rows:
        groups.setdefault((row["task"], row["round"]), {})[row["mode"]] = row
    summary = {"conditions": config, "kind": "live" if config["live"] else "simulation_only",
               "all_attempts": {mode: research_metrics([r for r in rows if r["mode"] == mode]) for mode in modes}}
    if config.get("calls", 1) > 1:
        summary["by_turn"] = {
            mode: [research_metrics([r["steps"][i] for r in rows if r["mode"] == mode and len(r.get("steps", [])) > i])
                   for i in range(config["calls"])] for mode in modes
        }
    comparisons = {}
    for index, left in enumerate(modes):
        for right in modes[index + 1:]:
            excluded = Counter()
            pairs = []
            unverified = 0
            for group in groups.values():
                if left not in group or right not in group:
                    excluded["unpaired"] += 1
                    continue
                a, b = group[left], group[right]
                if a["verdict"] not in SCORED or b["verdict"] not in SCORED:
                    excluded["failed"] += 1
                    continue
                if a.get("options") != b.get("options"):
                    excluded["options_changed"] += 1
                    continue
                x, y = a.get("model_reported"), b.get("model_reported")
                if x and y and x != y:
                    excluded["model_changed"] += 1
                    continue
                if not x or not y:
                    unverified += 1
                pairs.append((a, b))
            comparisons[left + "_vs_" + right] = {
                "pairs": len(pairs), "model_unverified": unverified, "excluded": dict(excluded),
                "verified_pairs": len(pairs) - unverified,
                "improvements": [a["id"][:2] for a, b in pairs if a["verdict"] != "pass" and b["verdict"] == "pass"],
                "regressions": [a["id"][:2] for a, b in pairs if a["verdict"] == "pass" and b["verdict"] != "pass"],
                left: research_metrics([a for a, _ in pairs]), right: research_metrics([b for _, b in pairs]),
            }
    return {**summary, "comparisons": comparisons}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    for path in parser.parse_args().files:
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        result = benchmark_summary(rows) if rows and "conditions" in rows[0] else summarize(rows)
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
