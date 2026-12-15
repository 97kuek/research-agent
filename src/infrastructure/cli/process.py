"""Claude Code と Codex Exec の JSONL subprocess を動かす。"""

import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..settings.config import CLAUDE_BIN, CODEX_BIN, ROOT_DIR, STOP_WAIT_SEC

log = logging.getLogger(__name__)
PROC_DIR = Path("/proc")
PROCESS_GROUP_MARKER = "RESEARCH_AGENT_INSTANCE"
INSTANCE_ID = hashlib.sha256(os.fsencode(ROOT_DIR)).hexdigest()


# 結果を返したあとも CLI が終わらないとき、止めるまで待つ秒数
FINISH_GRACE_SEC = 60


# ログに残す失敗の理由の長さと、伏せる文字列（鍵やトークンらしいもの）
ERROR_EXCERPT_LEN = 600
_SECRET = re.compile(r"(sk-[\w-]{8,}|Bearer\s+\S+|eyJ[\w-]{10,}\.[\w-]+\.[\w-]+|[A-Za-z0-9_-]{40,})")


FAILURES = {
    "context": ("context_length_exceeded", "context window", "context length"),
    "limit": ("rate_limit", "rate limit", "too many requests", "usage limit", "quota", "hit your limit", "usage_limit"),
    "auth": ("unauthorized", "authentication_failed", "invalid bearer token", "invalid_api_key", "authentication token", "not logged in"),
    "model": ("model_not_found", "model is not supported", "unsupported model"),
}


def failure_kind(detail: str) -> str | None:
    text = detail.lower()
    return next((kind for kind, markers in FAILURES.items() if any(marker in text for marker in markers)), None)


def error_excerpt(stream_error: str | None, stderr: str | None) -> str:
    """失敗の理由を、ログに残せる形にする。Slack には出さない（依頼の本文が混じりうる）。鍵らしい文字列は伏せる。

    CLI の診断文は最後に理由が来るので、末尾を残す。
    """
    text = " | ".join(part.strip() for part in (stream_error or "", stderr or "") if part and part.strip())
    text = _SECRET.sub("***", " ".join(text.split()))
    return (text[-ERROR_EXCERPT_LEN:] if text else "（理由の出力なし）")


def stream_json(command: list[str], prompt: str, cwd: Path, env: dict[str, str], on_event: Callable[[dict], None], timeout: int,
                finished: Callable[[dict], bool] | None = None) -> tuple[int, str]:
    """stdin で依頼を渡し、stdout のイベントを順に流す。時間切れでは子プロセスも止める。

    finished(event) が真を返すイベント（最終結果）のあと FINISH_GRACE_SEC 秒たっても CLI が終わらなければ、止めて結果を返す。
    claude -p はバックグラウンドのタスクが終わるまで終わらず、返答を書き終えたまま時間切れまで依頼を塞いだことがある。
    Bash のコマンドは CLI と別のプロセスグループで動くので、裏で始めた実験は止まらない。
    """
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdin, tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr:
        stdin.write(prompt)
        stdin.seek(0)
        # コマンドと引数は各 CLI が組み立て、依頼本文は stdin にだけ渡す。
        with subprocess.Popen(  # noqa: S603
            command, cwd=cwd, env={**env, PROCESS_GROUP_MARKER: INSTANCE_ID},
            stdin=stdin, stdout=subprocess.PIPE, stderr=stderr,
            encoding="utf-8", errors="replace", start_new_session=True,
        ) as proc:
            timed_out = threading.Event()

            def stop():
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

            def expire():
                timed_out.set()
                stop()

            timer = threading.Timer(timeout, expire)
            timer.start()
            grace = None
            try:
                if proc.stdout is None:
                    raise RuntimeError("CLI stdout is not connected")
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict):
                        on_event(event)
                        if grace is None and finished and finished(event):
                            grace = threading.Timer(FINISH_GRACE_SEC, stop)
                            grace.start()
                proc.wait()
            except BaseException:
                stop()
                raise
            finally:
                for t in (timer, grace):
                    if t:
                        t.cancel()
                        t.join()
            if timed_out.is_set():
                raise subprocess.TimeoutExpired(command, timeout)
            stderr.seek(0, os.SEEK_END)
            stderr.seek(max(0, stderr.tell() - 3000))
            return proc.returncode, stderr.read().strip()


def stop_leftovers() -> None:
    """再起動で残った CLI を止める。同じセッションを同時に開かないようにする。"""
    if not (pids := _leftovers()):
        return
    log.warning("stopping agent processes left by the previous assistant: %s", sorted(pids))
    _send(pids, signal.SIGTERM)
    deadline = time.monotonic() + STOP_WAIT_SEC
    while (pids := _leftovers()) and time.monotonic() < deadline:
        time.sleep(0.2)
    _send(pids, signal.SIGKILL)


def _leftovers():
    marker = f"{PROCESS_GROUP_MARKER}={INSTANCE_ID}"
    names = {Path(CLAUDE_BIN).name, Path(CODEX_BIN).name, "codex", "claude"}
    if not PROC_DIR.is_dir():
        return set()
    found = set()
    names = {name[:15] for name in names}
    for path in PROC_DIR.glob("[0-9]*"):
        try:
            name = (path / "comm").read_text().strip()
            if name not in names:
                continue
            if marker.encode() in (path / "environ").read_bytes().split(b"\0"):
                found.add(int(path.name))
        except (OSError, ValueError):
            pass  # 調べているあいだに終わったプロセスなど
    return found


def _send(pids, sig):
    for pid in pids:
        try:
            if (pgid := os.getpgid(pid)) != os.getpgrp():
                os.killpg(pgid, sig)
        except OSError:
            pass
