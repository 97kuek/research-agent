"""Bot の再起動後も、開始済みの実験のログと終了コードを確認できるようにする。"""

import fcntl
import os
import signal
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

# 各実験の成果物は監視用のログ・終了記録と分ける。名前だけを失敗時の分析にも渡す。
OUTPUT_DIRS = {"AGENT_EXPERIMENT_DIR": "outputs", "RESEARCH_FIGURE_DIR": "figures"}


def launch(folder: Path, work_dir: Path, argv: list[str], gpu_uuid: str | None, env: dict[str, str]) -> None:
    """確認済みの引数で一度だけ起動する。中断した場合も同じフォルダは再利用しない。"""
    from . import memory_protection

    if not argv or not argv[0]:
        raise ValueError("実験のコマンドがありません。")
    folder = folder.absolute()
    if folder.resolve() != folder:
        raise ValueError("実験の保存先にリンクは使えません。")
    folder.mkdir(mode=0o700, parents=True)
    allowed = ("HOME", "USER", "PATH", "LANG", "LC_ALL", "CODEX_HOME")
    child_env = {name: env[name] for name in allowed if name in env}
    child_env["CUDA_VISIBLE_DEVICES"] = gpu_uuid or ""
    for variable, name in OUTPUT_DIRS.items():
        destination = folder / name
        destination.mkdir(mode=0o700)
        child_env[variable] = str(destination)

    # 排他的に作ったファイルのロックを監視プロセスに引き継ぐ。PID の再利用や再起動の影響を受けない。
    with (folder / "runner.lock").open("xb") as lock, (folder / "output.log").open("xb") as log:
        fcntl.flock(lock, fcntl.LOCK_EX)
        runner = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", __file__, folder, *memory_protection.command(argv)],
            cwd=work_dir, env=child_env, start_new_session=True, pass_fds=(lock.fileno(),),
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, umask=0o077,
        )
    # Bot が動き続ける場合に終了済みの子プロセスを回収する。
    threading.Thread(target=runner.wait, daemon=True).start()


@contextmanager
def _record(path):
    # 監視中にリンク先やパイプを読んで、他の実験の終了通知まで止めない。
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("実験の終了記録を確認できません。")
        yield file


def inspect_run(folder: Path) -> tuple[str, int | None]:
    """ロックが解放されて終了記録もなければ、成否は不明のままにする。"""
    try:
        if folder.resolve() != folder.absolute():
            return "unknown", None
        with _record(folder / "runner.lock") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return "running", None
            with _record(folder / "returncode") as result:
                raw = result.read(8)
            code = int(raw)
            if not -signal.NSIG < code <= 255 or raw != f"{code}\n".encode():
                return "unknown", None
            return "finished", code
    except (OSError, ValueError, RuntimeError):
        return "unknown", None


def _run(folder, argv):
    try:
        code = subprocess.run(argv, shell=False).returncode
    except OSError as exc:
        print(f"実験を開始できませんでした ({type(exc).__name__})。", file=sys.stderr, flush=True)
        code = 127 if isinstance(exc, FileNotFoundError) else 126
    pending = folder / "returncode.tmp"
    with pending.open("x") as out:
        out.write(f"{code}\n")
    pending.replace(folder / "returncode")


if __name__ == "__main__":
    _run(Path(sys.argv[1]), sys.argv[2:])
