"""実験の測定値を照合し、論文図を PNG または PDF で書き出す。"""

import base64
import hashlib
import io
import json
import os
import secrets
import subprocess
import sys
import sysconfig
import tempfile
import threading
from itertools import islice
from pathlib import Path

from . import figure_candidates
from .guarded_shell import _result
from . import AGENTS_DIR

SKILL = AGENTS_DIR / "skills" / "scientific-figures"
DEFAULT_WIDTH_MM = 85
DEFAULT_FONT_PT = 8


def dimensions(spec):
    """プレビュー、掲載用の出力、後日の問い合わせに同じ寸法を使う。"""
    return dict(width_mm=spec.get("width_mm", DEFAULT_WIDTH_MM), font_pt=spec.get("font_pt", DEFAULT_FONT_PT))


def thumbnail(content):
    """原寸の PNG からモデル確認用の画像を作る。"""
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
            grouped[key] = dict(name=name, unit=unit, lines=[], values=[])
        grouped[key]["lines"].append(line)
        grouped[key]["values"].append(value)
    return {f"m{i}": group for i, group in enumerate(grouped.values(), 1)}


def summary(groups):
    result = {}
    for mid, group in islice(groups.items(), 40):
        values, lines = group["values"], group["lines"]
        low, high = min(values), max(values)
        result[mid] = dict(name=group["name"], unit=group["unit"], count=len(values),
                           first=values[0], last=values[-1], min=low, max=high,
                           first_min_line=lines[values.index(low)], first_max_line=lines[values.index(high)])
    if len(groups) > len(result):
        result["補足"] = f"全{len(groups)}指標の先頭40件。作図の metrics には全指標が入る。残りは read_metrics で確認。"
    return result


def source_digest(groups, code):
    source = json.dumps([groups, code], ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(source).hexdigest()


def _preview_warnings(errors):
    """描画コードの出力は省き、隔離環境の描画ライブラリが出した警告だけを返す。"""
    errors.seek(0)
    for line in errors.read(8192).decode(errors="replace").splitlines():
        if line.startswith("/assets/paper/"):
            message = line.partition(": UserWarning: ")[2].strip()
            if message:
                yield message[:300]


def draw(groups, spec, paper=None, *, preview_warnings=None):
    """測定値だけを標準入力から渡す。隔離できない場合はホスト上で代替実行しない。"""
    digest = source_digest(groups, spec["code"])
    if paper and digest != spec["source"]:
        raise ValueError("終了時と作図コードまたは測定値が異なります。")
    data = dict(metrics=groups, code=spec["code"], format="pdf" if paper else "png", **dimensions(paper or spec))
    lib = f"lib/python{sys.version_info.major}.{sys.version_info.minor}"
    cmd = [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--new-session",
        "--cap-drop", "ALL", "--ro-bind", "/usr/lib", "/usr/lib", "--symlink", "usr/lib", "/lib",
        "--ro-bind-try", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", Path(sys.executable).resolve(), "/python/bin/python",
        "--ro-bind", sysconfig.get_path("stdlib"), f"/python/{lib}",
        "--ro-bind", sysconfig.get_path("purelib"), "/packages",
        "--ro-bind", SKILL / "assets", "/assets", "--ro-bind", SKILL / "scripts/render.py", "/render.py",
        "--dev", "/dev", "--size", str(32 * 1024**2), "--tmpfs", "/tmp", "--chdir", "/tmp",
        "--remount-ro", "/", "/python/bin/python", "-I", "-B", "-S", "/render.py",
    ]
    env = {"LANG": "C.UTF-8", "HOME": "/tmp", "MPLBACKEND": "Agg", "OPENBLAS_NUM_THREADS": "1"}
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        result = subprocess.run(cmd, input=json.dumps(data, ensure_ascii=False, allow_nan=False).encode(),
                                env=env, stdout=output, stderr=errors, timeout=20)
        if result.returncode:
            errors.seek(0)
            details = errors.read(4096).decode(errors="replace").strip()[-600:]
            raise ValueError(details or "描画に失敗しました。処理量や出力サイズを確認してください。")
        if preview_warnings is not None:
            preview_warnings.extend(islice(_preview_warnings(errors), 5))
        output.seek(0)
        image = output.read()
    if paper:
        if not image.startswith(b"%PDF-") or not image.rstrip().endswith(b"%%EOF"):
            raise ValueError("PDF を確認できません。")
    else:
        image = figure_candidates.clean_png(image)
        if not image:
            raise ValueError("静止 PNG が大きすぎるか、形式が不正です。")
    return image, digest


class Review:
    """終了報告ごとに、モデルへ画像と一緒に返した最新の ID だけを受け付ける。"""

    def __init__(self, groups, candidates):
        self.groups = groups
        self.candidates = candidates
        self.lock = threading.Lock()
        self.preview = None
        self.selected = None

    def call(self, name, args):
        with self.lock:
            if self.selected:
                return _result("添付する図はもう決まっています。", True)
            if name == "attach_figure":
                if not self.preview or args["id"] != self.preview[0]:
                    return _result("画像を確認し、最後のプレビューで返った ID を指定してください。", True)
                self.selected = self.preview[1:]
                return _result("この図を終了報告に添えます。")
            self.preview = None
            warnings = []
            try:
                if name == "view_figure":
                    filename, png = self.candidates[args["id"]]
                    spec = {"name": filename[:-4], "filename": filename}
                else:
                    png, source = draw(self.groups, args, preview_warnings=warnings)
                    spec = {**args, "source": source}
                image = thumbnail(png)
            except ValueError as exc:
                return _result(f"図を作れませんでした。修正する場合はコード全体を再送してください。\n{exc}", True)
            except (OSError, subprocess.TimeoutExpired):
                return _result("作図を完了できません。確認できた結果を文章か表で報告してください。", True)
            token = secrets.token_hex(8)
            self.preview = token, spec, png
            info = {"id": token}
            if warnings:
                info["warnings"] = warnings
            result = _result(json.dumps(info, ensure_ascii=False))
            result["content"].append({"type": "image", "mimeType": "image/png", "data": image})
            return result

    def save(self, folder):
        """送信や再送で描き直さないように、選択した原寸の画像を残す。"""
        spec, png = self.selected
        if "name" not in spec:
            if folder.resolve() != folder.absolute():
                raise ValueError("実験の保存先を確認できません。")
            with tempfile.TemporaryDirectory(dir=folder) as work:
                output = Path(work) / "report.png"
                output.write_bytes(png)
                output.replace(folder / "report.png")
        return {**spec, "digest": hashlib.sha256(png).hexdigest()}


def reviewed_png(folder, image):
    if "name" in image:
        png = figure_candidates.selected(folder, image)
    else:
        fd = os.open(folder / "report.png", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            png = f.read(figure_candidates.MAX_BYTES + 1)
    if hashlib.sha256(png).hexdigest() != image["digest"]:
        raise ValueError("確認した図が変わりました。")
    return png
