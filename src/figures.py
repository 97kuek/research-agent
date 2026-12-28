"""実験の測定値を照合し、論文図を PNG または PDF で書き出す。"""

import base64
import hashlib
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from .prompts import AGENTS_DIR

SKILL = AGENTS_DIR / "skills" / "scientific-figures"
GUIDES = {
    "目的から選ぶ": "SKILL.md",
    "比較と構成": "references/comparisons.md",
    "推移と関係": "references/relationships.md",
    "分布とばらつき": "references/distributions.md",
    "論文の図表": "references/communication.md",
    "作図と検査": "assets/DESIGN.md",
}


def instructions(topic="目的から選ぶ"):
    text = (SKILL / GUIDES[topic]).read_text()
    if text.startswith("---\n"):
        text = text.split("---\n", 2)[2].strip()
    if topic == "作図と検査":
        text += f"\n\n作図用 Python は {sys.executable}、assets は {SKILL / 'assets'}。"
    return text


def thumbnail(content):
    """実験が作った図はモデルが選んだときだけ、縮小して見せる。"""
    from PIL import Image

    with Image.open(io.BytesIO(content)) as image:
        image.thumbnail((1200, 1000))
        out = io.BytesIO()
        image.save(out, format="PNG")
        return base64.b64encode(out.getvalue()).decode("ascii")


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
        values, lines = group["values"], group["lines"]
        low, high = min(values), max(values)
        result[mid] = dict(name=group["name"], unit=group["unit"], count=len(values),
                           first=values[0], last=values[-1], min=low, max=high,
                           first_min_line=lines[values.index(low)], first_max_line=lines[values.index(high)])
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
