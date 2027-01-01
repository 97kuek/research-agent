"""CLI の起動、JSON Lines の読み出し、時間切れと再起動時の後始末。"""

import json
import logging
import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from .config import CLAUDE_BIN, CLI_ENV, CODEX_BIN, ROOT_DIR, STOP_WAIT_SEC, TIMEOUT_SEC, _PRIVATE

log = logging.getLogger(__name__)
PROC_DIR = Path("/proc")


def python_server(module, directory):
    """MCP は Bot と同じ Python で起動し、作業場のモジュールを読み込まない。"""
    return {"command": sys.executable, "args": ["-I", "-m", module, str(directory)]}


def request_server(directory):
    from .request_tools import NAMES
    return python_server("src.request_tools", directory), NAMES


def environment(extra=None):
    """両 CLI に同じ環境を渡す。依頼ごとの追加分でも Bot の秘密や GPU を戻さない。"""
    values = {**CLI_ENV, **(extra or {})}
    return {name: value for name, value in values.items() if name not in _PRIVATE} | {
        "CUDA_VISIBLE_DEVICES": "", "AGENT_CLI_PARENT": f"{ROOT_DIR}:{os.getpid()}",
    }


def stream(cmd, prompt, cwd, env, receive, *, timeout=None, cancel=None):
    """依頼を標準入力で渡す。引数、ログ、Slack のエラー文に依頼や標準エラーを含めない。"""
    timeout = TIMEOUT_SEC if timeout is None else min(timeout, TIMEOUT_SEC)
    timed_out = threading.Event()
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as source:
        source.write(prompt)
        source.seek(0)
        with subprocess.Popen(
            cmd, cwd=cwd, env=environment(env), stdin=source, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", start_new_session=True,
        ) as proc:
            def stop():
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

            def watch():
                deadline = time.monotonic() + timeout
                while not done.wait(0.2 if cancel else timeout):
                    if (cancel and cancel.is_set()) or time.monotonic() >= deadline:
                        timed_out.set()
                        stop()
                        return

            done = threading.Event()
            timer = threading.Thread(target=watch)
            timer.start()
            try:
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict):
                        receive(event)
                code = proc.wait()
            except BaseException:
                stop()
                raise
            finally:
                done.set()
                timer.join()
            if timed_out.is_set():
                raise subprocess.TimeoutExpired(cmd[0], timeout)
            return code


def _orphan(path):
    """同じ Bot が依頼用に起動し、起動元がすでに終了した CLI に限る。"""
    prefix = os.fsencode(f"AGENT_CLI_PARENT={ROOT_DIR}:")
    items = (path / "environ").read_bytes().split(b"\0")
    if not any(item.startswith(b"AGENT_THREAD=") and item != b"AGENT_THREAD=" for item in items):
        return False
    owner = next((item[len(prefix):] for item in items if item.startswith(prefix)), b"")
    if not owner.isdigit():
        return False
    try:
        (PROC_DIR / owner.decode("ascii")).stat()
    except FileNotFoundError:
        return True
    return False


def _running(fd):
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    return not poller.poll(0)


def _leftovers(stack):
    """CLI の終了前に同一セッションの子も特定し、番号が再利用されても別のプロセスを止めない。"""
    def pin(pid):
        fd = os.pidfd_open(pid)
        stack.callback(os.close, fd)
        return fd

    leaders = {}
    names = {Path(binary).name for binary in (CLAUDE_BIN, CODEX_BIN)}
    uid = os.geteuid()
    for path in PROC_DIR.glob("[0-9]*"):
        try:
            pid = int(path.name)
            if path.stat().st_uid != uid or (path / "comm").read_text().strip() not in names:
                continue
            fd = pin(pid)
            if os.getsid(pid) == pid and path.stat().st_uid == uid and _orphan(path) and _running(fd):
                leaders[pid] = fd
        except (OSError, ValueError):
            continue
    targets = list(leaders.values())
    if leaders:
        for path in PROC_DIR.glob("[0-9]*"):
            try:
                pid = int(path.name)
                if pid in leaders or (sid := os.getsid(pid)) not in leaders:
                    continue
                fd = pin(pid)
                if path.stat().st_uid == uid and os.getsid(pid) == sid and _running(leaders[sid]):
                    targets.append(fd)
            except (OSError, ValueError):
                continue
    return targets


def stop_leftovers():
    """再開前に前の Bot の CLI と子を止める。別セッションの実験は止めない。"""
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return
    with ExitStack() as stack:
        if not (targets := _leftovers(stack)):
            return
        log.warning("前の Bot の CLI と子プロセスを停止します（%d 件）", len(targets))
        _send(targets, signal.SIGTERM)
        deadline = time.monotonic() + STOP_WAIT_SEC
        while (targets := [fd for fd in targets if _running(fd)]) and time.monotonic() < deadline:
            time.sleep(0.2)
        _send(targets, signal.SIGKILL)


def _send(targets, sig):
    for fd in targets:
        try:
            signal.pidfd_send_signal(fd, sig)
        except OSError:
            pass
