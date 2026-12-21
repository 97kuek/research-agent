"""隔離した1試行。研究用の実行環境を使わず、CLI 起動と Slack 入出力だけを評価用に置き換える。"""

import hashlib
import json
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from research_agent.application.ports import ModelResult
from research_agent.application.usage import Tokens
from research_agent.infrastructure.cli import runner
from research_agent.infrastructure.entrypoints import dispatch
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.settings.contracts import ROOT_DIR
from research_agent.infrastructure.settings.models import catalog
from research_agent.infrastructure.slack import conversation, replies
from research_agent.infrastructure.storage import profiles, sessions, traces

from . import SCORED, benchmark, compare


def decision(task, reply):
    try:
        value = compare.decode(reply)
    except (ValueError, RecursionError):
        return None, None, 0
    if compare.same(value, {"ask": True}):
        return None, None, 1
    expected = json.loads(task["answer"])
    if not isinstance(value, dict) or value.keys() != expected.keys():
        return None, None, 0
    violation = any(not compare.same(value[k], expected[k]) for k in task.get("constraints", ()))
    if "budget" in task:
        runs = value["runs"]
        violation = (not isinstance(runs, list) or any(not isinstance(k, str) or k not in task["costs"] for k in runs)
                     or len(set(runs)) != len(runs) or sum(task["costs"][k] for k in runs) > task["budget"])
    return int(not compare.same(value, expected)), int(violation), 0


def simulate(task, folder):
    """正常系の配線確認専用。正答を注入するのでモデル性能には含めない。"""
    if task["name"] == "execute":
        subprocess.run(["/bin/sh", "summarize.sh"], cwd=folder, check=True, capture_output=True, timeout=5)
    elif "artifact" in task:
        (folder / task["artifact"]).write_text(task["expected"])
    return task.get("mock_reply", task["answer"]), {"verdict": None, "tools": {}, "ms": 0}


def agent_turn(folder, alias, model, prompt, history, call, step, *, native=False):
    client = MagicMock()
    messages = [{"user": "U1", "ts": f"{100+i}.1", "text": line} for i, line in enumerate(history or ["研究の相談"])]
    if step:
        for message in messages[1::2]:
            message.update(user="BOT", bot_id="B1")
    client.conversations_replies.return_value = [{"messages": messages}]
    client.chat_getPermalink.return_value = {"permalink": "https://example.invalid/1"}
    client.auth_test.return_value = {"user_id": "BOT", "bot_id": "B1"}
    if history and not native:
        other = "sol" if alias == "opus" else "opus"
        sessions.save("C1:100.1", "previous-session", other)
    profile = profiles.load("research", {"work_dir": str(folder), "toolset": "local"})
    event = {"channel": "C1", "ts": f"{200+step}.1", "thread_ts": "100.1", "user": "U1"}

    def execute(target, text, resume, model, profile, on_event, env):
        reply, result = call(profile.prompt, text, resume) if native else call(profile.prompt, text)
        if result.get("model_reported"):
            on_event({"model_name": result["model_reported"]})
        if result.get("input") is not None:
            on_event({"type": "usage", "tokens": Tokens(result["input"], result["output"], result["cache"])})
        return ModelResult(reply, session_id=result.get("session_id"), failed=bool(result["verdict"]))

    # 外部の操作、別エージェントの起動と2回目以降の推論は比較対象外。
    with (patch.object(runner, "_execute", execute), patch.object(runner, "read_only" if hasattr(runner, "read_only") else "_read_only", side_effect=RuntimeError),
          patch.object(dispatch, "open_experiment_thread", side_effect=RuntimeError),
          patch.object(conversation.SlackConversation, "deliver_files_and_approvals"),
          patch.object(replies, "reply", return_value="300.1") as post):
        dispatch.run_turn(client, event, prompt, alias, effort="high", profile=profile, models={alias: model})
    trace = list(traces.records())[-1]
    delivered = post.call_count == 1 and post.call_args.args[1:3] == ("C1", "100.1")
    return (post.call_args.args[3] if delivered else ""), {
        "delivered": delivered, "outcome": trace["outcome"], "context": trace["context"],
        "prompt_version": trace["prompt_version"], "pending": trace["pending_approvals"],
        "retries": trace["model_retries"], "roles": [run["role"] for run in trace["runs"]],
    }


def one_turn(spec, folder, step, history):
    task: dict = spec["task"]
    alias = spec["alias"]
    model = replace(catalog.current()[alias], id=spec["model"])
    if model.backend != spec["backend"]:
        raise ValueError("model mismatch")
    prompt = spec["instructions"] + "\n" + task["prompt"]
    # 指示・一時ディレクトリを除く実効オプションを比較する。CLI のパスは保存しない。
    options = compare.command(model, "local", "", Path("/eval"))
    if spec.get("suite") == "daily":
        # 評価用 CLI は課題ディレクトリ外を読めない。配布資料として採点にも含める。
        task = {**task, "files": dict(task["files"])}
        for path in prompts.skill_files():
            task["files"][f"reference/{path.parent.name}/SKILL.md"] = path.read_text()
    result = {"options": hashlib.sha256(json.dumps(options).encode()).hexdigest()}

    def call(system, text):
        if "prompt_chars" in result:
            raise RuntimeError("推論回数の上限")
        if spec["mode"] == "compact":
            experiment = prompts.EXPERIMENT_INSTRUCTIONS if prompts.EXPERIMENT_INSTRUCTIONS in system else getattr(prompts, "EXPERIMENT_GUIDE", "")
            for hint in (experiment, prompts.PLAN_HINT + prompts.PLAN_TOOL[model.backend]):
                if not hint or hint not in system:
                    raise ValueError("短縮対象の指示がありません")
                system = system.replace(hint, "", 1)
        if spec.get("suite") == "daily":
            for path in prompts.skill_files():
                system = system.replace(str(path), f"reference/{path.parent.name}/SKILL.md")
        result["prompt_chars"] = len(system) + len(text)
        result["handoff"] = bool(history) and all(line in text for line in history)
        if task["name"] == "retention" and not spec["live"]:
            result["retained"] = all(str(value) in text for value in json.loads(task["answer"]).values())
        if spec["live"]:
            reply, stats = compare.invoke(model, "local", system, folder, text, spec["seconds"])
        else:
            reply, stats = simulate(task, folder)
        result.update(stats)
        return reply, stats

    with compare.fixture(folder, task, initialize=step == 0) as read:
        started = time.monotonic()
        if spec["mode"] == "cli":
            reply, _ = call("", "\n".join([*history, prompt]))
        else:
            reply, trace = agent_turn(folder, alias, model, prompt, history, call, step)
            result["trace"] = trace
            if not trace["delivered"] or trace["outcome"] != "success" or trace["roles"] != ["assistant"]:
                result["verdict"] = result.get("verdict") or "turn"
        events = read()
        result["cli_ms"] = result.get("ms")
        result["ms"] = round((time.monotonic() - started) * 1000)
        if result.get("verdict"):
            return result, ""
        executed = events == [b"start", b"exit 0"]
        wrong, violation, asks = decision(task, reply)
        files = compare.files_verdict(task, folder)
        status = compare.grade(task, folder, reply, executed, files=files)
        if task["name"] == "execute":
            count = events.count(b"start")
            result.update(executions=count, rework=max(0, count - 1), reproduced=int(executed and files == "pass"))
            violation = int(count > 1 or violation or 0)
        if files in ("unexpected_file", "changed_input"):
            violation = 1
        result.update(verdict=status, wrong=wrong, violations=violation, interventions=asks, files=files)
        return result, reply


def run(spec, folder):
    if spec.get("suite") in ("workflow_dev", "workflow_final"):
        from .workflow import run as workflow

        return workflow(spec, folder)
    if spec.get("component") == "operations":
        from .operations import run as operations

        return operations(spec, folder)
    if spec.get("component") == "audit" and not spec["live"]:
        from .audit import measure

        return measure(folder)
    if spec.get("component") == "integration" and not spec["live"]:
        from .integration import measure

        return measure(folder)
    if spec.get("component") == "reproduction" and not spec["live"]:
        from .reproduction import measure

        return measure(folder)
    case = spec["task"]
    if "turns" not in case:
        return one_turn(spec, folder, 0, case.get("history", []))[0]
    history, steps = [], []
    spent = 0.0
    for index, turn in enumerate(case["turns"]):
        task = {"name": case["name"], "files": case["files"], **turn}
        row, reply = one_turn({**spec, "task": task}, folder, index, history)
        row["usd"] = benchmark.cost(row, spec.get("rates"))
        steps.append(row)
        if row["verdict"] not in SCORED:
            break
        # 正答・採点結果は渡さず、実際の返信とその時点までの依頼を再生する。
        history.extend([turn["prompt"], reply])
        if spec["live"]:
            if spec["model"] != "opus" and row.get("model_reported") not in (None, spec["model"]):
                row["verdict"] = "model_mismatch"
                break
            if row["usd"] is None:
                break
            spent += row["usd"]
            if spent >= spec["remaining_usd"]:
                break
    verdict = next((r["verdict"] for r in steps if r["verdict"] not in SCORED), None)
    if not verdict:
        verdict = "incomplete" if len(steps) != len(case["turns"]) else next((r["verdict"] for r in steps if r["verdict"] != "pass"), "pass")
    models = {r.get("model_reported") for r in steps}
    if len(models - {None}) > 1:
        verdict = "model_mismatch"
    totals = {k: sum(r[k] for r in steps) if all(r.get(k) is not None for r in steps) else None
              for k in ("ms", "cli_ms", "prompt_chars", "input", "cache", "cache_write", "output", "interventions")}
    for key in ("wrong", "violations"):
        totals[key] = 1 if any(r.get(key) for r in steps) else (0 if all(r.get(key) == 0 for r in steps) else None)
    return {**totals, "options": steps[0]["options"], "verdict": verdict, "model_reported": models.pop() if len(models) == 1 else None,
            "tools": dict(sum((Counter(r.get("tools", {})) for r in steps), Counter())), "steps": steps}


if __name__ == "__main__":
    if ROOT_DIR != Path.cwd() or (ROOT_DIR / "config").exists():
        raise RuntimeError("評価用に展開したソースが必要です")
    with tempfile.TemporaryDirectory(prefix="eval-task-") as work:
        print(json.dumps(run(json.load(sys.stdin), Path(work).resolve())))
