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
def _directory(path):
    # 各階層を開いた後はその fd を使う。列挙中に別のディレクトリへ差し替えられても追わない。
    path = path.absolute()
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


def collect(folder: Path) -> dict[str, bytes]:
    """実験ごとの候補名と、メタデータを除いた画像を返す。読めない候補は個別に見送る。"""
    return _collect(folder / "figures")


def attachments(folder: Path, files: list[Path]) -> dict[str, bytes]:
    """報告書には元のスレッドに添付する PNG だけを使う。"""
    return _collect(folder, [path.name for path in files if path.parent == folder])


def _collect(folder, names=None):
    result = {}
    remaining = MAX_TOTAL
    try:
        with _directory(folder) as directory:
            use_filename = names is not None
            if names is None:
                with os.scandir(directory) as entries:
                    names = sorted(entry.name for entry in islice(entries, 32))
            for name in names:
                stem = name[:-4]
                if (not name.lower().endswith(".png") or not 1 <= len(stem) <= 64 or not stem.isprintable()
                        or stem != stem.strip() or stem.startswith(".") or stem in result
                        or any(c in stem for c in "/\\<>`@|:")):
                    continue
                try:
                    data = _png(directory, name, min(MAX_BYTES, remaining))
                except (OSError, ValueError, SyntaxError, struct.error, Image.DecompressionBombError):
                    continue
                if data:
                    result[name if use_filename else stem] = data
                    remaining -= len(data)
                    if len(result) == MAX_FILES:
                        break
    except (OSError, ValueError):
        return {}
    return result
