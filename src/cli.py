"""CLI の起動、JSON Lines の読み出し、時間切れと再起動時の後始末。"""

import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .config import CLAUDE_BIN, CLI_ENV, CODEX_BIN, STOP_WAIT_SEC, TIMEOUT_SEC, _PRIVATE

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
    return {name: value for name, value in values.items() if name not in _PRIVATE} | {"CUDA_VISIBLE_DEVICES": ""}


def stream(cmd, prompt, cwd, env, receive, *, timeout=None):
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

            def expire():
                timed_out.set()
                stop()

            timer = threading.Timer(timeout, expire)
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
                timer.cancel()
            if timed_out.is_set():
                raise subprocess.TimeoutExpired(cmd[0], timeout)
            return code


def stop_leftovers():
    """前の bot が動かしていた CLI が残っていれば止める（同じセッションを 2 つのプロセス で動かさないため）。

    新しいターンを始める前に呼ぶ。/proc を読むので、Linux でだけ働く。確かめた動き（claude 2.1.296）：
    - tmux kill-session: claude は SIGHUP で実行中のコマンドを止めて、3 秒ほどで終わる。新しい bot はそれより早く起動する
    - bot だけが落ちる: claude は出力先がなくなっても、ターンの最後まで動き続ける。SIGTERM なら 3 秒ほどで終わる
    """
    if not (pids := _leftovers()):
        return
    log.warning("stopping CLI processes left by the previous bot: %s", pids)
    _send(pids, signal.SIGTERM)
    deadline = time.monotonic() + STOP_WAIT_SEC
    while (pids := _leftovers()) and time.monotonic() < deadline:
        time.sleep(0.2)
    _send(pids, signal.SIGKILL)


def _leftovers():
    """bot が動かした CLI のプロセス番号を返す。bot は CLI に必ず AGENT_THREAD を渡すので、環境変数で見分ける。"""
    found = []
    for path in PROC_DIR.glob("[0-9]*"):
        try:
            if (path / "comm").read_text().strip() not in {Path(CLAUDE_BIN).name, Path(CODEX_BIN).name}:
                continue
            if any(item.startswith(b"AGENT_THREAD=") for item in (path / "environ").read_bytes().split(b"\0")):
                found.append(int(path.name))
        except (OSError, ValueError):
            # 調べているあいだに終わったプロセスや、ほかのユーザーのプロセス
            continue
    return found


def _send(pids, sig):
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass
