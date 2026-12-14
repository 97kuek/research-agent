"""Claude のタスク更新と Codex の段取り一覧を、同じスレッドのメッセージに反映する。

Claude のタスクはセッションの中で続くので、段取りも 1 回の実行ではなくスレッドに持つ（threadstate.py の plan）。
- 手順が全部終わるまでは、ターンをまたいでも同じ段取りを更新する。新しい手順も同じ段取りに足す
- 手順が全部終わったら、メッセージを消す（終わった段取りは、スマホで読むときに邪魔になる）。そのあとに手順が登録されたら、新しいメッセージで次の段取りを始める
- 前のターンから表示が変わったら、メッセージをスレッドの末尾に出し直す（古い位置を書き換えても目に入らないので、前のメッセージは消す）
- ターンを終えるときは、何を待っているかを添える（承認、なくて手順が残っていれば返事）
- 通知対象の段取りが終わったら、assistant が通知を予約できるよう、段取りを始めた依頼を記録する
"""

import logging
from collections import Counter
from collections.abc import Callable

from slack_sdk import WebClient

from ..settings.config import PLAN_APPROVAL_MARK, PLAN_BAR, PLAN_BAR_MAX, PLAN_MARKS, PLAN_SHOWN_MAX, WAIT_APPROVAL, WAIT_REPLY
from ..settings.contracts import PLAN_MIN_STEPS
from ..storage import threadstate

log = logging.getLogger(__name__)

class PlanReporter:
    def __init__(self, client: WebClient, channel: str, thread_ts: str, key: str, on_post: Callable[[], None] | None = None,
                 requester: dict | None = None) -> None:
        self.client = client
        self.channel = channel
        self.thread_ts = thread_ts
        self.key = key
        # 段取りを投稿したあとに呼ぶ（投稿で消えるステータスを出し直す）
        self.on_post = on_post
        saved = threadstate.get(key).get("plan", {})
        # 手順の ID → {"subject": 手順名, "status": pending・in_progress・completed}（登録順）
        self.tasks = saved.get("tasks", {})
        self._requester = requester
        self._origin = saved.get("origin")
        self._completion = saved.get("completion")
        self._session = saved.get("session")
        self._ts = saved.get("ts")
        self._text = saved.get("text")
        # 前のターンの終わりの表示。ターンの終わりにこれと違っていれば、末尾に出し直す
        # （ターンの外の書き換え（refresh）では変えない）
        self._settled = saved.get("settled", self._text)
        self._placed = False  # このターンで、もう末尾に出した
        self._running = False
        self._approval = False
        self._wait = []  # 手順の下に添える、いま待っていること

    def start(self) -> None:
        """ターンの始まり。待っていることの表示を外す（終わるときに付け直す）。"""
        self._running = True
        self._wait = []
        self._show(move=False)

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
                # Codex の手順 ID は位置で変わる。同時に手順を削除した場合も、実際に増えた完了だけを数える。
                completed_step = _unfinished(self.tasks) and bool(_completed(tasks) - _completed(self.tasks))
                self.tasks = tasks
                self._changed(completed_step)
            return
        changed = completed_step = False
        for change in event.get("task_changes", ()):
            if self._apply(change):
                changed = True
                completed_step |= change.get("status") == "completed"
        if changed:
            self._changed(completed_step)

    def _changed(self, completed_step):
        if _unfinished(self.tasks):
            self._origin = self._origin or self._completion or self._requester
        elif completed_step and len(self.tasks) >= PLAN_MIN_STEPS:
            self._completion = self._origin or self._requester
        self._show()

    @property
    def completion(self) -> dict | None:
        """追加の手順もすべて終わっていれば、通知する依頼を返す。"""
        if not _unfinished(self.tasks):
            return self._completion
        return None

    def clear_completion(self) -> None:
        if self._completion:
            self._completion = None
            self._save()

    def finish(self, approval: bool = False) -> None:
        """ターンの終わり。いま待っていることを添える。前のターンから表示が変わっていたら、末尾に出し直す。"""
        self._running = False
        self._set_wait(approval)
        self._show(move=self._render() != self._settled)
        if self._ts:
            self._settled = self._text
            self._save()

    def refresh(self, approval: bool) -> None:
        """ターンの外で、待っていることだけを書き換える。末尾には出し直さない。"""
        self._set_wait(approval)
        self._show(move=False)

    def _set_wait(self, approval):
        self._approval = approval
        wait = []
        if approval:
            wait.append(WAIT_APPROVAL)
        if not wait and _unfinished(self.tasks):
            wait.append(WAIT_REPLY)
        self._wait = wait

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
        self.tasks, self._ts, self._text, self._settled, self._placed = {}, None, None, None, False
        self._origin = self._completion = None
        self._save()

    def _mark(self, status):
        if status == "in_progress" and not self._running:
            # ターンの外では何も動いていない。承認を待っている手順に印を付け、それ以外は戻す
            return PLAN_APPROVAL_MARK if self._approval else PLAN_MARKS["pending"]
        return PLAN_MARKS.get(status, PLAN_MARKS["pending"])

    def _render(self):
        lines = [f"*Steps*  {_bar(list(self.tasks.values()))}"] if self.tasks else []
        extra = max(0, len(self.tasks) - PLAN_SHOWN_MAX)
        folded = [task_id for task_id, task in self.tasks.items() if task["status"] == "completed"][:extra]
        if folded:
            lines.append(f"{PLAN_MARKS['completed']} ほか {len(folded)} 件")
        lines += [f"{self._mark(task['status'])} {task['subject']}" for task_id, task in self.tasks.items() if task_id not in folded]
        if self._wait:
            lines += ["", *self._wait]
        return "\n".join(lines)

    def _show(self, move=True):
        # 手順が全部終わったか、なくなったら、メッセージを消す
        if not _unfinished(self.tasks):
            if self._ts:
                self._delete(self._ts)
            if self.tasks or self._ts:
                self.tasks, self._ts, self._text, self._settled = {}, None, None, None
                self._origin = None
                self._save()
            return
        text = self._render()
        if text == self._text:
            return
        self._text = text
        try:
            self._send(text, move)
        except Exception:
            log.exception("failed to show the plan")
            # 消されたメッセージを書き換えようとしたときなど。次の変更で出し直す
            self._ts = None
        self._save()

    def _send(self, text, move):
        if self._ts and (self._placed or not move):
            self.client.chat_update(channel=self.channel, ts=self._ts, text=text)
            return
        if self._ts:
            self._delete(self._ts)
        self._ts = self.client.chat_postMessage(channel=self.channel, thread_ts=self.thread_ts, text=text)["ts"]
        self._placed = True
        if self.on_post:
            self.on_post()

    def _delete(self, ts):
        try:
            self.client.chat_delete(channel=self.channel, ts=ts)
        except Exception as e:
            log.warning("could not delete the old plan message: %s", e)

    def _save(self):
        try:
            threadstate.update(
                self.key,
                plan={
                    "ts": self._ts, "text": self._text, "settled": self._settled, "session": self._session,
                    "tasks": self.tasks, "origin": self._origin, "completion": self._completion,
                },
            )
        except OSError:
            log.exception("failed to save the plan")


def _unfinished(tasks):
    return any(task["status"] != "completed" for task in tasks.values())


def _completed(tasks):
    return Counter(task["subject"] for task in tasks.values() if task["status"] == "completed")


def _bar(tasks):
    """進み具合のバー。切り捨てで埋めるので、全部終わるまで満タンにはならない。"""
    width = min(len(tasks), PLAN_BAR_MAX)
    filled = sum(task["status"] == "completed" for task in tasks) * width // len(tasks)
    return PLAN_BAR[0] * filled + PLAN_BAR[1] * (width - filled)
