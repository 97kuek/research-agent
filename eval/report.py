"""同じ条件で実行できた試行だけを対にし、課題ごとの回帰と使用量を集計する。"""

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median

from .compare import MODES, SCORED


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    for path in parser.parse_args().files:
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        print(json.dumps(summarize(rows), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
