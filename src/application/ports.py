"""ターンが必要とする入出力。実装は入口で組み合わせる。"""

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..domain.models import Model
from ..domain.profile import Attachment
from ..domain.review import Review
from .request import Request


class SessionNotFound(Exception):
    """実行先に保存済みのセッションが見つからない。"""


@dataclass(frozen=True)
class ModelResult:
    text: str
    session_id: str | None = None
    failed: bool = False
    failure_kind: str | None = None


class Sessions(Protocol):
    def get(self, key: str, model: Model) -> str | None: ...
    def save(self, key: str, session_id: str, model: Model) -> None: ...
    def mark_seen(self, key: str, model: Model, ts: str, *, notes: dict[str, str] | None = None, new_tokens: int = 0) -> None: ...


class Threads(Protocol):
    def record_turn(self, key: str, ts: str, **record: object) -> AbstractContextManager: ...


class Watching(Protocol):
    def paused(self, key: str, ts: str) -> bool: ...
    def mark_read(self, key: str) -> None: ...
    def pause(self, key: str, ts: str) -> None: ...


class Experiments(Protocol):
    def watch(self, *, channel: str, thread_ts: str, ts: str, user: str | None, folder: Path, approval_ids: tuple[str, ...] | None = None) -> None: ...
    def new_thread_request(self, folder: Path) -> tuple[str, str] | None: ...
    def plan_complete(self, channel: str, thread_ts: str, owner: dict) -> bool: ...


class TurnTools(Protocol):
    def prepare(self, request: Request) -> None: ...
    def answer(self, request: Request, text: str) -> ModelResult | None: ...


class Status(Protocol):
    def start(self, received_at: float) -> None: ...
    def stop(self, approval: bool = False) -> None: ...


class Plan(Protocol):
    @property
    def completion(self) -> dict | None: ...

    def start(self) -> None: ...
    def on_event(self, event: dict) -> None: ...
    def clear_completion(self) -> None: ...
    def finish(self, approval: bool) -> None: ...


class Conversation(Protocol):
    def status(self, request: Request) -> Status: ...
    def plan(self, request: Request) -> Plan: ...
    def collect(self, request: Request, saved_attachments: Sequence[Attachment]) -> Sequence[Attachment]: ...
    def prepare(self, request: Request, files: Sequence[Attachment]) -> Path: ...
    def add_context(self, request: Request, files: Sequence[Attachment], history_query: str | None) -> bool: ...
    def reply(self, request: Request, text: str, seconds: int) -> None: ...
    def deliver_files_and_approvals(self, request: Request) -> None: ...
    def open_thread(self, request: Request, title: str, brief: str) -> None: ...


@dataclass(frozen=True)
class TurnServices:
    tools: TurnTools
    sessions: Sessions
    threads: Threads
    watching: Watching
    experiments: Experiments
    confirm_report: Callable[[str], None]
    pending: Callable[[str], list]
    run_model: Callable[[Request, str | None, Callable[[dict], None], Path], ModelResult]
    review: Callable[[Request, str, Callable[[dict], None]], None]
    write_report: Callable[[Path, str, str, Callable[[dict], None]], str]
    write_review: Callable[[Review, str, Callable[[dict], None]], str]
