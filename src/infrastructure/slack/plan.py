"""両 CLI の手順を Slack 標準のプランに変換する。"""

import logging

from slack_sdk import WebClient

from ..storage import threadstate

log = logging.getLogger(__name__)


class PlanReporter:
    REMAINING = "残りの手順"

    def __init__(self, client: WebClient, channel: str, thread_ts: str, key: str, *, saved: dict | None = None) -> None:
        self.client = client
        self.channel = channel
        self.thread_ts = thread_ts
        self.key = key
        if saved is None:
            saved = threadstate.get(key).get("plan", {})
        # 手順の ID → {"subject": 手順名, "status": pending・in_progress・completed}（登録順）
        self.tasks = saved.get("tasks", {})
        self._session = saved.get("session")
        self._ts = saved.get("ts")
        self._title = saved.get("title")

    def start(self) -> None:
        if self._title != self.REMAINING:
            self._show("進捗")

    def on_event(self, event: dict) -> None:
        """CLI の段取りイベントで、スレッドのメッセージを書き換える。"""
        session = event.get("session_id")
        if session and session != self._session:
            # セッションが変わると、手順の ID は振り直される
            if self._session:
                self._forget()
            self._session = session
        if event.get("type") == "progress" and "tasks" in event:
            tasks = event["tasks"]
            if tasks != self.tasks:
                self.tasks = tasks
                self._show()
            return
        changed = False
        for change in event.get("task_changes", ()):
            if self._apply(change):
                changed = True
        if changed:
            self._show()

    def finish(self, approval: bool = False, *, failed: bool = False) -> None:
        if failed and not approval:
            # 手順は再開時に使えるように残す。
            self._show("中断")
        else:
            self._show("承認待ち" if approval else self.REMAINING)

    def _apply(self, change):
        task_id = change["id"]
        if change.get("create"):
            if self.tasks and not _unfinished(self.tasks):
                self._forget()
            self.tasks[task_id] = {"subject": change["subject"], "status": "pending"}
        elif task_id not in self.tasks:
            return False
        elif change.get("status") == "deleted":
            del self.tasks[task_id]
        else:
            self.tasks[task_id].update({k: change[k] for k in ("subject", "status") if k in change})
        return True

    def _forget(self):
        """いまの段取りから離れる。前のメッセージは、そのまま記録として残す。"""
        self.tasks, self._ts, self._title = {}, None, None
        self._save()

    def _show(self, title=None):
        if not _unfinished(self.tasks):
            if self._ts:
                try:
                    self.client.chat_delete(channel=self.channel, ts=self._ts)
                except Exception as error:
                    log.warning("could not delete plan (%s)", type(error).__name__)
            if self.tasks or self._ts:
                self.tasks, self._ts, self._title = {}, None, None
                self._save()
            return
        if title and self._title == title and self._ts:
            return
        self._title = title or "進捗"
        blocks = _blocks(self.tasks, self._title)
        try:
            if self._ts:
                self.client.chat_update(channel=self.channel, ts=self._ts, text=self._title, blocks=blocks)
            else:
                self._ts = self.client.chat_postMessage(channel=self.channel, thread_ts=self.thread_ts, text=self._title, blocks=blocks)["ts"]
        except Exception as error:
            code = getattr(error, "response", {}).get("error")
            if code == "message_not_found":
                self._ts = None
            self._title = None
            log.warning("could not display Slack plan (%s)", code or type(error).__name__)
        self._save()

    def _save(self):
        try:
            threadstate.update(
                self.key,
                plan={
                    "ts": self._ts, "title": self._title, "session": self._session,
                    "tasks": self.tasks,
                },
            )
        except OSError:
            log.exception("failed to save the plan")


def _unfinished(tasks):
    return any(task["status"] != "completed" for task in tasks.values())


def _blocks(tasks, title):
    # 通常投稿の task_card は進行中・完了・失敗だけを受け付ける。未着手の手順は標準の補足欄に置く。
    cards, pending = [], []
    for key, task in tasks.items():
        subject = task["subject"] or "作業"
        status = task["status"]
        if status == "completed" or (status == "in_progress" and title in ("進捗", "中断")):
            display = "complete" if status == "completed" else "error" if title == "中断" else "in_progress"
            cards.append({"task_id": str(key), "title": subject, "status": display})
        else:
            pending.append(subject)
    blocks = [{"type": "plan", "title": title, "tasks": cards[i:i + 50]} for i in range(0, len(cards), 50)]
    if pending:
        text = ("予定" if cards else title) + "　" + "、".join(pending)
        blocks.append({"type": "context", "elements": [{"type": "plain_text", "text": text[:2000]}]})
    return blocks
