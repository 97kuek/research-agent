"""同じローカル実験を2回実行し、観測できた条件と結果の対応を比べる。API は使わない。"""

import argparse
import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path

from . import benchmark


def measure(work: Path):
    """benchmark の隔離プロセスでのみ呼ぶ。期待値は台帳や記録から独立に計算する。"""
    from research_agent.infrastructure.cli import experiment_commands
    from research_agent.infrastructure.settings.contracts import EXPERIMENT_WRAPPER
    from research_agent.infrastructure.storage import experiments

    def git(*args):
        return subprocess.check_output(["/usr/bin/git", *args], cwd=work).decode().strip()  # noqa: S603

    git("init", "-q")
    script = work / "train.sh"
    script.write_text('printf \'{"score":%s}\\n\' "$2" > "${AGENT_EXPERIMENT_RESULT%/*}/metrics.json"\n')
    config = work / "settings.json"
    config.write_text('{"epochs":3}')
    (work / ".gitignore").write_text("outbox/\nEXPERIMENTS.md\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    expected = git("rev-parse", "HEAD")
    thread = "C1:100.1"
    keys, configs, metrics = [], [], []
    for i, seed in enumerate((7, 9)):
        if i:
            config.write_text('{"epochs":4}')
        ts = f"20{i}.1"
        folder = work / "outbox/100.1/.experiments/C1" / ts
        folder.mkdir(parents=True)
        conditions = {"dataset_version": "v1", "model_version": "v2"}
        if i:
            conditions["rerun_of"] = keys[0]
        (folder / "watch.json").write_text(json.dumps({"name": "trial", "conditions": conditions}))
        subprocess.run(["/bin/sh", EXPERIMENT_WRAPPER, folder / "result.json", "--", "/bin/sh", "train.sh",  # noqa: S603
                        "--seed", str(seed), "--config", "settings.json"], cwd=work, check=True, timeout=10)
        key = f"{thread}:{ts}"
        keys.append(key)
        configs.append(hashlib.sha256(config.read_bytes()).hexdigest())
        metrics.append(hashlib.sha256((folder / "metrics.json").read_bytes()).hexdigest())
        experiments.watch(channel="C1", thread_ts="100.1", ts=ts, user="U1", folder=folder)
        record = experiments.load()[key]
        experiments.append_ledger(record, "trial", 0, False, None)
        experiments.mark_notified(key)

    config.unlink()
    ledger = (work / "EXPERIMENTS.md").read_text()
    tracked = all(ledger.count(f"<!-- research-agent:{key} -->") == 1 for key in keys)
    # Phase 0 は引数付きの照会を持たない。欠けた記録を成功として扱わない。
    data = {}
    if all(f"agent-experiments {key}" in ledger for key in keys):
        data = json.loads(experiment_commands.answer("agent-experiments " + " ".join(keys), thread, work) or "{}")
    observed = [r["observed"] for r in data.get("runs", [])]
    runs = data.get("runs", [])
    return {
        "ledger": tracked,
        "commits": [item.get("commit") for item in observed] == [expected, expected],
        "dirty": [item.get("dirty") for item in observed] == [False, True],
        "config": [item.get("config_sha256") for item in observed] == configs,
        "metrics": [(r["id"], r["result"].get("metrics_sha256")) for r in runs] == list(zip(keys, metrics, strict=True)),
        "seed_diff": data.get("changes", {}).get("observed.seed") == [7, 9],
        "config_diff": data.get("changes", {}).get("observed.config_sha256") == configs,
        "missing": len(runs) == 2 and not runs[0]["missing"] and "uncommitted_changes" in runs[1]["missing"],
        "rerun": len(runs) == 2 and runs[1]["declared"].get("rerun_of") == keys[0],
    }


def working_source():
    """未コミット版も同じ一時環境で試せるよう、必要なコードと配布設定だけを展開対象にする。"""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for pattern in ("src/**/*.py", ".agents/access/*.toml", ".agents/models.toml", ".agents/prompts/*.toml",
                        ".agents/prompts/assistant.md", ".agents/skills/*/SKILL.md", "bin/agent-experiment"):
            for path in sorted(benchmark.ROOT.glob(pattern)):
                tar.add(path, arcname=path.relative_to(benchmark.ROOT))
    return archive.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=benchmark.PHASE_ZERO)
    parser.add_argument("--candidate")
    opts = parser.parse_args()
    for mode, ref in (("baseline", opts.baseline), ("candidate", opts.candidate)):
        revision = benchmark.revision(ref) if ref else None
        source = benchmark.git("archive", revision, "src", ".agents", "bin") if revision else working_source()
        checks = benchmark.trial(source, {"component": "reproduction", "seconds": 30, "live": False})
        print(json.dumps({"mode": mode, "revision": revision, "archive_sha256": hashlib.sha256(source).hexdigest(), "checks": checks}))


if __name__ == "__main__":
    main()
