"""Bot の再起動後も、開始済みの実験のログと終了コードを確認できるようにする。"""

import fcntl
import subprocess
import sys
import threading
from pathlib import Path


def launch(folder: Path, work_dir: Path, argv: list[str], gpu_uuid: str | None, env: dict[str, str]) -> None:
    """確認済みの引数で一度だけ起動する。中断した場合も同じフォルダは再利用しない。"""
    if not argv or not argv[0]:
        raise ValueError("実験のコマンドがありません。")
    folder = folder.absolute()
    if folder.resolve() != folder:
        raise ValueError("実験の保存先にリンクは使えません。")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    figures = folder / "figures"
    allowed = ("HOME", "USER", "PATH", "LANG", "LC_ALL", "CODEX_HOME")
    child_env = {name: env[name] for name in allowed if name in env}
    child_env["CUDA_VISIBLE_DEVICES"] = gpu_uuid or ""
    child_env["RESEARCH_FIGURE_DIR"] = str(figures)

    # 排他的に作ったファイルのロックを監視プロセスに引き継ぐ。PID の再利用や再起動の影響を受けない。
    with (folder / "runner.lock").open("xb") as lock, (folder / "output.log").open("xb") as log:
        fcntl.flock(lock, fcntl.LOCK_EX)
        figures.mkdir(mode=0o700)
        runner = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", __file__, folder, *argv],
            cwd=work_dir, env=child_env, start_new_session=True, pass_fds=(lock.fileno(),),
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, umask=0o077,
        )
    # Bot が動き続ける場合に終了済みの子プロセスを回収する。
    threading.Thread(target=runner.wait, daemon=True).start()


def inspect_run(folder: Path) -> tuple[str, int | None]:
    """ロックが解放されて終了記録もなければ、成否は不明のままにする。"""
    try:
        with (folder / "runner.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return "running", None
            return "finished", int((folder / "returncode").read_text())
    except (OSError, ValueError):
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
