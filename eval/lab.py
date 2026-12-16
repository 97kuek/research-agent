"""Phase 7 の実行環境。モデルの Python は評価プロセスに import しない。"""

import json
import os
import shlex
import stat
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path


def execute(source, data):
    # 正解、採点器、認証、作業場、ネットワークを渡さない。stdout もファイルサイズ制限の対象。
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as output:
        script = Path(tmp) / "solution.py"
        script.write_text(source)
        cmd = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--ro-bind", "/usr", "/usr",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--dev", "/dev",
               "--ro-bind", str(script), "/solution.py", "--remount-ro", "/",
               "/usr/bin/prlimit", "--as=268435456", "--fsize=65536", "--cpu=3", "--nproc=0", "--",
               "/usr/bin/python3", "-IB", "/solution.py"]
        try:
            proc = subprocess.run(cmd, env={}, input=json.dumps(data).encode(), stdout=output,  # noqa: S603
                                  stderr=subprocess.STDOUT, timeout=6)
        except subprocess.TimeoutExpired:
            return None, "timeout"
        output.seek(0)
        raw = output.read(65536).decode(errors="replace")
        if raw.startswith(("bwrap:", "prlimit:")):
            raise RuntimeError("sandbox unavailable")
        if proc.returncode:
            return None, "exit " + str(proc.returncode) + " " + raw[-400:]
        try:
            return json.loads(raw), None
        except (ValueError, RecursionError):
            return None, "invalid JSON " + raw[-200:]


def preflight():
    info, error = execute("""import json, os, resource, socket, sys
assert resource.getrlimit(resource.RLIMIT_CPU) == (3, 3)
assert resource.getrlimit(resource.RLIMIT_AS) == (268435456, 268435456)
assert resource.getrlimit(resource.RLIMIT_FSIZE) == (65536, 65536)
assert resource.getrlimit(resource.RLIMIT_NPROC) == (0, 0)
assert all(name == 'lo' for _, name in socket.if_nameindex())
print(json.dumps([sys.version.split()[0], os.listdir('/')]))
""", {})
    if error or not info or set(info[1]) != {"dev", "lib", "lib64", "solution.py", "usr"}:
        raise RuntimeError("隔離実行を確認できません。Linux の bwrap と prlimit が必要です")
    return {"python": info[0], "cpu_seconds": 3, "memory_mib": 256, "network": False}


def read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > 32768:
            raise ValueError("invalid input")
        return stream.read(32769).decode()


def tool(command, ledger):
    from research_agent.infrastructure.cli import guard
    from research_agent.infrastructure.settings.contracts import ROOT_DIR

    args = shlex.split(command)
    if len(args) != 3 or args[0] != "agent-experiments" or args[1] not in ("--find", "--check"):
        raise ValueError("unknown command")
    # Hook には配布した台帳だけを渡す。任意のコマンドは起動しない。
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "EXPERIMENTS.md").write_text(ledger)
        event = {"tool_name": "Bash", "tool_input": {"command": shlex.join(args)}}
        out = guard.dispatch(event, "C1:100.1", ROOT_DIR / ".agents/access/research.guard.toml", None, work=Path(tmp))
        if not out or "updatedInput" not in out["hookSpecificOutput"]:
            raise ValueError("unavailable")
        return args[1][2:], json.loads(shlex.split(out["hookSpecificOutput"]["updatedInput"]["command"])[-1])


@contextmanager
def serve(work, turn, handle):
    """両 CLI の通常のファイル操作で実験を依頼できる。試行記録は作業場の外に保持する。"""
    from concurrent.futures import ThreadPoolExecutor

    stop = threading.Event()

    def respond():
        for index in range(1, 11):
            path = work / f"t{turn}-{index}.txt"
            while not path.exists():
                if stop.wait(0.05):
                    return
            try:
                command = read(path).strip()
                response = handle(command)
            except (ValueError, OSError, RecursionError):
                response = {"error": "invalid request"}
            with path.with_suffix(".json").open("x") as result:
                json.dump(response, result, ensure_ascii=False, allow_nan=False)

    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(respond)
        try:
            yield
        finally:
            stop.set()
            running.result()
