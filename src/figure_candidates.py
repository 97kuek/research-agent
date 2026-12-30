"""承認済みの実験が figures/ に出力した静止 PNG だけを報告の候補にする。"""

import io
import os
import stat
import struct
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from PIL import Image

MAX_FILES = 4
MAX_BYTES = 5 * 1024 * 1024
MAX_TOTAL = 12 * 1024 * 1024
MAX_PIXELS = 10_000_000
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _figures(folder):
    # 各階層を開いた後はその fd を使う。列挙中に別のディレクトリへ差し替えられても追わない。
    path = folder.absolute() / "figures"
    fd = os.open(path.anchor, _DIR)
    try:
        for name in path.parts[1:]:
            if name == "..":
                raise ValueError
            child = os.open(name, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _png(directory, name, limit):
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
        return
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        if not os.path.samestat(info, os.fstat(fd)):
            return
        data = source.read(limit + 1)
        if len(data) != info.st_size or os.fstat(fd).st_nlink != 1:
            return

    return clean_png(data, limit)


def clean_png(data, limit=MAX_BYTES):
    if not 0 < len(data) <= limit:
        return
    # Pillow がメタデータを展開する前に、IHDR の寸法と末尾の IEND を確認する。
    if data[12:16] != b"IHDR" or not data.endswith(b"\0\0\0\0IEND\xaeB\x60\x82"):
        return
    width, height = struct.unpack_from(">II", data, 16)
    if max(width, height) > 8192 or width * height > MAX_PIXELS:
        return
    # verify は画素を復号しないため、検証後に同じバイト列から読み直す。
    with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
        if image.is_animated or image.size != (width, height):
            return
        image.verify()
    with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
        image.load()
        pixels = image.convert("RGBA") if "transparency" in image.info else image
        pixels.info.clear()
        output = io.BytesIO()
        pixels.save(output, format="PNG")
        if output.tell() <= limit:
            return output.getvalue()


def _valid_name(name):
    stem = name[:-4]
    return (name.lower().endswith(".png") and 1 <= len(stem) <= 64 and stem.isprintable()
            and stem == stem.strip() and not stem.startswith(".") and not any(c in stem for c in "/\\<>`@|:"))


def selected(folder, image):
    """選択後に別の候補が増えても、確認した1枚だけを同じ条件で読み直す。"""
    with _figures(folder) as directory:
        filename = image.get("filename")
        if filename is None:
            # 旧版の送信待ちには拡張子を除いた名前だけがある。
            with os.scandir(directory) as entries:
                filename = next((f for f in sorted(e.name for e in islice(entries, 32))
                                 if f[:-4] == image["name"] and _valid_name(f)), None)
        if filename and _valid_name(filename) and filename[:-4] == image["name"]:
            if data := _png(directory, filename, MAX_BYTES):
                return data
    raise ValueError("確認した画像を読み取れません。")


def collect(folder: Path) -> dict[str, bytes]:
    """実験ごとの候補名と、メタデータを除いた画像を返す。読めない候補は個別に見送る。"""
    result = {}
    remaining = MAX_TOTAL
    try:
        with _figures(folder) as directory:
            with os.scandir(directory) as entries:
                names = sorted(entry.name for entry in islice(entries, 32))
            for name in names:
                if not _valid_name(name) or any(name[:-4] == other[:-4] for other in result):
                    continue
                try:
                    data = _png(directory, name, min(MAX_BYTES, remaining))
                except (OSError, ValueError, SyntaxError, struct.error, Image.DecompressionBombError):
                    continue
                if data:
                    result[name] = data
                    remaining -= len(data)
                    if len(result) == MAX_FILES:
                        break
    except (OSError, ValueError):
        return {}
    return result
