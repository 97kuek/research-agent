"""一つの作業場で振り返りを直列化し、根拠のある差分だけを保存する。"""

import json
import threading
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from ..domain.review import Review, ReviewConflict

_locks: dict[Path, threading.Lock] = defaultdict(threading.Lock)


class ResearchNotes(Protocol):
    work: Path

    def snapshot(self) -> tuple[str, str]: ...
    def context(self) -> dict[str, str]: ...
    def experiments(self, focus: str | None, *, nightly: bool = False) -> dict[str, str]: ...
    def save(self, previous: tuple[str, str], review: Review, thread: str, entries: dict[str, str]) -> dict[str, str]: ...


def reflect(notes: ResearchNotes, thread: str, ask: Callable[[str], str], focus: str | None = None, question: str = "",
            *, nightly_entries: dict[str, str] | None = None) -> tuple[Review | None, dict[str, str]]:
    with _locks[notes.work]:
        nightly = nightly_entries is not None
        entries = nightly_entries if nightly_entries is not None else notes.experiments(focus)
        if not entries:
            return None, {}
        previous = notes.snapshot()
        payload = {**notes.context(), "nightly": nightly, "experiments": entries, "focus": focus, "question": question[:1500]}
        result = Review.parse(ask(json.dumps(payload, ensure_ascii=False)), entries, focus, nightly=nightly)
        if not result:
            return None, {}
        if focus:
            result = result.for_experiment()
        elif nightly:
            result = result.for_night(previous[1])
        if notes.experiments(focus, nightly=nightly) != entries:
            raise ReviewConflict("振り返り中に台帳が更新されました")
        return result, notes.save(previous, result, thread, entries)
