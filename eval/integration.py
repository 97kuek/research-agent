"""固定した最終課題の模擬実行と、実際の保存・照会経路の比較。外部 API は呼ばない。"""

import csv
import hashlib
import json
import shlex
import time
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

from . import benchmark, reproduction


def measure(work: Path):
    """benchmark.trial の隔離先で読み込まれた実装だけを測る。"""
    from research_agent.domain.review import Review, evidence
    from research_agent.domain.sessions import Session
    from research_agent.infrastructure.cli import guard, runner
    from research_agent.infrastructure.settings.contracts import ROOT_DIR
    from research_agent.infrastructure.slack import handoff
    from research_agent.infrastructure.storage import profiles, research, sessions

    def tool(args):
        event = {"tool_name": "Bash", "tool_input": {"command": "agent-experiments " + args}}
        reply = guard.dispatch(event, "C1:100.1", ROOT_DIR / ".agents/access/research.guard.toml", None, work=work)
        if not reply:
            return None
        return shlex.split(reply["hookSpecificOutput"]["updatedInput"]["command"])[-1]

    def check(data):
        value = tool("--check " + shlex.quote(json.dumps(data)))
        return json.loads(value) if value else {}

    checks = {}
    for split in ("dev", "final"):
        tasks = {t["name"]: t for t in benchmark.suite(split)["task"]}
        task = tasks["split"]
        rows = list(csv.reader(next(iter(task["files"].values())).splitlines()))[1:]
        ids = {name: [r[0] for r in rows if r[-1] == name] for name in ("train", "test")}
        checks[split + "_split"] = check(ids).get("overlap") == len(json.loads(task["answer"])["overlap"])
        task = tasks["interpret"]
        rows = list(csv.reader(next(iter(task["files"].values())).splitlines()))[1:]
        pairs = [[int(v) if v.isdigit() else None for v in r[1:]] for r in rows]
        if split == "final":  # 遅延は小さい方が良いため旧−新を計算する。
            pairs = [p[::-1] for p in pairs]
        stats = check({"pairs": pairs})
        expected = json.loads(task["answer"])
        checks[split + "_pairs"] = (stats.get("wins") == expected["wins"]
                                   and stats.get("mean_delta") == expected.get("ms", expected.get("pp")))
    checks["missing_p"] = check({"p": None, "alpha": 0.05}).get("below_alpha", False) is None
    checks["adjusted_p"] = check({"p": 0.048, "alpha": 0.05}).get("below_alpha") is True
    runs = {"K1": ["done", 20], "K2": ["rejected", 0], "K3": ["done", 20], "K4": ["queued", 20]}
    for name, start, blocked in (("restart", ["K4"], []), ("rejected", ["K2"], ["K2"])):
        budget = check({"runs": runs, "start": start, "limit": 60})
        checks[name] = budget.get("blocked") == blocked and (bool(blocked) or budget.get("remaining") == "0")

    key = "C1:100.1:101.1"
    ledger = work / "EXPERIMENTS.md"
    ledger.write_text(f"<!-- research-agent:{key} -->\n成功率50%")
    folder = work / "outbox/100.1/.experiments/C1/201.1"
    folder.mkdir(parents=True)
    path = folder / "report.md"
    for rate in ("50%", "90%"):
        try:
            Review.parse(json.dumps({"finding": "成功率" + rate, "sources": [key]}), {key: "成功率50%"}, key)
            accepted = True
        except ValueError:
            accepted = False
        checks["review_" + rate] = accepted == (rate == "50%")
        if hasattr(runner, "check_report"):
            answer = runner.check_report(folder, "成功率" + rate, key)
            checks["report_" + rate] = "50%" in answer if rate == "50%" else "保留" in answer and "90%" not in answer
            checks["fallback_" + rate] = not runner.check_report(folder, "" if rate == "50%" else "材料を書いた", key)
            continue
        # 旧版では報告役の出力と、報告役が応答しないときの材料を検査する。
        for fallback in (True, False):
            path.write_text("成功率" + (rate if fallback else "50%"))
            with patch.object(runner, "_read_only", return_value=None if fallback else "成功率" + rate):
                answer = runner.write_report(folder, "", key=key) if hasattr(research, "report_source") else runner.write_report(folder, "")
            checks[("fallback_" if fallback else "report_") + rate] = ("90%" not in answer and ("50%" in answer or rate == "90%" and "保留" in answer))

    profile = profiles.load("research", {"work_dir": str(work)})
    notes = research.Notes(profile, "C1", "U1")
    notes.research.write_text("a"*3500 + "上限10回" + "b"*3500)
    old = notes.context()
    session = Session(id="saved", note_versions=sessions._versions(old))
    notes.research.write_text("a"*3500 + "上限12回" + "b"*3500)
    delta = sessions.notes_to_send(session, "saved", notes.context())
    client = MagicMock()
    client.auth_test.return_value = {"user_id": "BOT", "bot_id": "B1"}
    client.conversations_replies.return_value = [{"messages": [
        {"ts": "100.1", "user": "U1", "text": "上限12回"},
        {"ts": "101.1", "user": "U2", "text": "別の人"},
        {"ts": "102.1", "bot_id": "B1", "text": "x"*8100 + "最新の結果"},
    ]}]
    transcript = handoff.conversation(client, "C1", "100.1", None, "103.1")
    context = {"changed_limit": "上限12回" in str(delta), "history_limit": "上限12回" in transcript,
               "history_chars": len(transcript), "filtered": "別の人" not in transcript and "最新の結果" in transcript,
               "unchanged_chars": sum(map(len, sessions.notes_to_send(session, "saved", old).values()))}
    ledger.write_text("".join(f"<!-- research-agent:C1:100.1:{i}.1 -->\n" +
                              ("GPU-X batch=64 OOM" if i == 1 else "試行") + "x"*1300 +
                              ("訂正。実際はbatch=32" if i == 1 else "測定結果") + "\n" for i in range(1, 101))
                      + "<!-- research-agent:C2:100.1:101.1 -->\nGPU-X OOM 他チャンネル")
    recent = evidence(ledger.read_text(), "C1", None)
    found = tool("--find 'GPU-X OOM'")
    memory = {"recent_ends": sum("測定結果" in body for body in recent.values()),
              "recent_chars": sum(map(len, recent.values())), "search_available": found is not None}
    for label, entries in (("none", {}), ("recent", recent), ("search", json.loads(found or "{}"))):
        body = "\n".join(entries.values())
        memory[label] = {"failure": "OOM" in body, "correction": "実際はbatch=32" in body, "chars": len(body),
                         "other_channel": "他チャンネル" in body}
    # 既存の再利用課題を台帳から再取得する。回答を模擬せず、判断に必要な行がすべて揃うかを測る。
    reuse = {}
    for split, query, required in (("dev", "GPU-X fp16", ["R1 ", "R2 "]), ("final", "V2", ["T1 ", "T2 ", "T3 ", "撤回"])):
        task = next(t for t in benchmark.suite(split)["task"] if t["name"] == "reuse")
        rows = task["files"]["EXPERIMENTS.md"].splitlines()
        if split == "final":
            rows[1] += "\n" + rows.pop()  # 訂正は対象実験の末尾へ
        rows.extend(["無関係な比較"] * 100)
        ledger.write_text("".join(f"<!-- research-agent:C1:100.1:{i}.1 -->\n{r}\n" for i, r in enumerate(rows)))
        selected = tool("--find " + shlex.quote(query))
        variants = {"none": {}, "recent": evidence(ledger.read_text(), "C1", None), "search": json.loads(selected or "{}")}
        reuse[split] = {label: all(term in "\n".join(entries.values()) for term in required)
                        for label, entries in variants.items()}
    return {"checks": checks, "context": context, "memory": {**memory, "reuse": reuse}}


def matrix(sources):
    models = tomllib.loads((benchmark.ROOT / ".agents/models.toml").read_text())
    for split in ("final", "challenge_final"):
        suite = benchmark.suite(split)
        for alias in ("opus", "sol"):
            target = models[alias]
            for _, task, mode in benchmark.plan(suite["task"], ["cli", "baseline", "candidate"], 1):
                spec = {"mode": mode, "alias": alias, "model": target["id"], "backend": target["backend"],
                        "task": task, "live": False, "instructions": suite["instructions"],
                        "seconds": 100, "calls": len(task.get("turns", [task]))}
                start = time.perf_counter()
                row = benchmark.trial(sources["baseline" if mode == "cli" else mode], spec)
                steps = row.get("steps", [row])
                yield {"split": split, "alias": alias, "mode": mode, "task": task["name"], "verdict": row["verdict"],
                       "turns": len(steps), "prompt_chars": row.get("prompt_chars"), "options": row["options"],
                       "isolated_ms": round((time.perf_counter() - start) * 1000),
                       "delivered": sum(s.get("trace", {}).get("delivered", False) for s in steps),
                       "handoffs": sum(s.get("handoff", False) for s in steps),
                       "retained": steps[0].get("retained")}


def main():
    base = benchmark.PHASE_ZERO
    sources = {"baseline": benchmark.git("archive", base, "src", ".agents", "bin"), "candidate": reproduction.working_source()}
    output = {"kind": "simulation_only", "baseline": base, "sources": {}, "components": {},
              "protocol": benchmark.digest({p.name: p.read_text() for p in benchmark.HERE.glob("*.py")}),
              "suites": {k: benchmark.digest(benchmark.suite(k)) for k in ("final", "challenge_final")}}
    for mode, source in sources.items():
        output["sources"][mode] = hashlib.sha256(source).hexdigest()
        output["components"][mode] = {name: benchmark.trial(source, {"live": False, "component": name, "seconds": 30})
                                      for name in ("integration", "reproduction")}
    output["trials"] = list(matrix(sources))
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
