"""作業場の研究資料を読み、本人の決定を保って現在地と承認された教訓だけを書く。"""

import fcntl
import hashlib
import json
import os
import secrets
import stat

from . import config, registry, slack_reader

LIMIT = 128 * 1024
START = "<!-- research-agent:progress -->"
END = "<!-- /research-agent:progress -->"


def _read(directory):
    result = {}
    for name in ("AGENTS.md", "RESEARCH.md"):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("研究資料は通常ファイルだけを使えます。")
            data = f.read(LIMIT + 1)
            text = data.decode()
            if len(data) > LIMIT or slack_reader.contains_credential(text):
                raise ValueError("研究資料の大きさと非公開情報を確認してください。")
            result[name] = text
    return result


def _check_location(work_dir):
    root = config.ROOT_DIR.resolve()
    path = work_dir.resolve()
    if path != work_dir.absolute() or root.is_relative_to(path):
        raise ValueError("研究フォルダの参照先を確認できません。")


def documents(work_dir):
    try:
        _check_location(work_dir)
        with registry.directory(work_dir) as directory:
            return _read(directory)
    except (OSError, RuntimeError) as exc:
        raise ValueError("研究資料を読み取れません。") from exc


def fingerprint(docs):
    return hashlib.sha256(json.dumps(docs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _replace(work_dir, expected, name, change):
    _check_location(work_dir)
    with registry.directory(work_dir) as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        docs = _read(directory)
        if fingerprint(docs) != expected:
            raise ValueError("確認中に研究資料が変わりました。")
        original = docs[name] if name in docs else (registry.TEMPLATES / name).read_text(encoding="utf-8")
        updated = change(original)
        if updated is None:
            return docs
        data = updated.encode()
        if len(data) > LIMIT:
            raise ValueError("研究資料が上限を超えます。")
        tmp = ".review-" + secrets.token_hex(12)
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                if name in docs:
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if info.st_uid != os.geteuid():
                        raise ValueError("研究資料の所有者が異なります。")
                    if info.st_gid != os.fstat(out.fileno()).st_gid:
                        os.fchown(out.fileno(), -1, info.st_gid)
                    os.fchmod(out.fileno(), info.st_mode & 0o777)
            if _read(directory) != docs or not os.path.samestat(os.fstat(directory), work_dir.lstat()):
                raise ValueError("研究資料の保存先か内容が変わりました。")
            os.replace(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(tmp, dir_fd=directory)
            except FileNotFoundError:
                pass
        return {**docs, name: data.decode()}


def update_progress(work_dir, expected, note, previous):
    """前回 Bot が書いたままの範囲に限り置換する。本人の追記や修正を保護する。"""
    block = f"{START}\n**AI による整理（未評価）**\n\n{note}\n{END}"

    def change(text):
        if START not in text and END not in text:
            return text + "\n\n" + block + "\n"
        head, _, tail = text.partition(START)
        body, _, rest = tail.partition(END)
        if (text.count(START) != 1 or text.count(END) != 1 or END not in tail
                or fingerprint(START + body + END) != previous):
            # 手動で編集した欄には触れず、本人への質問や次回の確認は続ける。
            return None
        return head + block + rest

    docs = _replace(work_dir, expected, "RESEARCH.md", change)
    return docs, fingerprint(block) if block in docs.get("RESEARCH.md", "") else previous


def append_lesson(work_dir, expected, lesson):
    def change(text):
        line = "- " + lesson
        if line in text.splitlines():
            return text
        header = "## 合意した教訓"
        if header not in text.splitlines():
            return text.rstrip() + "\n\n" + header + "\n\n" + line + "\n"
        lines = text.splitlines(keepends=True)
        start = next(i for i, title in enumerate(lines) if title.rstrip() == header)
        lines.insert(start + 1, "\n" + line + "\n")
        return "".join(lines)

    return _replace(work_dir, expected, "AGENTS.md", change)
