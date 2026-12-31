"""MEMORY.md の本文と管理情報を、同じロックの下で読み書きする。"""

import fcntl
import hashlib
import html
import json
import os
import secrets
import stat
import time
from contextlib import contextmanager

_SECTIONS = {
    "nickname": "呼び名",
    "preference": "返信の好み",
    "shared": "共有事項",
    "pending": "承認待ちの共有案",
}
_INVALID = "メモリーの保存形式を確認してください。"


def group(records):
    buckets = {}
    for item in records:
        key = item["team"], None if item["kind"] == "shared" else item["owner"]
        entries = buckets.setdefault(key, {})
        if item["id"] in entries:
            raise ValueError(_INVALID)
        entries[item["id"]] = item
    return buckets


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _footer(lines):
    # 本文だけは直接編集できる。管理情報の誤編集やファイルの途中切れを検出する。
    metadata = "\n".join(line for line in lines if line and line != ">" and not line.startswith("> "))
    return f"<!-- metadata: {_digest(metadata)} -->"


def _json(value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", r"\u003c").replace(">", r"\u003e")


def _render(buckets, excluded):
    sections = {key: [] for key in _SECTIONS}
    for entries in buckets.values():
        for item in entries.values():
            key = "pending" if item["status"] == "pending" else item["kind"]
            sections[key].append(item)
    lines = ["# メモリー", "", "本文を直接直すときは引用行だけを編集してください。共有事項は再承認が必要です。", ""]
    for key, title in _SECTIONS.items():
        lines.extend([f"## {title}", ""])
        for item in sections[key]:
            meta = item.copy()
            text = meta.pop("text")
            meta["text_sha256"] = _digest(text)
            channels = "、".join(item["targets"]) or "すべての研究"
            label = f'{item["team"]} / {item["owner"]} / {channels}'
            lines.extend(["### " + html.escape(" ".join(label.splitlines())), "", f"<!-- {_json(meta)} -->", ""])
            lines.extend("> " + line if line else ">" for line in text.split("\n"))
            lines.append("")
    lines.extend(["## 再検索から除外する投稿", "", "<details>", "<summary>投稿 ID</summary>", ""])
    for (team, channel), posts in excluded.items():
        lines.append("- " + _json([team, channel, posts]))
    lines.extend(["", "</details>", ""])
    lines.extend([_footer(lines), ""])
    return "\n".join(lines)


def _parse(raw):
    lines = raw.rstrip("\n").split("\n")
    if lines.pop() != _footer(lines):
        raise ValueError(_INVALID)
    records, excluded = [], {}
    body = None
    for line in lines:
        if line == ">" or line.startswith("> "):
            if body is None:
                raise ValueError(_INVALID)
            body.append(line[2:])
        elif line.startswith("<!-- "):
            item = json.loads(line[5:-4])
            body = item["text"] = []
            records.append(item)
        elif line:
            body = None
            if line.startswith("- "):
                team, channel, posts = json.loads(line[2:])
                excluded[team, channel] = posts

    changed = False
    replacing = {item.get("replaces") for item in records}
    for item in records:
        text = item["text"] = "\n".join(item["text"])
        if _digest(text) == item.pop("text_sha256"):
            continue
        if (not text.strip() or "\0" in text or len(text) > (60 if item["kind"] == "nickname" else 1000)
                or item["id"] in replacing):
            raise ValueError(_INVALID)
        # 編集前の承認ボタンや配信待ちの返信は使わせない。共有文は再承認が必要。
        changed = True
        item.update(version=item["version"] + 1, updated=int(time.time()))
        if item["kind"] == "shared":
            item.update(status="pending", approver="")
            item.setdefault("requested_by", item["owner"])
    return group(records), excluded, changed


def _private(info, expected_type):
    if (not expected_type(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
        raise PermissionError("メモリーの保存先を本人だけが読めるよう設定してください。")


def _read(directory):
    info = os.stat("MEMORY.md", dir_fd=directory, follow_symlinks=False)
    _private(info, stat.S_ISREG)
    fd = os.open("MEMORY.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, encoding="utf-8", newline="\n") as file:
        _private(os.fstat(fd), stat.S_ISREG)
        return file.read()


def _replace(directory, previous, raw):
    name = f".MEMORY.{secrets.token_hex(12)}"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(raw)
            file.flush()
            os.fsync(fd)
        # 手動編集と競合したら、読み出し時の内容で上書きしない。
        if previous is not None and _read(directory) != previous:
            raise ValueError("メモリーが変わりました。今の設定をもう一度確認してください。")
        os.replace(name, "MEMORY.md", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


@contextmanager
def open_memory(path, *, create=False, write=False):
    # 置き換え前後で同じディレクトリをロックし、プロセス間でも更新を直列化する。
    _private(path.lstat(), stat.S_ISDIR)
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        _private(os.fstat(directory), stat.S_ISDIR)
        try:
            raw = _read(directory)
        except FileNotFoundError:
            if not create:
                raise
            raw = _render({}, {})
            _replace(directory, None, raw)
        try:
            buckets, excluded, changed = _parse(raw)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ValueError(_INVALID) from exc
        if changed:
            corrected = _render(buckets, excluded)
            _replace(directory, raw, corrected)
            raw = corrected
        yield buckets, excluded
        if write and (updated := _render(buckets, excluded)) != raw:
            _replace(directory, raw, updated)
    finally:
        os.close(directory)
