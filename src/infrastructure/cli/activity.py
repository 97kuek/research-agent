"""Claude の実行イベントからタスクと使用ツールを取り出す。"""

import re


class ClaudeProgress:
    """ツール呼び出しと結果を対応させ、CLI の形式をターン共通の進捗へ変換する。"""

    def __init__(self):
        self._calls = {}
        self._seen = set()
        self.error = ""
        self.reset_at: int | None = None

    def translate(self, event: dict) -> dict:
        progress = {"type": "progress"}
        if event.get("type") == "assistant" and isinstance(event.get("error"), str):
            self.error = event["error"]
        if event.get("type") == "rate_limit_event":
            info = event.get("rate_limit_info")
            if isinstance(info, dict) and info.get("status") == "rejected":
                self.error = "rate_limit"
                stamp = info.get("resetsAt")
                if type(stamp) is int and 0 < stamp < 10_000_000_000:
                    self.reset_at = stamp
        if session := event.get("session_id"):
            progress["session_id"] = session
        if event.get("type") == "system" and event.get("subtype") == "init" and isinstance(event.get("model"), str):
            progress["model_name"] = event["model"]
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if event.get("type") == "assistant" and not isinstance(content, list):
            return progress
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
