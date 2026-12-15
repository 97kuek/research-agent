"""作業場ごとの研究メモと、研究者本人が共有を承認した教訓を分けて保存する。"""

import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from pathlib import Path

from ...domain.profile import Profile
from ...domain.review import END, MARKER, START, Review, evidence
from ..settings import prompts
from ..settings.config import ROOT_DIR, RUNTIME_DIR
from ..settings.contracts import LEDGER_FILE
from . import memory
from .files import exclusive, write_atomic

_LOCK = threading.Lock()
EXPIRY = 7 * 86400


def initialize(work_dir: Path) -> None:
    """研究用の作業場に不足するファイルだけ用意する。既存の空ファイルやリンクも上書きしない。"""
    work = work_dir.resolve()
    root = ROOT_DIR.resolve()
    if work.is_relative_to(root) or root.is_relative_to(work):
        raise ValueError("研究専用の作業場が必要です")
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("AGENTS.md", LEDGER_FILE, "RESEARCH.md", "CLAUDE.md"):
        path = work / name
        if os.path.lexists(path):
            continue
        # 招待と依頼が重なっても、完成したテンプレートを最初の1回だけ公開する。
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=work) as temp:
            temp.write(prompts.research["templates"][name])
            temp.flush()
            try:
                os.link(temp.name, path)
            except FileExistsError:
                pass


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


def last_experiment(work: Path) -> str | None:
    keys = MARKER.findall(_read(work / LEDGER_FILE, 16_000_000))
    if len({key.partition(":")[0] for key in keys}) != 1:
        return None
    return keys[-1]


def last_night() -> str:
    return _read(RUNTIME_DIR / "state" / "last-night.txt", 32)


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

    def nightly_file(self) -> Path:
        identity = f"{self.channel}:{self.user}:{self.work}"
        return self.private / f"nightly-{hashlib.sha256(identity.encode()).hexdigest()}.json"

    def night_lock(self):
        return exclusive(self.nightly_file().with_suffix(".lock"))

    def read_night(self) -> dict:
        return json.loads(_read(self.nightly_file()) or "{}")

    def save_night(self, state: dict) -> None:
        write_atomic(self.nightly_file(), json.dumps(state, ensure_ascii=False))

    def digest(self) -> str:
        research, rules = self.snapshot()
        # 夜間に自分で更新した欄だけでは翌日の再実行を引き起こさない。
        body = re.sub(re.escape(START) + ".*?" + re.escape(END), "", research, flags=re.DOTALL)
        inputs = [body.strip() or "# 研究の現在地", rules, self.experiments(None, nightly=True)]
        return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()

    def context(self) -> dict[str, str]:
        research, rules = self.snapshot()
        if len(rules) > 5000:
            rules = rules[:3000] + "\n…（中略）…\n" + rules[-2000:]
        if len(research) > 6000:
            research = research[:2500] + "\n…（中略）…\n" + research[-3500:]
        lessons = _read(self.shared) if self.shared else ""
        # 別テーマには承認済みの一文だけを渡し、取り消し用の番号は渡さない。
        sentences = re.findall(r"^- \[[a-f0-9]{12}\] (.+)$", lessons, re.MULTILINE)
        return {"rules": rules, "research": research, "lessons": "\n".join(sentences[-20:])}

    def prompt_context(self) -> str:
        context = self.request_context()
        return prompts.research["context"] + json.dumps(context, ensure_ascii=False) if any(context.values()) else ""

    def request_context(self) -> dict[str, str]:
        data = self.context()
        try:
            entries = self.experiments(None)
            data["recent"] = "\n".join(body.splitlines()[0][:140] for body in list(entries.values())[-5:] if body.startswith("## "))
        except (OSError, ValueError):
            # 台帳が大きすぎても、原則・研究方針・承認済みの教訓は渡す。
            data["recent"] = ""
        return data

    def experiments(self, focus: str | None, *, nightly: bool = False) -> dict[str, str]:
        return evidence(_read(self.work / LEDGER_FILE, 16_000_000), self.channel, focus, nightly=nightly)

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
            if self._contains(before, text, kind):
                return False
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
