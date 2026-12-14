"""Codex Exec のフック。Bash のガードを共有し、段取りの状態を実行元に返す。"""

import json
import re
import shlex
import sys
from pathlib import Path

from ..storage import approvals
from . import guard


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


def dispatch(event: dict, thread: str, guard_file: Path | None, journal: Path, memory_file: Path | None = None) -> dict | None:
    tool = event["tool_name"]
    args = event["tool_input"]
    if tool == "update_plan":
        _plan(journal, args["plan"])
    elif tool == "Bash":
        command = args["command"]
        if re.match(r"^agent-plan[ \t]", command.strip()):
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


def main() -> None:
    # Codex は一般的なフックの異常終了では続行する。判定を得られなければ exit 2 で止める。
    try:
        thread, rules, journal, memory = sys.argv[1:]
        response = dispatch(json.load(sys.stdin), thread, Path(rules) if rules else None, Path(journal),
                            Path(memory) if memory else None)
    except Exception:
        print("Slack assistant のフックで操作を確認できなかった。", file=sys.stderr)
        sys.exit(2)
    if response:
        print(json.dumps(response, ensure_ascii=False))


if __name__ == "__main__":
    main()
