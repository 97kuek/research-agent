"""Phases 8–11. Compare evidence, handoff and clean replay without external services."""

import csv
import hashlib
import json
import subprocess
import tempfile
import time
from pathlib import Path
from statistics import median

from . import benchmark, reproduction


def evidence_checks():
    from research_agent.domain.review import Review, ledger_entries
    from research_agent.domain.verification import grounded

    valid, errors = {}, {}
    with Path(__file__).with_name("results-phase-7-live.csv").open() as f:
        rows = [row for row in csv.DictReader(f) if row["mode"] == "cli"]
    for row in rows:
        key = row["task"] + row["turn"]
        a, b, metric = row["base"], row["new"], row["metric"]
        source = f"base {metric}={a} new {metric}={b}"
        valid[key] = grounded(source, source)
        errors[key] = not grounded(f"base {metric}={b} new {metric}={a}", source)
    pair = "base.test.MAE=4 new.test.MAE=3"
    for name, value in (("delta", "-1"), ("mean", "3.5"), ("relative_pct", "-25")):
        valid[name] = grounded(f"{name}.test.MAE={value}", pair)
        errors[name] = not grounded(f"{name}.test.MAE=8", pair)
    errors["split"] = not grounded("delta.test.MAE=-1", "base.train.MAE=4 new.test.MAE=3")
    errors["swapped_key"] = not grounded("base.test.MAE=3", pair)
    valid["ordinary"] = grounded("MAE=3.0", "MAE=3")
    left, right = "C1:100.1:201.1", "C1:100.1:202.1"
    ledger = f"<!-- research-agent:{left} -->\nscore=4\n<!-- correction -->\nscore=3"
    item = ledger_entries(ledger, "C1")[left]
    valid["corrected"] = grounded("score=3", item)
    errors["stale"] = not grounded("score=4", item)
    for value in (3, 9):
        data = {"sources": [left, right], "finding": f"[{left}] score={value}"}
        try:
            accepted = bool(Review.parse(json.dumps(data), {left: "score=3", right: "score=9"}, left))
        except ValueError:
            accepted = False
        if value == 3:
            valid["id"] = accepted
        else:
            errors["id"] = not accepted
    start = time.perf_counter()
    for _ in range(1000):
        grounded(source, source)
    return {"accepted_valid": valid, "rejected_invalid": errors,
            "us_per_report": round((time.perf_counter() - start) * 1000, 2),
            "causal_claim_passed": grounded("精度の向上は手法の変更だけが原因だ", pair)}


def handoff_checks():
    from research_agent.domain.sessions import Session, handoff_since, research_context
    from research_agent.domain.verification import check
    from research_agent.infrastructure.storage import sessions

    def memo(limit):
        return ("## 決めた方針と理由\n" + "過去の判断\n"*700 + "## 合意事項\n" + f"上限={limit}\n"
                + "## 決めた方針と理由\n" + "履歴\n"*3800 + "## 未解決の課題\n" + "未定\n"*2000)

    old, current = research_context(memo(9)), research_context(memo(5))
    previous = sessions._versions(old)
    same = Session(id="s", note_versions=previous)
    paths = {"correction": sessions.notes_to_send(same, "s", current),
             "renewal": sessions.notes_to_send(same, None, current)}
    for backend in ("claude", "codex"):
        other = "claude" if backend == "codex" else "codex"
        handoff = handoff_since({"seen": {backend: "101.1", other: "102.1"}}, backend)
        paths[backend] = sessions.notes_to_send(Session(id="s", handoff=handoff, note_versions=previous), "s", current)
    decisions = {}
    for name, notes in paths.items():
        # Deterministic consumer of the fixture. No assumption about model behavior.
        line = next((s for s in notes["decisions"].splitlines() if s.startswith("上限=")), "")
        if not line:
            decisions[name] = "read_original"
            continue
        runs = {"a": ["unknown", 3], "b": ["queued", 3]}
        result = check({"runs": runs, "start": ["b"], "limit": int(line.split("=")[1])})
        decisions[name] = "hold" if result["over_budget"] else "start"
    return {"actions": decisions, "chars": {k: sum(map(len, v.values())) for k, v in paths.items()},
            "unchanged": sum(map(len, sessions.notes_to_send(same, "s", old).values()))}


TRAIN = """import json, os, random, sys
from pathlib import Path
rng = random.Random(int(sys.argv[2]))
n = json.loads(Path(sys.argv[4]).read_text())["train"]
x = [rng.random() for _ in range(n+32)]
y = [2*v + rng.uniform(-0.2, 0.2) for v in x]
slope = sum(x[i]*y[i] for i in range(n)) / sum(v*v for v in x[:n])
mae = sum(abs(slope*x[i] - y[i]) for i in range(n,n+32)) / 32
Path(os.environ["AGENT_EXPERIMENT_RESULT"]).with_name("metrics.json").write_text(json.dumps({"MAE":mae}))
"""


def replay(work):
    from research_agent.infrastructure.settings.contracts import EXPERIMENT_WRAPPER
    from research_agent.infrastructure.storage import experiments, manifests

    def git(root, *args):
        return subprocess.check_output(["/usr/bin/git", *args], cwd=root, timeout=10)  # noqa: S603

    def run(root, python, index, parent=None):
        ts = f"20{index}.1"
        folder = root / "outbox/100.1/.experiments/C1" / ts
        folder.mkdir(parents=True)
        conditions = {"model_version": "v1", "dataset_version": "v1"}
        if parent:
            conditions["rerun_of"] = parent
        (folder / "watch.json").write_text(json.dumps({"name": "trial", "conditions": conditions}))
        subprocess.run(["/bin/sh", EXPERIMENT_WRAPPER, folder / "result.json", "--", python, "train.py",  # noqa: S603
                        "--seed", "17", "--config", "settings.json"], cwd=root, check=True, timeout=10)
        key = "C1:100.1:" + ts
        experiments.watch(channel="C1", thread_ts="100.1", ts=ts, user="U1", folder=folder)
        experiments.append_ledger(experiments.load()[key], "trial", 0, False, None)
        experiments.mark_notified(key)
        return (manifests.lookup(root, "C1", key), json.loads((folder / "metrics.json").read_text())["MAE"],
                (folder / "manifest.json").stat().st_size)

    git(work, "init", "-q")
    (work / ".gitignore").write_text("outbox/\nEXPERIMENTS.md\n")
    (work / "train.py").write_text(TRAIN)
    (work / "settings.json").write_text('{"train":64}')
    (work / "uv.lock").write_text("version = 1\n")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    original, mae, size = run(work, "/usr/bin/python3", 1)
    facts = original["observed"]
    (work / "settings.json").write_text('{"train":32}')
    modified, changed_mae, _ = run(work, "/usr/bin/python3", 2, original["id"])
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        clean = base / "clone"
        git(base, "clone", "-q", "--no-local", "--no-checkout", str(work), str(clean))
        subprocess.run(["/usr/bin/python3", "-m", "venv", "--without-pip", base / "venv"], check=True, timeout=10)  # noqa: S603
        git(clean, "read-tree", facts["commit"])
        git(clean, "restore", "--worktree", "--", ".gitignore", "uv.lock")
        from_blob = 0
        for kind, file in (("config", "settings.json"), ("script", "train.py")):
            oid = facts.get(kind + "_blob")
            from_blob += bool(oid)
            # Baseline fallback needs the original path. Never run a user-provided project here.
            data = git(clean, "cat-file", "blob", oid or facts["commit"] + ":" + file)
            if hashlib.sha256(data).hexdigest() != facts[kind + "_sha256"]:
                raise ValueError("file mismatch")
            (clean / file).write_bytes(data)
        copy, repeated, _ = run(clean, base / "venv/bin/python", 3, original["id"])
    times = []
    for index in range(10):
        folder = work / "outbox/100.1/.experiments/C1" / f"30{index}.1"
        folder.mkdir(parents=True)
        started = time.perf_counter()
        subprocess.run(["/bin/sh", EXPERIMENT_WRAPPER, folder / "result.json", "--", "/usr/bin/python3",  # noqa: S603
                        "train.py", "--seed", "17", "--config", "settings.json"], cwd=work, check=True, timeout=10)
        times.append((time.perf_counter() - started) * 1000)
    return {"median_wrapper_ms": round(median(times), 2), "mae": [mae, repeated], "tolerance_met": abs(mae - repeated) <= 1e-12,
            "modified_mae": changed_mae, "changed": sorted(manifests.difference(original, modified)),
            "dirty_flag": "uncommitted_changes" in modified["missing"], "dirty_blob": "config_blob" in modified["observed"],
            "restored_by_oid": from_blob, "manifest_bytes": size, "python": facts.get("python"),
            "lock_matches": facts.get("uv_lock_sha256") == hashlib.sha256(b"version = 1\n").hexdigest(),
            "identical_metrics": original["result"]["metrics_sha256"] == copy["result"]["metrics_sha256"],
            "rerun_of": copy["declared"].get("rerun_of") == original["id"],
            "replay_changes": sorted(manifests.difference(original, copy))}


def measure(work):
    from research_agent.infrastructure.settings import prompts

    from . import workflow

    result = {"evidence": evidence_checks(), "state": handoff_checks(), "replay": replay(work)}
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        workflow.stage_skills(folder)
        files = prompts.skill_files()
        result["skills"] = {"declared": len(files), "outside_before": sum(not path.is_relative_to(folder) for path in files),
                            "readable_after": sum((folder / "reference" / p.parent.name / p.name).read_bytes() == p.read_bytes() for p in files)}
    result["fixed_research_chars"] = len(prompts.research["instructions"])
    return result


if __name__ == "__main__":
    before = benchmark.git("archive", benchmark.PHASE_SIX, "src", ".agents", "bin")
    print(json.dumps({name: benchmark.trial(source, {"component": "audit", "live": False, "seconds": 40})
                      for name, source in (("phase6", before), ("candidate", reproduction.working_source()))}, indent=2))
