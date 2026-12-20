"""作業場ごとの研究メモと、研究者本人が共有を承認した教訓を分けて保存する。"""

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

from ...domain.profile import Profile
from ...domain.review import END, MARKER, START, Review, ReviewConflict, UnverifiedMeasurement, evidence, ledger_entries, source_version
from ...domain.sessions import excerpt, research_context
from ..settings import prompts
from ..settings.config import ROOT_DIR, RUNTIME_DIR
from ..settings.contracts import LEDGER_FILE
from . import manifests, memory
from .files import exclusive, read_note as _read, write_atomic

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


def nightly_entries(work: Path) -> dict[str, str]:
    """宛先の確認と振り返りに同じ台帳を使い、別チャンネルの記録が混ざっていれば見送る。"""
    ledger = _read(work / LEDGER_FILE, 16_000_000)
    channels = {key.partition(":")[0] for key in MARKER.findall(ledger)}
    if len(channels) != 1:
        return {}
    return evidence(ledger, channels.pop(), None, nightly=True)


def last_night() -> str:
    return _read(RUNTIME_DIR / "state" / "last-night.txt", 32)


def prompt_context(context: dict[str, str]) -> str:
    return prompts.research["context"] + json.dumps(context, ensure_ascii=False)


def initial_notes(profile: Profile, notes: dict[str, str]) -> dict[str, str]:
    """標準の作業場では CLI が起動時に AGENTS.md を読む。以降の変更は差分で渡す。"""
    if notes.get("rules"):
        try:
            if _read(profile.work_dir / "CLAUDE.md") == prompts.research["templates"]["CLAUDE.md"]:
                return {key: value for key, value in notes.items() if key != "rules" and value}
        except (OSError, ValueError):
            pass
    return notes


def check_metrics(work: Path, channel: str, key: str, claims: str = "") -> None:
    run = manifests.lookup(work, channel, key, claims=claims)
    if run and run["result"].get("metrics_match") is False:
        raise UnverifiedMeasurement("終了時の測定ファイルと一致しません")


def report_target(folder: Path, key: str) -> bool:
    # 報告用のフォルダは起動時と別のため、チャンネルとスレッドまで照合する。
    return (len(folder.parents) >= 5 and folder.parents[1].name == ".experiments"
            and folder.parents[3].name == "outbox" and key.startswith(f"{folder.parent.name}:{folder.parents[2].name}:"))


def report_source(folder: Path, key: str, claims: str) -> str:
    if not report_target(folder, key):
        raise ValueError("実験の対象が異なります")
    channel, work = folder.parent.name, folder.parents[4]
    entries = ledger_entries(_read(work / LEDGER_FILE, 16_000_000), channel)
    if key not in entries:
        raise ValueError("対象の実験が台帳にありません")
    check_metrics(work, channel, key, claims + "\n" + entries[key])
    return entries[key]


def execution_notes(profile: Profile, channel: str, user: str | None) -> dict[str, str] | None:
    """対話と定期実行で同じ範囲を読む。項目の削除も伝えるため空の値を保つ。"""
    if not profile.is_research or not user:
        return None
    return Notes(profile, channel, user).conversation_context()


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

    def digest(self, entries: dict[str, str]) -> str:
        research, rules = self.snapshot()
        # 夜間に自分で更新した欄だけでは翌日の再実行を引き起こさない。
        body = re.sub(re.escape(START) + ".*?" + re.escape(END), "", research, flags=re.DOTALL)
        inputs = [body.strip() or "# 研究の現在地", rules, entries]
        return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()

    def context(self, *, compact: bool = False) -> dict[str, str]:
        research, rules = self.snapshot()
        templates = prompts.research["templates"]
        # 旧テンプレートも、見出しの順番や数に関係なく本文がなければ送らない。
        if research.startswith("# 研究の現在地\n") and set(research.splitlines()) <= set(templates["RESEARCH.md"].splitlines()):
            research = ""
        if rules == templates["AGENTS.md"]:
            rules = ""
        lessons = _read(self.shared) if self.shared else ""
        # 別テーマには承認済みの一文だけを渡し、取り消し用の番号は渡さない。
        sentences = re.findall(r"^- \[[a-f0-9]{12}\] (.+)$", lessons, re.MULTILINE)
        return {"rules": excerpt(rules, 5000), **research_context(research, compact=compact), "lessons": "\n".join(sentences[-20:])}

    def conversation_context(self) -> dict[str, str]:
        """問いと制約を優先し、長い経緯は必要になったら原文を読む。"""
        return self.context(compact=True)

    def experiments(self, focus: str | None, *, nightly: bool = False) -> dict[str, str]:
        if nightly:
            return nightly_entries(self.work)
        return evidence(_read(self.work / LEDGER_FILE, 16_000_000), self.channel, focus)

    def snapshot(self) -> tuple[str, str]:
        return _read(self.research), _read(self.rules)

    def save(self, previous: tuple[str, str], review: Review, thread: str, entries: dict[str, str]) -> dict[str, str]:
        with _LOCK:
            if previous != self.snapshot():
                raise ReviewConflict("振り返り中に研究メモが更新されました")
            for key in review.sources:
                claims = f"{review.summary}\n{review.rule}" if len(review.sources) == 1 else ""
                check_metrics(self.work, self.channel, key, claims + "\n" + entries[key])
            write_atomic(self.research, review.update(previous[0], time.strftime("%Y-%m-%d")))
            tokens = {}
            for kind, text in (("rule", review.rule), ("lesson", review.lesson)):
                if not text or (kind == "lesson" and not self.shared):
                    continue
                destination = self.rules if kind == "rule" else self.shared
                if destination and self._contains(_read(destination), text, kind):
                    continue
                token = secrets.token_hex(6)
                proposal = {"kind": kind, "text": text, "sources": review.sources, "basis": review.basis, "at": time.time(),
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
            if proposal.get("basis"):
                keys = proposal["sources"]
                entries = ledger_entries(_read(self.work / LEDGER_FILE, 16_000_000), self.channel)
                if not all(key in entries for key in keys):
                    return False
                if proposal["basis"] != source_version(entries, keys):
                    return False
                for key in keys:
                    check_metrics(self.work, self.channel, key)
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
