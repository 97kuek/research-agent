"""Claude Code と Codex Exec の PreToolUse。承認と記録は assistant に渡す。"""

import json
import os
import re
import shlex
import sys
from pathlib import Path

from research_agent.infrastructure.cli import guard
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.storage import approvals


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
            return guard.deny_output(prompts.approvals["protect_edit"])
    elif journal and tool == "update_plan":
        _plan(journal, args["plan"])
    elif tool == "Bash":
        command = args["command"]
        if journal and re.match(r"^agent-plan[ \t]", command.strip()):
            _, argument = shlex.split(command)
            _plan(journal, json.loads(argument))
            return guard.answer_output("Slack の段取りを更新した。")
        if guard_file and re.fullmatch(r"agent-approval[ \t]+--withdraw(?:[ \t]+[0-9a-f]{6})+", command.strip()):
            ids = command.split()[2:]
            withdrawn = approvals.withdraw_requests(thread, ids) if thread else []
            message = f"取り下げた: {' '.join(withdrawn)}" if withdrawn else "このスレッドに該当する承認待ちはない"
            return guard.answer_output(message)
        return guard.pre_tool_use(event, guard_file, thread, memory_file)
    return None


def _editable(work: Path, path: str) -> bool:
    target = (work / path.strip()).resolve()
    if not target.is_relative_to(work):
        return False
    return not any(part in {".git", ".codex", ".agents", ".claude", ".env"} or part.startswith(".env.")
                   for part in target.relative_to(work).parts)


def main() -> None:
    # 両 CLI とも、フックが判定を返せない場合は終了コード 2 で止める。
    try:
        rules, memory, work, thread, journal = sys.argv[1:]
        event = json.load(sys.stdin)
        response = dispatch(event, thread or os.environ.get("AGENT_THREAD", ""), Path(rules) if rules else None,
                            Path(journal) if journal else None, Path(memory) if memory else None, Path(work))
    except Exception:
        print("Slack assistant のフックで操作を確認できなかった。", file=sys.stderr)
        sys.exit(2)
    if response:
        print(json.dumps(response, ensure_ascii=False))


if __name__ == "__main__":
    main()
