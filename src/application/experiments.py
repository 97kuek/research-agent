"""監視中の実験を EXPERIMENTS.md に保存し、終了した実験の報告を依頼する。"""

import logging
import re
from threading import Thread
from typing import Protocol

from ..domain.experiments import Status

log = logging.getLogger(__name__)


class ExperimentStore(Protocol):
    def pending(self) -> dict: ...
    def refresh(self, key: str, record: dict) -> dict: ...
    def append_ledger(self, record, name, code, stopped, link) -> None: ...
    def mark_notified(self, key: str) -> bool: ...


class Notifications:
    def __init__(self):
        # 通知後に状態の保存が失敗しても、次のポーリングで二重に投稿しない。
        self._posted = set()
        self._observed = {}
        self._running: dict[str, Thread] = {}

    def confirm(self, store: ExperimentStore, key: str) -> None:
        self._posted.add(key)
        if store.mark_notified(key):
            self._posted.discard(key)

    def notify_ready(self, store: ExperimentStore, permalink, report, redeliver, *, defer: set[str] | None = None, progress=None, on_status=None) -> None:
        self._running = {key: worker for key, worker in self._running.items() if worker.is_alive()}
        pending = store.pending()
        self._observed = {k: v for k, v in self._observed.items() if k in pending}
        for key, record in pending.items():
            if key in self._running:
                continue
            if key not in self._posted:
                try:
                    if record.get("delivery"):
                        continue
                    deferred = defer and key.rpartition(":")[0] in defer
                    if "report" in record:
                        if deferred:
                            continue
                        redeliver(key)
                    elif not self._notify(key, record, store, permalink, report, progress, deferred, on_status):
                        continue
                except Exception:
                    log.exception("failed to notify experiment %s", key)
                    continue
            self.confirm(store, key)

    def _notify(self, key, record, store, permalink, report, progress, deferred, on_status):
        if key.startswith("plan:"):  # 旧版の未送信の完了通知は投稿せずに処理済みにする。
            return True
        record = store.refresh(key, record)
        if record.get("notified") or record["status"] == Status.PENDING:
            return False
        if on_status and self._observed.get(key) != record["status"]:
            self._observed[key] = record["status"]
            try:
                on_status(key, record)
            except Exception as error:
                log.warning("experiment status unavailable (%s)", type(error).__name__)
        if deferred:
            return False
        if record["status"] == Status.RUNNING:
            if progress and record.get("progress_check"):
                progress(key, record)
            return False
        code, stopped = record["exit_code"], record["status"] == Status.STOPPED
        name = re.sub(r"<[@!#][^>]*>", "", record["name"]).strip() or "名前なし"
        store.append_ledger(record, name, code, stopped, permalink(record["channel"], record["thread_ts"]))
        # 非同期の報告は、ターンが実際に投稿を終えるまで通知済みにしない。
        if not stopped and (worker := report({**record, "key": key}, name, code)) is not None:
            self._running[key] = worker
            return False
        return True
