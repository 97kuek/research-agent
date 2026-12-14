"""監視中の実験を台帳に記録し、終了した実験の報告を依頼する。"""

import logging
import re
from typing import Protocol

log = logging.getLogger(__name__)


class ExperimentStore(Protocol):
    def load(self) -> dict: ...
    def outcome(self, folder: str) -> tuple[object, bool]: ...
    def append_ledger(self, record, name, code, stopped, link) -> None: ...
    def mark_notified(self, key, record) -> bool: ...


class Notifications:
    def __init__(self):
        # 通知後に状態の保存が失敗しても、次のポーリングで二重に投稿しない。
        self._posted = set()
        self._ledgered = set()

    def notify_ready(self, store: ExperimentStore, permalink, report, complete_plan) -> None:
        for key, record in store.load().items():
            if record.get("notified"):
                continue
            if key not in self._posted:
                try:
                    if not self._notify(key, record, store, permalink, report, complete_plan):
                        continue
                except Exception:
                    log.exception("failed to notify experiment %s", key)
                    continue
                self._posted.add(key)
            if store.mark_notified(key, record):
                self._posted.discard(key)
                self._ledgered.discard(key)

    def _notify(self, key, record, store, permalink, report, complete_plan):
        if not record.get("folder"):
            complete_plan(record)
            return True
        code, stopped = store.outcome(record["folder"])
        if type(code) is not int or not 0 <= code <= 255:
            return False
        name = re.sub(r"<[@!#][^>]*>", "", record["name"]).strip() or "名前なし"
        if key not in self._ledgered:
            store.append_ledger(record, name, code, stopped, permalink(record["channel"], record["thread_ts"]))
            self._ledgered.add(key)
        if not stopped:
            report(record, name, code)
        return True
