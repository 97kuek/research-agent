"""作業場ごとの研究メモと、研究者本人が共有を承認した教訓を分けて保存する。"""

import json
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path

from ..domain.profile import Profile
from ..domain.review import Review, evidence
from ..settings.config import ROOT_DIR, RUNTIME_DIR
from ..settings.contracts import LEDGER_FILE
from . import memory
from .files import write_atomic

_LOCK = threading.Lock()
EXPIRY = 7 * 86400


def _read(path: Path, limit: int = 128_000) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("研究メモは通常ファイルにしてください")
        raw = file.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("研究メモが長すぎます")
        return raw.decode()


class Notes:
    def __init__(self, profile: Profile, channel: str, user: str):
        work = profile.work_dir.resolve()
        root = ROOT_DIR.resolve()
        if not profile.is_research or work.is_relative_to(root) or root.is_relative_to(work):
            raise ValueError("研究専用の作業場が必要です")
        self.work = work
        self.channel = channel
        self.user = user
        self.research = work / "RESEARCH.md"
        self.rules = work / "AGENTS.md"
        self.private = RUNTIME_DIR / memory.DIRECTORY / "research"
        if self.private.parent.is_symlink() or self.private.is_symlink():
            raise ValueError("研究メモの保存先が不正です")
        self.shared = None
        if user == profile.research_owner and re.fullmatch(r"[UW][A-Z0-9]+", user):
            self.shared = self.private / user / "LESSONS.md"
            if self.shared.parent.is_symlink():
                raise ValueError("教訓の保存先が不正です")

    def context(self) -> dict[str, str]:
        research = _read(self.research)
        if len(research) > 6000:
            research = research[:2500] + "\n…（中略）…\n" + research[-3500:]
        lessons = _read(self.shared) if self.shared else ""
        # 別テーマには承認済みの一文だけを渡し、取り消し用の番号は渡さない。
        sentences = re.findall(r"^- \[[a-f0-9]{12}\] (.+)$", lessons, re.MULTILINE)
        return {"research": research, "lessons": "\n".join(sentences[-20:])}

    def experiments(self, focus: str | None) -> dict[str, str]:
        return evidence(_read(self.work / LEDGER_FILE, 16_000_000), self.channel, focus)

    def snapshot(self) -> tuple[str, str]:
        return _read(self.research), _read(self.rules)

    def save(self, previous: tuple[str, str], review: Review, thread: str) -> dict[str, str]:
        with _LOCK:
            if previous != self.snapshot():
                raise ValueError("振り返り中に研究メモが更新されました")
            write_atomic(self.research, review.update(previous[0], time.strftime("%Y-%m-%d")))
            tokens = {}
            for kind, text in (("rule", review.rule), ("lesson", review.lesson)):
                if not text or (kind == "lesson" and not self.shared):
                    continue
                destination = self.rules if kind == "rule" else self.shared
                if destination and self._contains(_read(destination), text, kind):
                    continue
                token = secrets.token_hex(6)
                proposal = {"kind": kind, "text": text, "sources": review.sources, "at": time.time(),
                            "user": self.user, "channel": self.channel, "thread": thread, "work": str(self.work)}
                write_atomic(self.private / f"{token}.json", json.dumps(proposal, ensure_ascii=False))
                tokens[kind] = token
            return tokens

    @staticmethod
    def _contains(body: str, text: str, kind: str) -> bool:
        if kind == "lesson":
            return any(line.partition("] ")[2] == text for line in body.splitlines())
        return text in body

    def approve(self, token: str, kind: str, thread: str) -> bool:
        """同じ利用者・作業場・スレッドで確認した候補だけを一度採用する。"""
        if not re.fullmatch("[a-f0-9]{12}", token) or kind not in ("lesson", "rule"):
            return False
        with _LOCK:
            path = self.private / f"{token}.json"
            proposal = json.loads(_read(path) or "{}")
            expected = {"kind": kind, "user": self.user, "channel": self.channel, "thread": thread, "work": str(self.work)}
            if any(proposal.get(k) != v for k, v in expected.items()) or "approved" in proposal or time.time() - proposal["at"] > EXPIRY:
                return False
            destination = self.shared if kind == "lesson" else self.rules
            if not destination:
                return False
            text = proposal["text"]
            before = _read(destination)
            if not self._contains(before, text, kind):
                if kind == "lesson":
                    updated = (before or "# 共通の教訓").rstrip() + f"\n- [{token}] {text}\n"
                else:
                    updated = before.rstrip() + f"\n\n- {text}\n"
                write_atomic(destination, updated)
            proposal["approved"] = time.time()
            write_atomic(path, json.dumps(proposal, ensure_ascii=False))
            return True

    def withdraw(self, token: str) -> bool:
        if not self.shared or not re.fullmatch("[a-f0-9]{12}", token):
            return False
        with _LOCK:
            lines = _read(self.shared).splitlines()
            kept = [line for line in lines if not line.startswith(f"- [{token}] ")]
            if kept == lines:
                return False
            write_atomic(self.shared, "\n".join(kept) + "\n")
            return True
