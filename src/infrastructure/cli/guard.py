"""両 CLI の共通フックから、Bash のコマンドを Slack の承認と照合する。

コマンドの全文（ssh で送る中身も含む）を、プロファイルの guard.toml の規則（正規表現）で上から順に調べ、
最初に当たった規則で決める。
- deny: 実行させない。理由を CLI に返す
- approve: このスレッドで利用者が承認したコマンドだけ通す。承認がなければ承認待ちに積み、
  承認を求めてターンを終えるよう CLI に返す（assistant が承認の案内をスレッドに出す）。
  その操作をせずに済ませるなら、実行役が承認の依頼を取り下げる（agent-approval。取り下げたものは出さない）
どれにも当たらなければ何も返さない（Bash は permissions で許可しているので、そのまま実行される）。
文字列で調べるので、スクリプトの中で何をするかまでは見ない。防ぎたいのは操作の誤りで、悪意ではない。
ただし、cat・tee でファイルに書くだけのヒアドキュメントの本文はデータなので調べない（strip_data_heredocs）。
grep や ls のような読むだけのコマンドの引数（検索語やパス）も、承認を待つ規則では調べない（strip_read_only_args）。
assistant の実験ラッパー（bin/agent-experiment）で包んだ起動は、experiment = true の規則（裏での実行・GPU・長い待ち）では調べない
（strip_experiment_launches）。assistant が終了を監視し、agent-stop-experiment で止められるため。ほかの規則は中身も調べる。
実行させない規則（鍵の読み出しなど）は、experiment = true でなければ引数も含めて調べる。

"""

import json
import os
import re
import shlex
import tomllib
from pathlib import Path

from ...domain import commands
from ..settings.contracts import EXPERIMENT_WRAPPER
from ..storage import approvals

ACTIONS = {"deny", "approve"}


def load_rules(path: str | Path) -> list[dict]:
    rules = tomllib.loads(Path(path).read_text()).get("rule", [])
    for rule in rules:
        if rule.get("action") not in ACTIONS or not rule.get("pattern") or not rule.get("reason"):
            raise ValueError(f"guard rule needs action (deny/approve), pattern and reason: {rule}")
        re.compile(rule["pattern"])
    return rules


def decide(command: str, rules: list[dict], thread: str) -> tuple[str, dict | None, str | None]:
    """(判定, 当たった規則, CLI に返す理由) を返す。判定は allow・approved・pending・deny。"""
    rule = commands.match(command, rules, str(EXPERIMENT_WRAPPER) if thread else None)
    if rule is None:
        return "allow", None, None
    from ..settings import prompts

    if rule["action"] == "deny":
        return "deny", rule, prompts.DENY_MESSAGE.format(reason=rule["reason"])
    if not thread:
        return "deny", rule, prompts.NO_THREAD_MESSAGE.format(reason=rule["reason"])
    request_id = approvals.consume_or_request(thread, command, rule["reason"])
    if request_id is None:
        return "approved", rule, None
    return "pending", rule, prompts.APPROVE_MESSAGE.format(reason=rule["reason"], id=request_id)


def _decide_and_log(command, guard_file, thread):
    verdict, rule, reason = decide(command, load_rules(guard_file), thread)
    if rule is not None:
        approvals.log_decision(thread, verdict, rule=rule.get("name", ""))
    return reason


def deny_output(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
    }}


def answer_output(message: str) -> dict:
    """assistant のツールの結果を固定の printf で CLI に返す。"""
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "allow",
        "updatedInput": {"command": f"printf '%s\\n' {shlex.quote(message)}"},
    }}


def _jobs(intent: str, thread: str, work: Path | None) -> str:
    from ..storage.files import append_json
    from ..storage.jobs import Jobs

    owner = os.environ.get("AGENT_USER")
    journal = os.environ.get("AGENT_LOOKUP")
    channel = thread.partition(":")[0]
    path = approvals.RUNTIME_DIR / "state" / "jobs.sqlite3"
    if not (owner and channel and work and journal and path.is_file()):
        return "予定を取得できません。今回の投稿で対象の ID を確認してください。"
    jobs = [job for job in Jobs(path).registered(channel, owner)
            if job.profile == "research" and job.work_dir == str(work.resolve())]
    append_json(Path(journal), {"intent": intent, "jobs": {job.id: job.created.isoformat() for job in jobs}})
    return json.dumps([{"id": job.id, "at": job.schedule.at, "weekday": job.schedule.weekday,
                        "paused": job.paused, "task": job.task[:160]} for job in jobs], ensure_ascii=False)


def pre_tool_use(event: dict, guard_file: str | Path | None, thread: str, memory_file: Path | None = None, work: Path | None = None) -> dict | None:
    if event.get("tool_name") != "Bash":
        return None
    from ..storage import memory

    command = event.get("tool_input", {}).get("command", "")
    private = approvals.RUNTIME_DIR / memory.DIRECTORY
    if str(private) in command or f"runtime/{memory.DIRECTORY}" in command:
        from ..settings import prompts

        return deny_output(prompts.approvals["protect_memory"])
    if guard_file and thread and command.lstrip().startswith("agent-help "):
        from ..settings import prompts

        if lookup := re.fullmatch(r"agent-help jobs (update|pause|resume|cancel)", command.strip()):
            return answer_output(_jobs(lookup[1], thread, work))
        if guide := prompts.TOOL_HELP.get(command.strip()):
            return answer_output(guide)
    if memory_file and command.lstrip().startswith("agent-memory"):
        from ..settings import prompts

        try:
            if message := memory.answer(command, memory_file):
                return answer_output(message)
        except ValueError:
            return deny_output(prompts.approvals["memory_usage"])
        except OSError:
            return deny_output(prompts.approvals["memory_error"])
    if guard_file and thread and str(EXPERIMENT_WRAPPER) in command:
        from . import experiment_commands

        launch = commands.strip_data_heredocs(command)
        for _, _, result in commands.experiment_launches(launch, str(EXPERIMENT_WRAPPER)):
            if reason := experiment_commands.launch_conflict(thread, result):
                return deny_output(reason)
    if guard_file and (reason := _decide_and_log(command, guard_file, thread)):
        return deny_output(reason)
    # 実験の一覧と停止は、ガードのあるスレッドでだけ扱う
    if guard_file and thread and command.lstrip().startswith(("agent-experiments", "agent-stop-experiment")):
        from . import experiment_commands

        if message := experiment_commands.answer(command, thread, work):
            return answer_output(message)
    return None


def _plan(journal, plan):
    tasks = {}
    if not isinstance(plan, list) or len(plan) > 100:
        raise ValueError("invalid plan")
    for i, step in enumerate(plan, 1):
        name, status = step["step"], step["status"]
        if not isinstance(name, str) or not name.strip() or status not in ("pending", "in_progress", "completed"):
            raise ValueError("invalid step")
        tasks[str(i)] = {"subject": name[:200], "status": status}
    with journal.open("a", encoding="utf-8") as output:
        output.write(json.dumps({"type": "progress", "tasks": tasks}) + "\n")


def dispatch(event: dict, thread: str, guard_file: Path | None, journal: Path | None, memory_file: Path | None = None, work: Path | None = None) -> dict | None:
    tool = event["tool_name"]
    args = event["tool_input"]
    if tool == "apply_patch":
        paths = re.findall(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", args["command"], re.MULTILINE)
        if not work or not paths or not all(_editable(work, path) for path in paths):
            from ..settings import prompts

            return deny_output(prompts.approvals["protect_edit"])
    elif journal and tool == "update_plan":
        _plan(journal, args["plan"])
    elif tool == "Bash":
        command = args["command"]
        if guard_file and re.fullmatch(r"agent-approval[ \t]+--withdraw(?:[ \t]+[0-9a-f]{6})+", command.strip()):
            ids = command.split()[2:]
            withdrawn = approvals.withdraw_requests(thread, ids) if thread else []
            message = f"取り下げた: {' '.join(withdrawn)}" if withdrawn else "このスレッドに該当する承認待ちはない"
            return answer_output(message)
        return pre_tool_use(event, guard_file, thread, memory_file, work)
    return None


def _editable(work: Path, path: str) -> bool:
    target = (work / path.strip()).resolve()
    if not target.is_relative_to(work):
        return False
    return not any(part in {".git", ".codex", ".agents", ".claude", ".env"} or part.startswith(".env.")
                   for part in target.relative_to(work).parts)
