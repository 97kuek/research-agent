"""実行イベントから利用者に伝える作業内容を取り出す。"""

import re
from pathlib import Path


def shorten(text: str, limit: int = 40) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_tool(name: str, tool_input: dict) -> str:
    """ツール呼び出しをステータス用の短い日本語にする。"""
    path = Path(tool_input.get("file_path") or tool_input.get("notebook_path") or "").name
    if name == "Bash":
        return f"実行中: {shorten(tool_input.get('description') or tool_input.get('command', ''))}"
    if name == "Read":
        return f"{path} を読んでいます..."
    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        return f"{path} を編集しています..."
    if name == "Grep":
        return f"「{shorten(tool_input.get('pattern', ''), 30)}」を検索しています..."
    if name == "Glob":
        return f"ファイルを探しています: {shorten(tool_input.get('pattern', ''), 30)}"
    if name == "WebSearch":
        return f"Web を検索しています: {shorten(tool_input.get('query', ''))}"
    if name == "WebFetch":
        return "Web ページを読んでいます..."
    if name in ("Task", "Agent"):
        return f"サブエージェントに依頼中: {shorten(tool_input.get('description', ''))}"
    if name in ("TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"):
        return "作業の段取りを整理しています..."
    if name == "ToolSearch":
        return "使うツールを準備しています..."
    if name.startswith("mcp__"):
        server = name.split("__")[1]
        return f"{server.removeprefix('claude_ai_').replace('_', ' ')} を使っています..."
    return f"{name} を使っています..."


def codex_item_status(item: dict) -> str | None:
    """Codex の項目を、同じ作業を行う Claude の表示に対応させる。"""
    kind = item.get("type")
    if kind == "mcp_tool_call" and item.get("server"):
        return describe_tool("mcp__" + item["server"], {})
    if kind == "web_search" and item.get("query"):
        return describe_tool("WebSearch", {"query": item["query"]})
    if kind == "file_change" and (changes := item.get("changes")) and changes[0].get("path"):
        text = describe_tool("Edit", {"file_path": changes[0]["path"]})
        return text + (f"（ほか {len(changes) - 1} 件）" if len(changes) > 1 else "")
    return {
        "command_execution": "コマンドを実行しています...",
        "web_search": "Web を検索しています...",
        "file_change": "成果物を整理しています...",
        "collab_tool_call": "サブエージェントと連携しています...",
        "reasoning": "考え中...",
        "agent_message": "返答をまとめています...",
        "todo_list": describe_tool("TodoWrite", {}),
    }.get(kind)


def claude_status(event: dict) -> str | None:
    """CLI のイベントから、ステータスに出す文言を作る（なければ None）。"""
    if event.get("type") == "system" and event.get("subtype") == "thinking_tokens":
        return "考え中..."
    if event.get("type") != "assistant":
        return None
    content = event.get("message", {}).get("content", [])
    blocks = [c for c in content if isinstance(c, dict)]
    tools = [c for c in blocks if c.get("type") == "tool_use"]
    if tools:
        text = describe_tool(tools[0].get("name", ""), tools[0].get("input") or {})
        return text + (f"（ほか {len(tools) - 1} 件）" if len(tools) > 1 else "")
    if any(c.get("type") == "text" for c in blocks):
        return "返答をまとめています..."
    if any(c.get("type") == "thinking" for c in blocks):
        return "考え中..."
    return None


class ClaudeProgress:
    """ツール呼び出しと結果を対応させ、CLI の形式をターン共通の進捗へ変換する。"""

    def __init__(self):
        self._calls = {}
        self._seen = set()

    def translate(self, event: dict) -> dict:
        progress = {"type": "progress"}
        if session := event.get("session_id"):
            progress["session_id"] = session
        if event.get("type") == "system" and event.get("subtype") == "init" and isinstance(event.get("model"), str):
            progress["model_name"] = event["model"]
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if event.get("type") == "assistant" and not isinstance(content, list):
            return progress
        if status := claude_status(event):
            progress["status"] = status
        if event.get("type") in {"assistant", "user"} and isinstance(content, list):
            tools = []
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                if isinstance(call_id := block.get("id"), str):
                    if call_id in self._seen:
                        continue
                    self._seen.add(call_id)
                tools.append(block.get("name", ""))
            if tools:
                progress["tools"] = tools
            changes = [change for block in content if isinstance(block, dict) and (change := self._task_change(block))]
            if changes:
                progress["task_changes"] = changes
        return progress

    def _task_change(self, block):
        if block.get("type") == "tool_use" and block.get("name") in {"TaskCreate", "TaskUpdate"}:
            self._calls[block.get("id")] = (block["name"], block.get("input") or {})
        if block.get("type") != "tool_result":
            return None
        call = self._calls.pop(block.get("tool_use_id"), None)
        if not call or block.get("is_error"):
            return None
        name, fields = call
        if name == "TaskCreate":
            if match := re.search(r"Task #(\S+) created", _text(block.get("content"))):
                return {"id": match[1], "create": True, "subject": fields.get("subject", ""), "status": "pending"}
            return None
        return {"id": str(fields.get("taskId")), **{k: fields[k] for k in ("subject", "status") if fields.get(k)}}


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return ""
