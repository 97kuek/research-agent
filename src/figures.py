"""実験の測定値と図の指定を分け、同じ系列から Slack 用と論文用の図を描く。"""

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from .prompts import AGENTS_DIR

SKILL = AGENTS_DIR / "skills" / "scientific-figures"


def instructions(*, paper=False):
    # 二つの場面で同じスキルを参照し、今回使う節だけを渡す。
    _, report, publication = (SKILL / "SKILL.md").read_text().split("\n## ", 2)
    return "## " + (publication if paper else report)


def series(points):
    grouped = {}
    for line, name, value, unit in points:
        key = name, unit
        if key not in grouped:
            if len(grouped) == 40:  # 一部の系列だけを候補として渡すと比較対象を落とす
                return {}
            grouped[key] = dict(name=name, unit=unit, lines=[], values=[])
        grouped[key]["lines"].append(line)
        grouped[key]["values"].append(value)
    return {f"m{i}": group for i, group in enumerate(grouped.values(), 1)}


def summary(groups):
    result = {}
    for mid, group in groups.items():
        values = group["values"]
        result[mid] = dict(name=group["name"], unit=group["unit"], count=len(values),
                           first=values[0], last=values[-1], min=min(values), max=max(values))
    return result


def draw(groups, spec, paper=None):
    """描画するコード、入力値、ファイルの場所は Bot が決める。生成後に一時ファイルを破棄する。"""
    data = {"kind": spec["kind"], "series": [groups[mid] for mid in spec["metrics"]]}
    source = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    digest = hashlib.sha256(source).hexdigest()
    if paper and digest != spec["digest"]:
        raise ValueError("終了時の図と測定値が一致しません。")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "figure.json").write_bytes(source)
        output = root / ("figure.pdf" if paper else "figure.png")
        cmd = [sys.executable, "-I", "-B", SKILL / "scripts/render.py", "figure.json", output.name]
        if paper:
            cmd.extend(["--width-mm", str(paper["width_mm"]), "--font-pt", str(paper["font_pt"])])
        subprocess.run(cmd, cwd=root, env={"MPLCONFIGDIR": temp, "LANG": "C.UTF-8"},
                       timeout=30, check=True, stderr=subprocess.PIPE)
        return output.read_bytes(), digest
