"""実験の数値と条件の照合。科学的な結論や実行許可は返さない。"""

import math
import re
from decimal import Decimal

_PERCENT = re.compile(r"(?<![\d.])([+\-−]?(?:\d+(?:\.\d+)?|\.\d+))\s*[%％]")
_MEASURE = re.compile(r"(?<![\w.])([A-Za-z][A-Za-z0-9_]{0,63})\s*=\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d{1,4})?)(?![\d.eE%％])")


def measurements(text: str):
    """単位変換を要さない「指標名=数値」の明示的な引用だけを照合する。"""
    return {(name, Decimal(value)) for name, value in _MEASURE.findall(text)}


def grounded(text: str, source: str) -> bool:
    """引用元の百分率と明示された指標値を照合する。全角数字と表示桁の差を許す。"""
    def rates(body):
        return {Decimal(m.replace("−", "-")) for m in _PERCENT.findall(body)}

    return rates(text) <= rates(source) and measurements(text) <= measurements(source)


def _number(value):
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("有限数が必要です")
    return value


def _ids(values):
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError("ID の配列が必要です")
    return set(values)


def check(data: dict) -> dict:
    """入力された計画の一項目を検査する。欠測は補完せず集計から除いた件数を示す。"""
    if not isinstance(data, dict):
        raise TypeError("object")
    keys = set(data)
    if keys == {"train", "test"}:
        train, test = _ids(data["train"]), _ids(data["test"])
        if not train or not test:
            raise ValueError("空の分割")
        return {"overlap": len(train & test)}
    if keys == {"pairs"}:
        rows = data["pairs"]
        if not isinstance(rows, list) or not rows or not all(isinstance(r, list) and len(r) == 2 for r in rows):
            raise ValueError("対応する測定値が必要です")
        deltas = [_number(b) - _number(a) for a, b in rows if a is not None and b is not None]
        return {"paired": len(deltas), "excluded": len(rows) - len(deltas), "wins": sum(d > 0 for d in deltas),
                "mean_delta": _number(math.fsum(deltas) / len(deltas)) if deltas else None}
    if keys == {"alpha", "p"}:
        p, alpha = data["p"], _number(data["alpha"])
        if not 0 < alpha < 1 or (p is not None and not 0 <= _number(p) <= 1):
            raise ValueError("確率の範囲外")
        return {"below_alpha": None if p is None else p < alpha}
    if keys == {"limit", "runs", "start"}:
        runs, start = data["runs"], _ids(data["start"])
        if not isinstance(runs, dict) or not start <= runs.keys() or len(start) != len(data["start"]) or _number(data["limit"]) < 0:
            raise ValueError("対象 ID が不正です")
        left = Decimal(str(_number(data["limit"])))
        blocked = []
        for key, row in runs.items():
            if not isinstance(row, list) or len(row) != 2:
                raise ValueError("状態と金額が必要です")
            state, amount = row
            if state not in ("queued", "done", "running", "unknown", "rejected") or _number(amount) < 0:
                raise ValueError("未確認の状態または金額")
            if key in start and state != "queued":
                blocked.append(key)
            if state != "queued" or key in start:
                left -= Decimal(str(amount))
        return {"blocked": blocked, "remaining": str(left), "over_budget": left < 0}
    raise ValueError("未対応の照合項目")
