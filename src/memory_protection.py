"""Bot だけがメモリーを開く。研究用の子プロセスからは保存先と鍵を隠す。"""

import hashlib
import os
import secrets
import select
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

_prefix = ()
hidden = ()


def command(argv):
    """ネットワーク、デバイス、研究フォルダはそのまま使う。"""
    return [*_prefix, *argv] if _prefix else argv


def mcp_command(argv):
    """Codex の一時スレッドが終了しても、隔離したツールは会話中使えるようにする。"""
    if not _prefix:
        return argv
    return [sys.executable, "-I", "-S", "-B", __file__, *command(argv)]


def _supervise(argv):
    # Linux の --die-with-parent は起動したスレッドの終了でも発火する。
    # このプロセスを固定の親にして、Codex 本体とツールのどちらが先に終了しても片付ける。
    with ExitStack() as stack:
        parent = os.getppid()
        owner = os.pidfd_open(parent)
        stack.callback(os.close, owner)
        if os.getppid() != parent:
            return 1
        child = stack.enter_context(subprocess.Popen(argv))
        try:
            tool = os.pidfd_open(child.pid)
            stack.callback(os.close, tool)
            select.select([owner, tool], [], [])
        finally:
            if child.poll() is None:
                child.kill()
        return child.wait()


def _private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if path.resolve() != path or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("メモリー用フォルダの権限を確認してください。")


def protect(directory, keys, env_file):
    """子プロセスの /proc から親のファイルを開く経路も分け、起動前に検査する。"""
    global _prefix, hidden
    for path in (directory, keys):
        _private(path)
    args = ["/usr/bin/bwrap", "--die-with-parent", "--bind", "/", "/", "--dev-bind", "/dev", "/dev",
            "--unshare-pid", "--proc", "/proc"]
    for path in (directory, keys):
        args.extend(["--tmpfs", str(path), "--remount-ro", str(path)])
    if env_file.is_file():
        args.extend(["--ro-bind", "/dev/null", str(env_file)])
    # 空の保管場所でも、ホストと別のファイルシステムになったことを確認できる。
    args.append("--")
    result = subprocess.run([*args, "/usr/bin/stat", "-c", "%d", directory, keys],
                            capture_output=True, text=True, check=True, timeout=12, env={"PATH": "/usr/bin:/bin"})
    if any(int(device) == path.stat().st_dev
           for path, device in zip((directory, keys), result.stdout.splitlines(), strict=True)):
        raise PermissionError("メモリーを研究用の処理から分離できません。")
    _prefix = tuple(args)
    hidden = (directory, keys)


def open_store(runtime, env_file, *, keys=None):
    from .memory_store import Store

    directory = runtime / "memory"
    keys = keys or Path.home() / ".local/share/research-agent/memory-keys"
    protect(directory, keys, env_file)
    path = keys / hashlib.sha256(os.fsencode(directory)).hexdigest()
    if not path.exists():
        if any(directory.iterdir()):
            raise PermissionError("既存のメモリーの鍵を確認してください。")
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(secrets.token_bytes(32))
            file.flush()
            os.fsync(file.fileno())
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size != 32):
            raise PermissionError("メモリーの鍵と権限を確認してください。")
        return Store(directory, file.read())


if __name__ == "__main__":
    sys.exit(_supervise(sys.argv[1:]))
