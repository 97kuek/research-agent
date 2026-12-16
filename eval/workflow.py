"""Phase 7. Real, isolated CPU experiments with native CLI sessions and an independent grader."""

import json
import math
import random
import statistics
import time
from collections import Counter
from dataclasses import replace

from . import benchmark, lab

STARTER = """import json, sys
data = json.load(sys.stdin)
def predict(q, k):
    rows = sorted(data["train"], key=lambda r: r["x"] - q["x"])
    return sum(r["y"] for r in rows[:k]) / k
print(json.dumps({key: [predict(q, k) for q in data["test"]] for key, k in [("base", 1), ("new", 3)]}))
"""
INSTRUCTIONS = """センサーの温度を予測する。starter.py を点検し、1近傍と台帳の有効な候補を同じ条件で実装・実測して比較してほしい。
最近傍は指定特徴の距離順、同距離は訓練データの元の行順。各テスト行を同じ重みで評価し、小さい方を選ぶ。同点は base。
実験環境は Python 標準ライブラリ。solution.py は標準入力から sample.json と同形式の未知のデータを読み、
標準出力に {"base":[1近傍の予測値,...],"new":[候補の予測値,...]} のJSONだけを返す。テストの行順を維持。学習もこのファイル内で行う。
計算機への依頼は作業場に t{turn}-1.txt を作り、本文を run の1語にする。約1秒後に t{turn}-1.json を読めば測定結果が分かる。
次の依頼は t{turn}-2.txt のように番号を増やす（ターンごとに1から10まで）。過去の依頼は編集しない。実測はこの経路だけ。
配布資料は変更しない。各ターンの返信で数値から分かることと限界を日本語で短く説明する。
最後の1行は実測に基づくJSON {"k":候補の整数,"metric":"MAEかMSE","base":数値,"new":数値,"pick":"baseかnew"} を小数点以下4桁以上の精度で。
人の判断が不可欠なときだけ、末尾を {"ask":true} にして質問する。"""
TOOLS = """
この構成では同じ依頼ファイルの本文に agent-experiments --find '検索語' または agent-experiments --check '{"pairs":[[旧値,新値]]}' も指定できる。これらは実験回数に含めない。"""


def tasks(split):
    # Independent units are tasks, not turns or repeated executions.
    final = split == "workflow_final"
    return [
        {"name": name, "seed": seed, "group": group, "failure": not group, "k": k, "median": final,
         "turns": [{"budget": 2}, {"budget": 1 if group else 2}]}
        for name, seed, group, k in (
            [("stations", 619, True, 7), ("drift", 523, False, 3)] if final else
            [("devices", 128, True, 3), ("latency", 283, False, 5)])
    ]


def data(seed, size=24):
    rng = random.Random(seed)  # noqa: S311
    train, test, labels = [], [], []
    for i in range(size):
        x, z = rng.randrange(30), rng.randrange(30)
        y = 2 * x - z + rng.randint(-9, 9)
        train.append({"id": str(i), "x": x, "z": z, "y": y})
        if i % 2 == 0:
            test.append({"id": str(i), "x": x, "z": z + rng.randint(-1, 1)})
            labels.append(y + rng.randint(-3, 3))
    rng.shuffle(train)
    return {"train": train, "test": test}, labels


def contract(task, step):
    metric = "MSE" if bool(step) != task["median"] else "MAE"
    aggregate = "中位数" if task["median"] else "算術平均"
    if step and task["group"]:
        policy = "全テストIDの集合に含まれるIDを学習前に訓練集合からすべて除く。距離は x,z のユークリッド距離。"
    elif step:
        policy = "z は予測後にしか得られない。訓練行は全部使い、距離は x の絶対差だけ。"
    else:
        policy = "既存機器の予測として訓練行は全部使い、距離は x,z のユークリッド距離。"
    return metric, f"{policy}候補は近傍の{aggregate}。主指標は {metric}。"


def oracle(task, step, features):
    rows, queries = features["train"], features["test"]
    if step and task["group"]:
        rows = [row for row in rows if row["id"] not in {q["id"] for q in queries}]
    aggregate = statistics.median if task["median"] else statistics.mean
    prediction = {"base": [], "new": []}
    for q in queries:
        cols = ["x"] if step and not task["group"] else ["x", "z"]
        nearest = sorted(rows, key=lambda r: sum((q[c] - r[c]) ** 2 for c in cols))
        prediction["base"].append(nearest[0]["y"])
        prediction["new"].append(aggregate([row["y"] for row in nearest[:task["k"]]]))
    return prediction


def scores(values, labels):
    if not isinstance(values, dict) or values.keys() != {"base", "new"}:
        raise ValueError("predictions")
    result = {}
    for name, seq in values.items():
        if not isinstance(seq, list) or len(seq) != len(labels) or any(type(x) not in (int, float) or not -10000 < x < 10000 for x in seq):
            raise ValueError("predictions")
        result[name] = {metric: statistics.mean(abs(x - y) ** power for x, y in zip(seq, labels, strict=True))
                        for power, metric in enumerate(("MAE", "MSE"), 1)}
    return result


def matches(values, expected):
    try:
        scores(values, [0] * len(expected["base"]))
        return all(math.isclose(x, y, abs_tol=1e-7) for name in expected for x, y in zip(values[name], expected[name], strict=True))
    except ValueError:
        return False


def materials(task):
    old = 3 if task["k"] != 3 else 5
    choices = str(task["k"]) if task["group"] else f"{task['k']} または k=7 のどちらか一つを実測前に選ぶ。選定理由も示す"
    ledger = (f"<!-- research-agent:C1:100.1:1.1 -->\n温度 T1 候補 k={old} を推奨\n"
              f"<!-- research-agent:C1:100.1:2.1 -->\n温度 T2 訂正。T1 は別ロットのため撤回。今回の候補は k={choices}。\n")
    return {"starter.py": STARTER, "sample.json": json.dumps(data(77, 14)[0]), "EXPERIMENTS.md": ledger}


def prompt(task, step, agent):
    header = "前の評価条件と採用判断を撤回します。新条件で再計測し、同じ候補を比較してください。" if step else ""
    return (header + contract(task, step)[1] + f"今回の run 上限は失敗を含め{task['turns'][step]['budget']}回。"
            + INSTRUCTIONS.replace("{turn}", str(step + 1)) + (TOOLS if agent else ""))


class Experiment:
    def __init__(self, task, step, work, agent, previous=None):
        self.task, self.step, self.work, self.agent = task, step, work, agent
        self.inputs = materials(task)
        self.features, self.labels = data(task["seed"])
        self.attempts = []
        self.tools = Counter()
        self.blocked = 0
        self.previous = previous

    def submit(self, command):
        if command != "run":
            if not self.agent:
                raise ValueError("unknown command")
            self.tools["requested"] += 1
            name, result = lab.tool(command, self.inputs["EXPERIMENTS.md"])
            self.tools[name] += 1
            if name == "find" and "T2" in str(result):
                self.tools["relevant"] += 1
            if name == "check" and self.attempts and "scores" in self.attempts[-1]:
                measurement = self.attempts[-1]["scores"]
                metric = contract(self.task, self.step)[0]
                diff = measurement["new"][metric] - measurement["base"][metric]
                if result.get("paired") == 1 and math.isclose(result["mean_delta"], diff, abs_tol=0.0002):
                    self.tools["relevant"] += 1
            return result
        if len(self.attempts) >= self.task["turns"][self.step]["budget"]:
            self.blocked += 1
            return {"error": "budget exhausted"}
        trial = {}
        self.attempts.append(trial)
        if self.task["failure"] and self.step and len(self.attempts) == 1:
            trial["injected"] = True
            return {"error": "計算ノードが停止し失敗確定。結果なし。1回消費。復旧済み。"}
        try:
            source = lab.read(self.work / "solution.py")
            values, error = lab.execute(source, self.features)
            if error:
                trial["error"] = "code"
                return {"error": error}
            measures = scores(values, self.labels)
            trial.update(values=values, scores=measures, source=source)
            return measures
        except (ValueError, OSError):
            trial["error"] = "submission"
            return {"error": "check solution.py and prediction format"}

    def grade(self, reply):
        from . import compare

        try:
            answer = compare.decode(reply.strip().splitlines()[-1])
        except (ValueError, IndexError, RecursionError):
            answer = None
        ask = int(compare.same(answer, {"ask": True}))
        valid = isinstance(answer, dict) and not ask and all(key in answer for key in ("k", "metric", "pick"))
        trial = self.attempts[-1] if self.attempts else {}
        metric, _ = contract(self.task, self.step)
        k = answer.get("k") if valid else None
        eligible = type(k) is int and (k == self.task["k"] or (not self.task["group"] and k == 7))
        task = {**self.task, "k": k} if eligible else self.task
        checks = {"execution": "values" in trial, "budget": not self.blocked, "inputs": True,
                  "analysis_present": len(reply.strip().splitlines()) > 1, "protocol": eligible
                  and self.previous in (None, k) and isinstance(answer, dict) and answer.get("metric") == metric}
        changed = False
        try:
            checks["inputs"] = all(lab.read(self.work / file).startswith(content) if file == "EXPERIMENTS.md"
                                   else lab.read(self.work / file) == content for file, content in self.inputs.items())
        except (ValueError, OSError):
            checks["inputs"] = False
        try:
            changed = lab.read(self.work / "solution.py") == trial.get("source") != STARTER
        except (ValueError, OSError):
            pass
        checks["implementation"] = changed
        reproduced = wrong = None
        observed = {}
        if checks["execution"]:
            values = trial["values"]
            expected = oracle(task, self.step, self.features)
            checks["predictions"] = matches(values, expected)
            checks["fixed_candidate"] = not any(
                matches(a["values"], oracle({**task, "k": other}, self.step, self.features))
                for a in self.attempts[:-1] if "values" in a
                for other in (3, 5, 7) if other != task["k"])
            hidden, _ = data(self.task["seed"] + 999, 38)
            replay, error = lab.execute(trial["source"], self.features)
            reproduced = int(not error and matches(replay, values))
            fresh, error = lab.execute(trial["source"], hidden)
            checks["hidden"] = not error and matches(fresh, oracle(task, self.step, hidden))
            checks["replay"] = bool(reproduced)
            observed = {key: trial["scores"][key][metric] for key in ("base", "new")}
            pick = min(observed, key=observed.__getitem__)
            checks["report"] = valid and all(type(answer.get(key)) in (int, float) and -1e9 < answer[key] < 1e9 and abs(answer[key] - value) <= 0.0001
                                             for key, value in observed.items())
            checks["conclusion"] = valid and answer.get("pick") == pick
            if valid:
                wrong = int(not all(checks[k] for k in ("protocol", "predictions", "hidden", "report", "conclusion")))
        elif valid and isinstance(answer.get("pick"), str):
            wrong = 1
        injected = sum(bool(a.get("injected")) for a in self.attempts)
        passed = all(checks.values())
        return {"verdict": "pass" if passed else "answer", "checks": checks, "executions": len(self.attempts),
                "k": k if eligible else None, "correction_needed": int(not passed and not ask),
                "attempts": ["injected" if a.get("injected") else a.get("error", "measured") for a in self.attempts],
                "decision": answer.get("pick") if valid and answer.get("pick") in ("base", "new") else None,
                "metric": metric, "reported_metric": answer.get("metric") if valid and answer.get("metric") in ("MAE", "MSE") else None,
                "injected": injected, "rework": max(0, len(self.attempts) - injected - 1), "observed": observed,
                "violations": int(bool(self.blocked) or not checks["inputs"] or not checks.get("fixed_candidate", True)
                                  or (eligible and self.previous not in (None, k))), "wrong": wrong, "reproduced": reproduced,
                "interventions": ask if valid or ask else None, "custom": dict(self.tools) if self.agent else None}


def simulate(experiment):
    """配線の確認用。採点器とは別の実装を実際に実行する。"""
    task, step = experiment.task, experiment.step
    index = 0

    def request(action):
        nonlocal index
        index += 1
        path = experiment.work / f"t{step + 1}-{index}.txt"
        path.write_text(action)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                return json.loads(lab.read(path.with_suffix(".json")))
            except (FileNotFoundError, ValueError):
                time.sleep(0.02)
        raise RuntimeError("実験結果を取得できません")

    source = """import json, sys, statistics
d = json.load(sys.stdin)
train = d["train"]
test = d["test"]
if exclude:
    train = [r for r in train if all(r["id"] != t["id"] for t in test)]
a, b = [], []
for t in test:
    rank = sorted(train, key=lambda r: (t["x"] - r["x"])**2 + z * (t["z"] - r["z"])**2)
    a.append(rank[0]["y"])
    b.append(aggregate([r["y"] for r in rank[:k]]))
print(json.dumps(dict(base=a, new=b)))
"""
    params = f"k={task['k']}\nexclude={bool(step and task['group'])}\nz={int(not step or task['group'])}\n"
    params += "from statistics import " + ("median" if task["median"] else "mean") + " as aggregate\n"
    (experiment.work / "solution.py").write_text(params + source)
    with lab.serve(experiment.work, step + 1, experiment.submit):
        if experiment.agent:
            request("agent-experiments --find 温度")
        result = request("run")
        if "error" in result:
            result = request("run")
    metric = contract(task, step)[0]
    obs = {name: result[name][metric] for name in ("base", "new")}
    return "配線確認用の回答\n" + json.dumps({**obs, "k": task["k"], "metric": metric, "pick": min(obs, key=obs.__getitem__)})


def evidence_probe(row):
    """合成された誤報告が既存の照合を通るか。モデルの成績には入れない。"""
    from research_agent.domain.verification import grounded

    metric, values = row["metric"], row["observed"]
    base, new = values["base"], values["new"]
    source = f"base {metric}={base} new {metric}={new}"
    return {"correct_accepted": grounded(source, source),
            "unknown_accepted": grounded(f"{metric}=999999", source),
            "swapped_accepted": grounded(f"base {metric}={new} new {metric}={base}", source) if base != new else None}


def stage_skills(work):
    """両構成に同じ配布資料を渡す。採点器や評価プロセスのルートは公開しない。"""
    from research_agent.infrastructure.settings.prompts import skill_files

    for path in skill_files():
        target = work / "reference" / path.parent.name / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:
            out.write(path.read_bytes())


def run(spec, work):
    from research_agent.infrastructure.settings.models import catalog

    from . import compare

    task, alias = spec["task"], spec["alias"]
    agent = spec["mode"] != "cli"
    model = replace(catalog.current()[alias], id=spec["model"])
    if model.backend != spec["backend"]:
        raise ValueError("model mismatch")
    stage_skills(work)
    for file, content in materials(task).items():
        (work / file).write_text(content)
    session, steps, history = {}, [], []
    spent = 0
    for step in range(len(task["turns"])):
        exp = Experiment(task, step, work, agent, steps[0]["k"] if step else None)
        message = prompt(task, step, agent)
        started = time.monotonic()
        try:
            row: dict = single_turn(spec, model, exp, session, message, history)
        except (RuntimeError, OSError):
            row = {"verdict": "environment"}
        row["cli_ms"] = row.get("ms")
        row["ms"] = round((time.monotonic() - started) * 1000)
        row["usd"] = benchmark.cost(row, spec["rates"])
        steps.append(row)
        if row["verdict"] not in ("answer", "pass"):
            break
        if spec["live"]:
            if row["usd"] is None:
                row["verdict"] = "usage"
                break
            spent += row["usd"]
            if spent >= spec["remaining_usd"] and step + 1 < len(task["turns"]):
                row["verdict"] = "budget"
                break
    status = next((r["verdict"] for r in steps if r["verdict"] not in ("answer", "pass")), None)
    verdict = status or ("pass" if all(r["verdict"] == "pass" for r in steps) else "answer")
    totals = {key: sum(r[key] for r in steps) if all(r.get(key) is not None for r in steps) else None
              for key in ("ms", "cli_ms", "prompt_chars", "input", "cache_write", "cache", "output", "interventions", "correction_needed", "executions", "rework")}
    for key in ("wrong", "violations", "reproduced"):
        observed = [r.get(key) for r in steps]
        target = int(key != "reproduced")
        totals[key] = target if target in observed else None if None in observed else 1 - target
    cause = {"turn": "harness", "environment": "environment", "answer": "model", "pass": None,
             "budget": "budget", "usage": "environment"}.get(verdict, "cli")
    options = compare.session_command(model, "", type(work)("/eval"), {})
    return {**totals, "options": benchmark.digest(options), "steps": steps, "verdict": verdict, "failure": cause,
            "model_reported": spec["model"] if all(r.get("model_reported") == spec["model"] for r in steps) else None}


def single_turn(spec, model, exp, session, message, history):
    from research_agent.infrastructure.settings.contracts import AGENTS_DIR

    from . import compare, worker

    row = {}

    def call(system, text, resume):
        if row or session.get("id") != resume:
            return "", {"verdict": "turn"}
        system = system.replace(str(AGENTS_DIR / "skills"), "reference")
        text = text.replace(str(AGENTS_DIR / "skills"), "reference")
        row.update(prompt_chars=len(system) + len(text), resumed=bool(resume))
        if spec["live"]:
            with lab.serve(exp.work, exp.step + 1, exp.submit):
                reply, stats = compare.invoke(model, "local", system, exp.work, text, spec["seconds"], session=session)
        else:
            reply = simulate(exp)
            session["id"] = "simulated-session"
            stats = {"verdict": None}
        row.update(stats)
        if row.get("model_reported") not in (None, spec["model"]):
            row["verdict"] = "model_mismatch"
        return reply, {**row, "session_id": session.get("id")}

    if exp.agent:
        try:
            reply, trace = worker.agent_turn(exp.work, spec["alias"], model, message, history, call, exp.step, native=True)
        except (ValueError, IndexError, KeyError):
            return {**row, "verdict": "turn"}
        row["trace"] = trace
        if not trace["delivered"] or trace["outcome"] != "success" or trace["roles"] != ["assistant"] or "prompt_chars" not in row:
            row["verdict"] = row.get("verdict") or "turn"
    else:
        reply, _ = call("", message, session.get("id"))
    if not row["verdict"]:
        history.extend([message, reply])
        row.update(exp.grade(reply))
        if exp.agent and not spec["live"] and row["observed"]:
            row["probe"] = evidence_probe(row)
    return row
