"""研究用の子プロセスからメモリーと旧版の鍵を隠す。"""

import os
import select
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
    paths = [directory, keys] if keys.exists() else [directory]
    for path in paths:
        _private(path)
    args = ["/usr/bin/bwrap", "--die-with-parent", "--bind", "/", "/", "--dev-bind", "/dev", "/dev",
            "--unshare-pid", "--proc", "/proc"]
    for path in paths:
        args.extend(["--tmpfs", str(path), "--remount-ro", str(path)])
    if env_file.is_file():
        args.extend(["--ro-bind", "/dev/null", str(env_file)])
    # 空の保管場所でも、ホストと別のファイルシステムになったことを確認できる。
    args.append("--")
    result = subprocess.run([*args, "/usr/bin/stat", "-c", "%d", *paths],
                            capture_output=True, text=True, check=True, timeout=12, env={"PATH": "/usr/bin:/bin"})
    if any(int(device) == path.stat().st_dev
           for path, device in zip(paths, result.stdout.splitlines(), strict=True)):
        raise PermissionError("メモリーを研究用の処理から分離できません。")
    _prefix = tuple(args)
    hidden = tuple(paths)


def open_store(runtime, env_file, *, keys=None):
    from .memory_store import Store

    directory = runtime / "memory"
    keys = keys or Path.home() / ".local/share/research-agent/memory-keys"
    protect(directory, keys, env_file)
    database = directory / "memory.sqlite3"
    if (directory / "memory.sqlite3.bak").exists() and not any(
            (directory / name).exists() for name in ("MEMORY.md", "index.sqlite3")):
        raise FileNotFoundError("移行後のメモリーが見つかりません。退避時点以降の記録を確認してください。")
    store = Store(directory)
    if database.exists() or database.is_symlink():
        from .memory_migration import migrate

        migrate(store, directory, keys)
    return store


if __name__ == "__main__":
    sys.exit(_supervise(sys.argv[1:]))
