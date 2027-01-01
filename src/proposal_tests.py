"""Slack で承認を求める前に、差分と同じ Git ツリーを隔離してテストする。"""

import re
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
from pathlib import Path


class TestFailure(RuntimeError):
    """テストが出力した任意の文を含まない、管理者向けの案内。"""


def _test(folder):
    # 子の Python も編集可能インストールの .pth を読むので、元の場所にテスト用のコピーを見せる。
    root = Path(__file__).resolve().parents[1]
    lib = f"/python/lib/python{sys.version_info.major}.{sys.version_info.minor}"
    cmd = [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
        "--new-session", "--cap-drop", "ALL", "--dev", "/dev", "--proc", "/proc",
        "--ro-bind", "/usr/bin", "/usr/bin", "--symlink", "usr/bin", "/bin",
        "--ro-bind", "/usr/lib", "/usr/lib", "--symlink", "usr/lib", "/lib",
        "--ro-bind-try", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", "/usr/share/zoneinfo", "/usr/share/zoneinfo",
        "--ro-bind", Path(sys.executable).resolve(), "/python/bin/python",
        "--ro-bind", sysconfig.get_path("stdlib"), lib,
        "--ro-bind", sysconfig.get_path("purelib"), lib + "/site-packages",
        "--size", str(256 * 1024**2), "--tmpfs", "/tmp", "--dir", "/tmp/home",
        "--ro-bind", folder, root, "--chdir", root, "--remount-ro", "/",
        "--", "/usr/bin/prlimit", "--as=2147483648", "--core=0",
        "/python/bin/python", "-B", "-m", "unittest", "discover", "-s", "tests",
    ]
    env = {"PATH": "/python/bin:/usr/bin:/bin", "HOME": "/tmp/home", "LANG": "C.UTF-8",
           "AGENT_PYTHON": "/python/bin/python", "OPENBLAS_NUM_THREADS": "1"}
    subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=600, check=True)


def run(repository: Path, tree: str) -> None:
    """作業コピー・本番環境の書き換えを防ぐ。隔離できないときも承認に進まない。"""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
        raise TestFailure("テスト対象の版を確認できません。")
    try:
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryFile() as archive:
            subprocess.run(["/usr/bin/git", "--no-replace-objects", "archive", "--format=tar", tree],
                           cwd=repository, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"},
                           stdin=subprocess.DEVNULL, stdout=archive, stderr=subprocess.DEVNULL, timeout=30, check=True)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as files:
                files.extractall(folder, filter="data")
            if not any((Path(folder) / "tests").glob("test*.py")):
                raise TestFailure("テストが見つかりません。")
            _test(folder)
    except subprocess.TimeoutExpired:
        raise TestFailure("自動テストが時間内に終わりませんでした。") from None
    except (OSError, subprocess.CalledProcessError, tarfile.TarError):
        raise TestFailure("自動テストに失敗しました。変更内容とテスト環境を確認してください。") from None
