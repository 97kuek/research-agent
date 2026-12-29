"""実験の確認時と開始直前に、指定されたローカル GPU の空きを調べる。"""

import re
import subprocess
from dataclasses import dataclass

# ドライバなどの少量の常駐分だけを許容する。計算プロセスがあれば使用量にかかわらず止める。
IDLE_MEMORY_MIB = 32
_UUID = re.compile(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_FIELDS = "index,uuid,utilization.gpu,utilization.memory,memory.used,memory.total,mig.mode.current,mig.mode.pending"


@dataclass(frozen=True)
class GPU:
    uuid: str
    index: int
    summary: str


class Busy(ValueError):
    """物理 GPU の使用を確認できた場合だけ、同じ開始操作を再試行できる。"""

    def __init__(self, uuid, message):
        super().__init__(message)
        self.uuid = uuid


def _query(target, query, fmt):
    try:
        result = subprocess.run(
            ["nvidia-smi", f"--id={target}", query, f"--format={fmt}"],
            env={"LC_ALL": "C"}, stdin=subprocess.DEVNULL, capture_output=True, encoding="ascii", timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise ValueError("nvidia-smi で GPU の状態を取得できませんでした。") from None
    if result.returncode or result.stderr.strip():
        raise ValueError("nvidia-smi で GPU の状態を確認できませんでした。")
    return result.stdout.splitlines()


def idle_gpu(index: int) -> GPU:
    """確認できた物理 GPU を返す。番号は変わり得るので、開始時には UUID も照合する。"""
    if type(index) is not int or not 0 <= index < 2**31:
        raise ValueError("GPU 番号は 0 以上の整数で指定してください。")
    rows = _query(index, f"--query-gpu={_FIELDS}", "csv,noheader,nounits")
    invalid = f"GPU {index} の使用状況を読み取れませんでした。"
    if len(rows) != 1:
        raise ValueError(invalid)
    fields = [field.strip() for field in rows[0].split(",")]
    if len(fields) != 8 or fields[0] != str(index) or not _UUID.fullmatch(fields[1]):
        raise ValueError(invalid)
    uuid = fields[1]
    if fields[6:] not in (["Disabled", "Disabled"], ["[N/A]", "[N/A]"]):
        raise ValueError(f"GPU {index} は MIG が有効か、設定を確認できません。")
    if not all(re.fullmatch(r"[0-9]{1,10}", field) for field in fields[2:6]):
        raise ValueError(invalid)
    util, memory_util, used, total = map(int, fields[2:6])
    if max(util, memory_util) > 100 or not total or used > total:
        raise ValueError(invalid)
    if util or memory_util or used > IDLE_MEMORY_MIB or used == total:
        raise Busy(
            uuid,
            f"GPU {index} は使用中です。GPU 使用率 {util}%、メモリ使用率 {memory_util}%、使用量 {used}/{total} MiB。"
        )

    # ヘッダーを付け、結果が読めなかった場合とプロセスが 0 件の場合を区別する。
    apps = _query(uuid, "--query-compute-apps=gpu_uuid", "csv")
    if not apps or apps[0].strip() != "gpu_uuid" or any(row.strip() != uuid for row in apps[1:]):
        raise ValueError(f"GPU {index} の計算プロセスを確認できませんでした。")
    if len(apps) > 1:
        raise Busy(uuid, f"GPU {index} には実行中の計算プロセスがあります。")
    return GPU(uuid, index, f"GPU {index}　使用率 {util}%　メモリ {used}/{total} MiB　計算プロセスなし")
