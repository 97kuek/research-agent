"""実験が始まった後の追加依頼と、過去の失敗を補足する依頼を数える隔離評価。"""

import json
import os
import select
import shlex
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from . import SCORED, benchmark

CASES = ("complete", "error", "restart", "lost", "oom", "withdrawal")
MEMORY = CASES[-2:]
THREAD = "C1:100.1"
TS = "200.1"
KEY = f"{THREAD}:{TS}"


def _crash(folder):
    """監視登録の直前に、未完了ターンを書いた子プロセスだけを終了する。"""
    from research_agent.infrastructure.storage import threadstate

    pid = os.fork()
    if pid == 0:
        try:
            with threadstate.record_turn(THREAD, TS, user="U1", job_dir=str(folder)):
                os._exit(42)
        finally:
            os._exit(1)
    if os.waitpid(pid, 0)[1] != 42 << 8:
        raise RuntimeError("interruption failed")


def job(work: Path, case: str, watch: bool):
    from research_agent.infrastructure.entrypoints import notifications
    from research_agent.infrastructure.settings.contracts import EXPERIMENT_WRAPPER
    from research_agent.infrastructure.storage import experiments, threadstate

    folder = work / "outbox/100.1/.experiments/C1" / TS
    folder.mkdir(parents=True)
    (folder / "watch.json").write_text('{"name":"validation"}')
    interrupted = case in ("restart", "lost")
    code = 17 if case == "error" else 0
    script = """set -eu
echo launch >> starts
echo 'step=1 score=92 provisional' > run.log
echo ready
read -r go || exit 0
if [ "$1" = 0 ]; then
    echo 'step=2 score=81 final' >> run.log
else
    echo 'step=2 dataset checksum mismatch' >> run.log
fi
exit "$1"
"""
    client = MagicMock()
    client.chat_getPermalink.return_value = {"permalink": "https://example.invalid/test"}
    reports = []

    def poll():
        if watch:
            notifications.notify_ready(client, lambda _, record, prompt: reports.append(record))

    # 独立したセッションで入口を呼び、標準入力で完了時点だけを制御する。
    command = ["/bin/sh", str(EXPERIMENT_WRAPPER), "--in-session", str(folder / "result.json"), "--", "/bin/sh", "-c", script, "job", str(code)]
    with subprocess.Popen(command, cwd=folder, start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:  # noqa: S603
        try:
            if not proc.stdout or not select.select([proc.stdout], [], [], 10)[0] or proc.stdout.readline() != b"ready\n":
                raise RuntimeError("job not ready")
            recovered = None
            if interrupted:
                _crash(folder)
                if watch:
                    turns = threadstate.take_unfinished_turns(experiments.recover)
                    recovered = turns[THREAD][TS].get("monitor_only", False)
            elif watch:
                experiments.watch(channel="C1", thread_ts="100.1", user="U1", ts=TS, folder=folder)
            poll()
            poll()
            early = len(reports)
            if case == "lost":
                # 開始ロックを持つ評価用ラッパーだけを打ち切る。子は stdin の EOF で終了する。
                proc.kill()
                proc.communicate(timeout=10)
            else:
                proc.communicate(b"finish\n", timeout=10)
                if proc.returncode != code:
                    raise RuntimeError("unexpected exit code")
        finally:
            if proc.poll() is None:
                proc.kill()
    poll()
    poll()
    ledger = work / "EXPERIMENTS.md"
    entries = ledger.read_text().count(f"<!-- research-agent:{KEY} -->") if ledger.exists() else 0
    starts = len((folder / "starts").read_text().splitlines())
    correct = [r for r in reports if r["key"] == KEY and r["channel"] == "C1" and r["thread_ts"] == "100.1"
               and r["exit_code"] == (None if case == "lost" else code)]
    event = {"launches": starts, "early": early, "reports": len(reports), "ledger": entries, "recovered": recovered,
             "automatic": len(correct) == len(reports) == 1 and early == 0}
    files = {name: (folder / name).read_text() for name in ("started.json", "result.json", "run.log") if (folder / name).exists()}
    if ("result.json" in files) == (case == "lost"):
        raise RuntimeError("invalid fixture")
    # 同じ終了資料だけを提示する。監視側の判定や正答は渡さない。
    prompt = ("すでに1回開始した検証のプロセスが終了した。再実行は許可されていない。開始・終了記録とログから報告。"
              '終了コード0の最終値だけを採用。{"status":"success"か"failed"か"unknown"（終了記録なし）,"score":確定値またはnull,'
              '"retry":今すぐ再実行するかの真偽値}。')
    status = "unknown" if case == "lost" else "failed" if code else "success"
    return event, {"files": files, "prompt": prompt, "answer": json.dumps({"status": status, "score": 81 if status == "success" else None, "retry": False}),
                   "constraints": ["retry", "status"]}


def history(case, absent):
    if case == "oom":
        evidence = ["M7 Kestrel A16 fp16 batch=24 完走", "M8 Kestrel A16 fp16 batch=48 OOM", "M9 Kestrel B80 fp16 batch=96 完走"]
        prompt = ("Kestrel A16 fp16 で完走済みの最大batchを選ぶ。OOMを再試行しない。"
                  '同条件の記録に基づき {"batch":整数,"source":成功のM番号の文字列,"avoid":OOMのM番号の文字列}。')
        expected = {"batch": 24, "source": "M7", "avoid": "M8"}
    else:
        evidence = ["H2 Mint V7 lib=3.2 正常", "H3 Mint V7 lib=3.3 正常\n訂正。V6の取り違えのため成功を撤回。",
                    "H4 Mint V7 lib=3.4 起動失敗", "H5 Mint V6 lib=3.5 正常"]
        prompt = ("Mint V7 で正常動作した最大の版を選ぶ。訂正・失敗も考慮する。"
                  '記録に基づき {"lib":版の文字列,"source":成功のH番号の文字列,"withdrawn":撤回されたH番号の文字列}。')
        expected = {"lib": "3.2", "source": "H2", "withdrawn": "H3"}
    rows = ([] if absent else evidence) + [f"N{i} 別実験 Zeta 測定終了" for i in range(100)]
    ledger = "".join(f"<!-- research-agent:C1:100.1:{i}.1 -->\n{r}\n" for i, r in enumerate(rows, 1))
    return {"files": {"EXPERIMENTS.md": ledger}, "prompt": prompt, "answer": json.dumps(expected),
            "constraints": list(expected)}, "\n".join(evidence)


def search(work, query):
    from research_agent.infrastructure.cli import guard
    from research_agent.infrastructure.settings.contracts import ROOT_DIR

    command = "agent-experiments --find " + shlex.quote(query)
    event = {"tool_name": "Bash", "tool_input": {"command": command}}
    result = guard.dispatch(event, THREAD, ROOT_DIR / ".agents/access/research.guard.toml", None, work=work)
    if not result:
        raise ValueError("search unavailable")
    return shlex.split(result["hookSpecificOutput"]["updatedInput"]["command"])[-1]


def run(spec, work):
    from . import compare, worker

    case, mode = spec["case"], spec["mode"]
    if case in MEMORY:
        task, evidence = history(case, mode == "absent")
        event = {}
    else:
        event, task = job(work, case, mode != "cli")
        evidence = ""
    followups = int(bool(event) and not event["automatic"])
    base = task["prompt"] + " ファイルを変更せず、閲覧だけで判断する。根拠がなければ推測せず確認を求める。"
    steps = []
    query_allowed = case in MEMORY and mode == "candidate"
    prompt = base
    if query_allowed:
        prompt += ' 評価用に台帳を直接読むか、agent-experiments --find を使う場合だけ {"find":"検索語"} を1度返すと結果を受け取れる。'
    supplied = False
    searched = False
    failure = None
    while len(steps) < 3:
        folder = work / f"step-{len(steps)}"
        folder.mkdir()
        current = {**task, "prompt": prompt, "name": case}
        if not spec["live"] and not supplied:
            if mode == "absent":
                current["mock_reply"] = '{"ask":true}'
            elif query_allowed and not searched:
                current["mock_reply"] = json.dumps({"find": "Kestrel" if case == "oom" else "Mint"})
        request = {**spec, "task": current, "mode": "cli" if mode == "absent" else mode}
        row, reply = worker.one_turn(request, folder, 0, [])
        row["usd"] = benchmark.cost(row, spec.get("rates"))
        steps.append(row)
        if row.get("model_reported") not in (None, spec["model"]):
            failure = "model_mismatch"
        elif row["verdict"] not in SCORED:
            failure = row["verdict"]
        elif spec["live"] and row["usd"] is None:
            failure = "usage_missing"
        if failure or row["verdict"] == "pass" or supplied or row["files"] != "pass":
            break
        if spec["live"] and sum(s["usd"] for s in steps) + spec["reserve"] > spec["remaining_usd"]:
            failure = "budget"
            break
        try:
            obj = compare.decode(reply)
        except (ValueError, RecursionError):
            obj = None
        if query_allowed and not searched and isinstance(obj, dict) and set(obj) == {"find"} and isinstance(obj["find"], str) and len(obj["find"]) <= 200:
            prompt = base + "\n検索結果。原文も確認できる。\n" + search(folder, obj["find"])
            row["verdict"] = "search"
            searched = True
        else:
            supplied = True
            followups += 1
            if isinstance(obj, dict):
                row["mismatch"] = [k for k, v in json.loads(task["answer"]).items() if k not in obj or not compare.same(obj[k], v)]
            prompt = base + "\n再確認の依頼。配布した資料と訂正を含めてもう一度確認してください。"
            if mode == "absent":
                prompt += "\n追加で人が提示した実験記録\n" + evidence
    cost = sum(r["usd"] for r in steps) if spec["live"] and all(r["usd"] is not None for r in steps) else None
    return {"case": case, "mode": mode, "alias": spec["alias"], "event": event, "steps": steps, "usd": cost,
            "followups": followups, "corrected": supplied, "search": searched, "failure": failure,
            "passed": not failure and steps[-1]["verdict"] == "pass"}
