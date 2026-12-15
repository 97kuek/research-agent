"""ホストと実際の CLI のログイン状態を測る。モデルへのリクエストは送らない。"""

import os
import pwd
import re
import shutil
import subprocess
import time
from collections import Counter
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path

from ..settings.config import CLAUDE_BIN, CLAUDE_ENV, CODEX_BIN, RUNTIME_DIR
from .codex import cli_environment


def _login(command: list[str], env: dict) -> str:
    # アカウント名・認証方式などを含む標準出力と標準エラーは保存しない。
    try:
        result = subprocess.run(command, cwd=Path.home(), env=env, timeout=8, check=False,  # noqa: S603
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "ログイン確認済み" if result.returncode == 0 else "ログイン確認失敗"
    except FileNotFoundError:
        return "未導入"
    except (OSError, subprocess.TimeoutExpired):
        return "確認不能"


def _query(executable: str, query: str) -> list[str]:
    result = subprocess.run([executable, query, "--format=csv,noheader,nounits"],  # noqa: S603
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, text=True, check=True)
    return result.stdout.splitlines()


def _owners(executable: str) -> dict[str, Counter]:
    # PID と GPU の識別子はこの照合にだけ使い、コマンドラインには触れない。
    owners: dict[str, Counter] = {}
    for row in _query(executable, "--query-compute-apps=gpu_uuid,pid,used_gpu_memory"):
        uuid, pid, used = row.split(",")
        try:
            name = pwd.getpwuid(Path(f"/proc/{int(pid)}").stat().st_uid).pw_name
        except (OSError, KeyError):
            name = "不明"
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
            name = "不明"
        owners.setdefault(uuid, Counter())[name] += int(used)
    return owners


def gpu(*, owners: bool = False) -> str:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return "測定対象外"
    try:
        rows = []
        devices = _query(executable, "--query-gpu=uuid,index,name,utilization.gpu,memory.used,memory.total")
        for line in devices:
            _, index, name, busy, used, total = line.split(",")
            rows.append(f"GPU {int(index)}（{name.strip()}） {int(busy)}%・VRAM {int(used)}/{int(total)} MiB")
        if owners:
            try:
                usage = _owners(executable)
                for i, device in enumerate(devices):
                    totals = usage.get(device.split(",")[0], Counter())
                    detail = "、".join(f"`{user}` {size:,} MiB" for user, size in totals.most_common())
                    rows[i] += "\n計算プロセスの所有者別メモリ　" + (detail or "検出なし")
            except (ValueError, OSError, subprocess.SubprocessError):
                rows.append("計算プロセスの所有者を取得できませんでした。")
        return "\n".join(rows) or "測定対象外"
    except (ValueError, OSError, subprocess.SubprocessError):
        return "測定不能"


@lru_cache(maxsize=1)
def _logins(hour: int) -> dict:
    """両 CLI の起動は毎時最初の確認だけにする。"""
    return {
        "ログイン確認時刻": time.strftime("%m/%d %H:%M"),
        "Claude Code": _login([CLAUDE_BIN, "auth", "status"], CLAUDE_ENV),
        "Codex": _login([CODEX_BIN, "login", "status"], cli_environment(None, host=True)),
    }


def logins() -> dict:
    return _logins(int(time.time() // 3600))


def sample() -> tuple[dict, dict]:
    disk = shutil.disk_usage(RUNTIME_DIR)
    values = {
        "バージョン": version("research-agent"),
        "CPU": f"{os.cpu_count()}論理CPU・1分平均負荷 {os.getloadavg()[0]:.2f}",
        "ディスク": f"空き {disk.free / 2**30:.1f} GiB（{disk.free / disk.total:.1%}）",
        "GPU": gpu(),
        **logins(),
    }
    issues = {}
    try:
        mem = {line.split(":")[0]: int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith(("MemAvailable:", "MemTotal:"))}
        available = mem["MemAvailable"] / mem["MemTotal"]
        values["メモリ"] = f"使用率 {1 - available:.1%}・利用可能 {mem['MemAvailable'] / 2**20:.1f} GiB"
        if available < 0.05:
            issues["メモリ"] = "利用可能なメモリが5%未満です。実行中の処理の使用量を確認してください。"
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        values["メモリ"] = "測定不能"
    if disk.free < min(disk.total * 0.05, 10 * 2**30):
        issues["ディスク"] = "作業用ディスクの空きが5%未満かつ10 GiB未満です。成果物の容量を確認してください。"
    if values["GPU"] == "測定不能":
        issues["GPU"] = "GPUの使用状況を取得できません。サーバーで nvidia-smi の状態を確認してください。"
    for name in ("Claude Code", "Codex"):
        if values[name] in ("ログイン確認失敗", "確認不能"):
            issues[name] = f"{name} のログイン状態を確認できません。サービスの実行ユーザーで認証を確認してください。"
    return values, issues
