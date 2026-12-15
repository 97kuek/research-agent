"""Claude Code と Codex Exec の PreToolUse。承認と記録は assistant に渡す。"""

import json
import os
import sys
from pathlib import Path

from research_agent.infrastructure.cli.guard import dispatch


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
