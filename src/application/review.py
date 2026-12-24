"""一つの作業場で振り返りを直列化し、根拠のある差分だけを保存する。"""

import json
import threading
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from ..domain.review import Review, ReviewConflict, review_version

_locks: dict[Path, threading.Lock] = defaultdict(threading.Lock)


class ResearchNotes(Protocol):
    work: Path

    def snapshot(self) -> tuple[str, str]: ...
    def context(self) -> dict[str, str]: ...
    def experiments(self, focus: str | None, *, nightly: bool = False) -> dict[str, str]: ...
    def verify_and_save(self, previous: tuple[str, str], review: Review, thread: str, entries: dict[str, str]) -> dict[str, str]: ...


def reflect(notes: ResearchNotes, thread: str, response: str | Callable[[str], str], focus: str | None = None,
            *, version: str | None = None, nightly_entries: dict[str, str] | None = None) -> tuple[Review | None, dict[str, str]]:
    with _locks[notes.work]:
        nightly = nightly_entries is not None
        entries = nightly_entries if nightly_entries is not None else notes.experiments(focus)
        if not entries:
            return None, {}
        previous = notes.snapshot()
        if not isinstance(response, str):
            payload = {**notes.context(), "nightly": nightly, "experiments": entries}
            text = response(json.dumps(payload, ensure_ascii=False))
        elif focus:
            # 実験終了時は照合済みの報告だけを「直近の実験」に残す。
            text = json.dumps({"finding": response, "sources": [focus]}, ensure_ascii=False)
        else:
            text = response
            if not version or version != review_version(previous, entries):
                raise ReviewConflict("振り返りの資料を再取得してください")
        result = Review.parse(text, entries, focus, nightly=nightly)
        if not result:
            return None, {}
        if focus:
            result = result.for_experiment()
        elif nightly:
            result = result.for_night(previous[1])
        if notes.experiments(focus, nightly=nightly) != entries:
            raise ReviewConflict("振り返り中に実験記録が更新されました")
        return result, notes.verify_and_save(previous, result, thread, entries)
