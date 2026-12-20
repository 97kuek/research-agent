"""1 回のモデル実行で CLI が報告した使用量。入力・出力・キャッシュは互いに重ならない。"""

import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field

SLACK_TOOLS = frozenset({"slack_read_channel", "slack_read_thread", "slack_search_public", "slack_search_channels"})
TOOLS = frozenset({
    "Bash", "Read", "Grep", "Glob", "WebSearch", "WebFetch", "Edit", "MultiEdit", "Write", "NotebookEdit",
    "Task", "Agent", "TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "ToolSearch",
})


@dataclass(frozen=True)
class Tokens:
    input: int
    output: int
    cache: int


@dataclass
class RunUsage:
    model: str
    effort: str | None
    tokens: Tokens | None = None
    started: bool = False
    reported: bool = False
    tools: Counter[str] = field(default_factory=Counter)
    role: str = "assistant"
    duration_ms: int = 0
    failed: bool = False
    failure_kind: str | None = None

    def record_failure(self, error: Exception) -> None:
        self.failed = True
        if self.role == "reviewer" and not self.failure_kind and isinstance(error, (ValueError, TypeError)):
            self.failure_kind = "review"

    def observe(self, event: dict) -> None:
        self.started = True
        if name := event.get("model_name"):
            self.model = name
            self.reported = True
        for tool in event.get("tools", ()):
            if isinstance(tool, str):
                # 外部サーバー名や任意のツール名を記録に残さない。
                key = tool if tool in TOOLS else "other"
                if tool.startswith("mcp__"):
                    name = tool.rsplit("__", 1)[-1]
                    key = name if name in SLACK_TOOLS else "mcp"
                self.tools[key] += 1
        if event.get("type") == "model_failed":
            self.failure_kind = event.get("failure_kind")
            self.failed = True
        if event.get("type") == "report_failed":
            self.failed = True
        if event.get("type") == "usage":
            self.tokens = event["tokens"]


@contextmanager
def measure_run(model: str, role: str, effort: str | None = None, *, runs: list[RunUsage] | None = None):
    """開始から記録の検査までを1回として計測する。台帳が空で省いた振り返りは数えない。"""
    usage = RunUsage(model, effort, role=role)
    started = time.monotonic()
    try:
        yield usage
    except Exception as error:
        usage.record_failure(error)
        raise
    finally:
        usage.duration_ms = round((time.monotonic() - started) * 1000)
        if runs is not None and (role != "reviewer" or usage.started or usage.failed):
            runs.append(usage)
