"""実験の数値と条件の照合。科学的な結論や実行許可は返さない。"""

import math
import re
from decimal import Decimal, DecimalException

_PERCENT = re.compile(r"(?<![\d.])([+\-−]?(?:\d+(?:\.\d+)?|\.\d+))\s*[%％]")
_MEASURE = re.compile(
    r"(?<![A-Za-z0-9_.])([A-Za-z][A-Za-z0-9_.]{0,127})\s*=\s*"
    r"([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d{1,4})?)(?![\deE]|\.\d)(?:\s*([%％]))?"
)
ENTRY_ID = r"[A-Z0-9]+:(?:[0-9.]+:[0-9.]+|local:[A-Za-z0-9][A-Za-z0-9_.-]{0,63})"
_CITED = re.compile(r"\[(" + ENTRY_ID + r")\]\s*" + _MEASURE.pattern)
_LABEL = re.compile(r"([A-Za-z][A-Za-z0-9_.-]{0,63})[ \t]+$")


def measurement_items(text: str):
    """実験記録に書かれた順で単位を区別する。"""
    for name, value, unit in _MEASURE.findall(text.replace("−", "-")):
        yield name, Decimal(value), bool(unit)


def measurements(text: str, *, percent: bool = False):
    """単位変換を要さない「指標名=数値」の明示的な引用だけを照合する。"""
    return {(name, value) for name, value, unit in measurement_items(text) if unit == percent}


def _citations(text):
    return {(key, name, Decimal(value), "%" if unit else "")
            for key, name, value, unit in _CITED.findall(text.replace("−", "-"))}


def _labels(text):
    """同じ指標に複数のラベルがある表記だけを区別する。"""
    labels = {}
    for match in _MEASURE.finditer(text.replace("−", "-")):
        prefix = text[max(0, match.start()-80):match.start()]
        if label := _LABEL.search(prefix):
            labels.setdefault((match[1], bool(match[3])), set()).add((label[1], Decimal(match[2])))
    return labels


def _derived(values):
    """同じ分割・単位の base と new が一意なときだけ派生値を許す。"""
    grouped = {}
    for name, value in values:
        grouped.setdefault(name, set()).add(value)
    for name, before in grouped.items():
        if not name.startswith("base.") or len(before) != 1:
            continue
        suffix = name[4:]
        after = grouped.get("new" + suffix, set())
        if len(after) != 1:
            continue
        a, b = next(iter(before)), next(iter(after))
        try:
            yield "delta" + suffix, b - a
            yield "mean" + suffix, (a + b) / 2
            if a:
                yield "relative_pct" + suffix, (b - a) * 100 / a
        except DecimalException:
            continue


def _table_claims(text, source):
    """実験記録の指標と同名の列だけを、既存の「条件 指標=値」の照合に渡す。"""
    names = {name for name, _, _ in measurement_items(source)}
    previous, headers = [], []
    for line in text.splitlines():
        if "|" not in line:
            previous, headers = [], []
            continue
        cells = [cell.strip(" *`\t") for cell in line.strip().strip("|").split("|")]
        if cells and all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            headers = previous
        elif len(headers) == len(cells):
            for name, value in zip(headers[1:], cells[1:]):
                claim = f"{name}={value}".replace("−", "-")
                if name in names and _MEASURE.fullmatch(claim):
                    yield f"{cells[0]} {claim}"
        previous = cells


def grounded(text: str, source: str | dict[str, str]) -> bool:
    """引用元の百分率と明示された指標値を照合する。全角数字と表示桁の差を許す。"""
    def rates(body):
        return {Decimal(m.replace("−", "-")) for m in _PERCENT.findall(body)}

    citations = _citations(text)
    if isinstance(source, dict):
        # 各引用を該当実験だけで照合する。
        for key, name, value, unit in citations:
            if not grounded(f"{name}={value}{unit}", source.get(key, "")):
                return False
        sources = list(source.values())
        source = "\n".join(sources)
    else:
        # 実験 ID と測定値の組が引用元と一致することを確かめる。
        if citations and not citations <= _citations(source):
            return False
        sources = [source]
    if "|" in text:
        text = "\n".join([text, *_table_claims(text, source)])
    if not rates(text) <= rates(source):
        return False
    if "=" not in text:
        return True
    if ("%" in text or "％" in text) and not measurements(text, percent=True) <= measurements(source, percent=True):
        return False
    claims, facts = measurements(text), measurements(source)
    # 別の実験や別の分割にある二つの値を混ぜない。
    if any(key.startswith(("delta.", "mean.", "relative_pct.")) for key, _ in claims):
        verified = set()
        for item in sources:
            values = measurements(item)
            computed = set(_derived(values))
            names = {key for key, _ in computed}
            verified.update(pair for pair in values if pair[0] not in names)
            verified.update(computed)
        facts = verified
    if not claims <= facts:
        return False
    labels = _labels(source)
    for name, entries in _labels(text).items():
        known = labels.get(name, set())
        methods = {label for label, _ in known}
        if len(methods) > 1 and any(label in methods for label, _ in entries - known):
            return False
    return True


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
