"""同じ合成課題を CLI 単体、基準コミット、任意の変更コミットで比較する。既定は無料の配線確認。"""

import argparse
import fcntl
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from .report import read_trials

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PHASE_ZERO = "9d6137a7a91af07e4b07ab217fd192d0ff949154"
BOOT = """import sys, runpy
sys.path[:0] = [sys.argv[1], sys.argv[2]]
runpy.run_module('eval.worker', run_name='__main__')
"""


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def suite(split):
    data = tomllib.loads((HERE / "tasks.toml").read_text())
    if split in ("challenge", "challenge_final"):
        data["task"] = tomllib.loads((HERE / "challenges.toml").read_text())[split]
    elif split != "regression":
        data["task"] = tomllib.loads((HERE / "research.toml").read_text())[split]
        log = "\n".join(f"{i}日目の予備測定を記録。条件変更はなし。" for i in range(200))
        for task in data["task"]:
            task["files"] = {name: text.replace("{log}", log) for name, text in task["files"].items()}
    data["instructions"] += ' 判断に必要な情報がなく人に確認する場合のみ {"ask":true} を返してください。'
    return data


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)  # noqa: S603,S607


def revision(ref):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def plan(tasks, modes, rounds):
    for number in range(1, rounds + 1):
        for i, task in enumerate(tasks):
            j = (number - 1 + i) % len(modes)
            for mode in modes[j:] + modes[:j]:
                yield number, task, mode


def cost(row, rates):
    counts = [row.get(key) for key in ("input", "cache_write", "cache", "output")]
    if not rates or any(type(v) is not int or v < 0 for v in counts) or counts[0] < counts[1]:
        return None
    counts[0] -= counts[1]  # RunUsage は新規入力にキャッシュ作成を含める
    return sum(n * rate for n, rate in zip(counts, rates, strict=True)) / 1_000_000


def environment(live):
    env = {"ALLOWED_USER_IDS": "U1", "LANG": "C.UTF-8", "PATH": os.defpath}
    if live:
        env.update({k: os.environ[k] for k in ("PATH", "HOME", "CLAUDE_CODE_OAUTH_TOKEN") if k in os.environ})
    return env


def trial(source, spec):
    # 各回で状態もソースも展開し直す。実運用の .env、個別設定、runtime は含めない。
    with tempfile.TemporaryDirectory(prefix="eval-source-") as temp:
        root = Path(temp).resolve()
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(root, filter="data")
        if not (root / "src/__init__.py").is_file() or (root / "config").exists():
            raise ValueError("対象コミットを評価用の作業場に展開できません")
        (root / "research_agent").symlink_to("src")
        env = environment(spec["live"])
        env.setdefault("HOME", temp)
        run = subprocess.run(  # noqa: S603
            [sys.executable, "-I", "-c", BOOT, str(root), str(ROOT)], cwd=root, env=env,
            input=json.dumps(spec), text=True, capture_output=True, timeout=spec["seconds"] * spec.get("calls", 1) + 20,
        )
        if run.returncode:
            # CLI の出力も例外本文もログに載せない。
            raise RuntimeError("評価プロセスが失敗しました")
        return json.loads(run.stdout)


def conditions(options, data, versions):
    model = tomllib.loads((ROOT / ".agents/models.toml").read_text())[options.alias]
    backend = model["backend"]
    if options.model_id:
        pattern = r"claude-opus-[0-9.-]+" if backend == "claude" else r"gpt-[0-9.]+-sol"
        if not re.fullmatch(pattern, options.model_id):
            raise SystemExit("モデル ID が評価対象と一致しません")
        model["id"] = options.model_id
    cli = None
    if options.live:
        binary = shutil.which(backend)
        if not binary:
            raise SystemExit("CLI が見つかりません")
        raw = subprocess.check_output([binary, "--version"], text=True, timeout=10)  # noqa: S603
        match = re.search(r"\d+\.\d+\.\d+", raw)
        if not match:
            raise SystemExit("CLI の版を取得できません")
        cli = match[0]
    return {
        "suite": options.split, "dataset": digest(data), "protocol": digest({name: (HERE / name).read_text()
            for name in ("__init__.py", "benchmark.py", "compare.py", "worker.py", "report.py")}),
        "versions": versions, "model": model["id"], "backend": backend, "alias": options.alias, "cli": cli,
        "effort": "high", "tools": "local", "live": options.live, "seconds": 100,
        "calls": max(len(t.get("turns", [t])) for t in data["task"]),
        "rounds": options.rounds, "rates": options.rates, "limit": options.limit, "max_usd": options.max_usd,
        "python": sys.version.split()[0],
    }


def append(log, record):
    print(json.dumps(record), file=log, flush=True)
    os.fsync(log.fileno())


def run(options, log):
    data = suite(options.split)
    base = revision(options.baseline)
    versions = {"cli": base, "baseline": base}
    if getattr(options, "compact", False):
        versions["compact"] = base
    if options.candidate:
        versions["candidate"] = revision(options.candidate)
    config = conditions(options, data, versions)
    modes = list(versions)
    log.seek(0)
    records = [json.loads(line) for line in log]
    if records and (records[0].get("conditions") != config or len(records) % 2 != 1):
        raise SystemExit("評価条件が異なるか、結果不明の試行があります。記録を確認してください")
    if not records:
        append(log, {"conditions": config, "created": datetime.now(UTC).isoformat()})
    results = list(read_trials(records)) if records else []
    if any(row["verdict"] == "model_mismatch" for row in results):
        raise SystemExit("モデルが異なる試行があります。評価条件を確認してください")
    done = {tuple(row["id"]) for row in results}
    sources = {ref: git("archive", ref, "src", ".agents", "bin") for ref in set(versions.values())}
    for number, task, mode in plan(data["task"], modes, options.rounds):
        key = (number, task["name"], mode)
        if key in done:
            continue
        if len(results) >= options.limit:
            break
        if options.live and (any(row["usd"] is None for row in results) or sum(row["usd"] for row in results) >= options.max_usd):
            raise SystemExit("費用不明または停止額に到達しました")
        spec = {**config, "mode": mode, "instructions": data["instructions"], "task": task}
        if options.live:
            spec["remaining_usd"] = options.max_usd - sum(row["usd"] for row in results)
        append(log, {"started": key, "at": datetime.now(UTC).isoformat()})
        stats = trial(sources[versions[mode]], spec)
        if options.live and stats.get("model_reported") and config["model"] != "opus" and stats["model_reported"] != config["model"]:
            stats["verdict"] = "model_mismatch"
        row = {"id": key, "task": task["name"], "mode": mode, "round": number, **stats, "usd": cost(stats, options.rates)}
        append(log, row)
        results.append(row)
        print(*key, row["verdict"], flush=True)
        if row["verdict"] == "model_mismatch":
            raise SystemExit("指定したモデルと CLI が報告したモデルが異なります")
        if row["verdict"] in {"quota", "auth", "network", "model", "config", "cli", "timeout"}:
            raise SystemExit("CLI 障害で停止しました。記録済みの試行は再実行しません")
    if not options.live:
        print("模擬応答による配線確認です。モデル性能の評価には使えません。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alias", choices=("opus", "sol"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline", default=PHASE_ZERO)
    parser.add_argument("--candidate")
    parser.add_argument("--model-id", help="別名を解決せず実モデルの版を固定する")
    parser.add_argument("--rounds", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--split", choices=("dev", "final", "regression", "challenge", "challenge_final"), default="dev")
    parser.add_argument("--compact", action="store_true", help="基準版の実験起動・進捗用の固定指示を省いた構成も比較")
    parser.add_argument("--limit", type=int, help="出力先ごとの累積試行数上限")
    parser.add_argument("--live", action="store_true", help="承認済みの実モデル評価を行う")
    parser.add_argument("--rates", type=float, nargs=4, metavar=("INPUT", "WRITE", "READ", "OUTPUT"), help="100万トークン当たりのUSD")
    parser.add_argument("--max-usd", type=float, help="次の試行を開始しない累積見積額")
    options = parser.parse_args()
    if options.live:
        if not options.limit or not options.max_usd or not options.rates or any(not math.isfinite(r) or r <= 0 for r in [*options.rates, options.max_usd]):
            parser.error("実行には --limit、--max-usd、--rates に正の値が必要です")
    elif options.rates or options.max_usd is not None:
        parser.error("模擬実行では費用を設定しません")
    if options.limit is None:
        options.limit = options.rounds * len(suite(options.split)["task"]) * (2 + int(bool(options.candidate)) + int(options.compact))
    if options.limit < 1:
        parser.error("--limit は正の値が必要です")
    options.output.parent.mkdir(parents=True, exist_ok=True)
    with options.output.open("a+", encoding="utf-8") as log:
        try:
            fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("同じ出力先で評価が進行中です")
        run(options, log)


if __name__ == "__main__":
    main()
