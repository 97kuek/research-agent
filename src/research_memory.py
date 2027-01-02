"""研究の AGENTS.md を読み、夜間の未評価欄と承認された教訓だけを更新する。"""

import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import stat

from . import config, registry, slack_reader

LIMIT = 128 * 1024
NOTE_PAGE = 6400
FILE = "AGENTS.md"
_NIGHTLY = "## 夜間の棚卸し"
START = "<!-- research-agent:progress -->"
END = "<!-- /research-agent:progress -->"


def _read(directory):
    try:
        fd = os.open(FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("研究資料は通常ファイルだけを使えます。")
        data = f.read(LIMIT + 1)
        text = data.decode()
        if len(data) > LIMIT or slack_reader.contains_credential(text):
            raise ValueError("研究資料の大きさと非公開情報を確認してください。")
        return {FILE: text}


def _check_location(work_dir):
    root = config.ROOT_DIR.resolve()
    path = work_dir.resolve()
    if path != work_dir.absolute() or root.is_relative_to(path):
        raise ValueError("研究フォルダの参照先を確認できません。")


def written_documents(docs):
    """空欄と配布したままの雛形を、モデルへの参考資料からだけ外す。"""
    text = docs.get(FILE, "")
    if not text.strip() or text == (registry.TEMPLATES / FILE).read_text(encoding="utf-8"):
        return {}
    return {FILE: text}


def documents(work_dir):
    try:
        _check_location(work_dir)
        with registry.directory(work_dir) as directory:
            return _read(directory)
    except (OSError, RuntimeError) as exc:
        raise ValueError("研究資料を読み取れません。") from exc


def excerpt(text):
    """長いメモは問いと現在地を残し、途中の節を読める位置も示す。"""
    if len(text) <= NOTE_PAGE:
        return text
    start, end = 2200, len(text) - 900
    index = []
    for heading in re.finditer(r"^#{1,6} [^\n]+", text, re.MULTILINE):
        pos = heading.start()
        if pos >= end:
            break
        if pos < start:
            index.clear()  # 省略範囲の先頭が属する節だけ残す。
        if len(index) == 24:
            index.append("…")
            break
        index.append(f"{pos}　{heading[0][:72]}")
    marker = f"…中略（offset {start}〜{end - 1}、節の先頭は文字位置）…"
    return "\n".join([text[:start], marker, *index, text[end:]])


def read_note(notes, offset=0):
    """実験報告の冒頭で読み取った AGENTS.md の続きを返す。"""
    if FILE not in notes:
        raise ValueError("今回の研究資料を指定してください。")
    text = notes[FILE]
    page = dict(name=FILE, offset=offset, text=text[offset:offset + NOTE_PAGE])
    if offset + NOTE_PAGE < len(text):
        page["next_offset"] = offset + NOTE_PAGE
    return json.dumps(page, ensure_ascii=False)


def fingerprint(docs):
    return hashlib.sha256(json.dumps(docs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _replace(work_dir, expected, change):
    _check_location(work_dir)
    with registry.directory(work_dir) as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        docs = _read(directory)
        if fingerprint(docs) != expected:
            raise ValueError("確認中に研究資料が変わりました。")
        original = docs[FILE] if FILE in docs else (registry.TEMPLATES / FILE).read_text(encoding="utf-8")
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
                if FILE in docs:
                    info = os.stat(FILE, dir_fd=directory, follow_symlinks=False)
                    if info.st_uid != os.geteuid():
                        raise ValueError("研究資料の所有者が異なります。")
                    if info.st_gid != os.fstat(out.fileno()).st_gid:
                        os.fchown(out.fileno(), -1, info.st_gid)
                    os.fchmod(out.fileno(), info.st_mode & 0o777)
            if _read(directory) != docs or not os.path.samestat(os.fstat(directory), work_dir.lstat()):
                raise ValueError("研究資料の保存先か内容が変わりました。")
            os.replace(tmp, FILE, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(tmp, dir_fd=directory)
            except FileNotFoundError:
                pass
        return {FILE: updated}


def update_progress(work_dir, expected, note, previous):
    """前回 Bot が書いたままの範囲に限り置換する。本人の追記や修正を保護する。"""
    block = f"{START}\n**AI による整理（未評価）**\n\n{note}\n{END}"
    next_digest = previous

    def change(text):
        nonlocal next_digest
        updated = merge(text)
        if updated is None:
            return None
        if len(updated.encode()) > LIMIT:
            # 進捗欄が入らなくても、同じ評価や改善案を翌晩に繰り返さない。
            logging.getLogger(__name__).warning("研究メモの上限を超えるため、実測値の転記を見送りました。")
            return None
        next_digest = fingerprint(block)
        return updated

    def merge(text):
        if START not in text and END not in text:
            lines = text.rstrip().splitlines()
            if previous or (_NIGHTLY in lines and lines[-1] != _NIGHTLY):
                return None
            heading = "" if _NIGHTLY in lines else _NIGHTLY + "\n\n"
            return text + ("\n" if text.endswith("\n") else "\n\n") + heading + block + "\n"
        head, _, tail = text.partition(START)
        body, _, rest = tail.partition(END)
        if (text.count(START) != 1 or text.count(END) != 1 or END not in tail
                or rest.strip() or not head.endswith("\n") or head.rstrip().splitlines()[-1:] != [_NIGHTLY]
                or fingerprint(START + body + END) != previous):
            # 手動で編集した欄には触れず、本人への質問や次回の確認は続ける。
            return None
        return head + block + rest

    docs = _replace(work_dir, expected, change)
    return docs, next_digest


_LESSONS = "## 合意した教訓"
_AUTO = "## AI が整理した教訓（未評価）"
_SEAL = "<!-- research-agent:lessons "


def _standalone(lines, i):
    """空行を挟んだ子項目や補足も同じ箇条書きの一部として保護する。"""
    j = i + 1
    while j < len(lines) and not lines[j].strip():
        j += 1
    if j == len(lines) or lines[j].strip() == START:
        return True
    if j > i + 1:
        return not lines[j].startswith((" ", "\t"))
    return bool(re.match(r"(?:- |#{1,6} |`{3,}|~{3,})", lines[j]))


def _section(lines):
    """直下の単独の箇条書きだけを扱う。文面で一意に選べない項目は除く。"""
    heading = fence = None
    active = comment = False
    entries = {}
    end = len(lines)
    for i, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if comment:
            comment = "-->" not in line
            continue
        if fence:
            if fence.fullmatch(line):
                fence = None
            continue
        if match := re.match(r" {0,3}(`{3,}|~{3,})", line):
            marker = match[1]
            fence = re.compile(r" {0,3}" + marker + marker[0] + r"*[ \t]*")
            continue
        # 夜間の測定行は、見出しや箇条書きの形でも承認済みの教訓に含めない。
        if line.strip() in (_AUTO, _NIGHTLY, START):
            end = i
            break
        # コメント内の例や下線式見出しの次の節まで、変更対象に含めない。
        if "<!--" in line:
            comment = line.rfind("<!--") > line.rfind("-->")
            if line.lstrip().startswith("#"):
                active = False
            continue
        if re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", line):
            active = False
            continue
        if re.match(r" {0,3}#{1,6}(?:[ \t]|$)", line):
            active = line.rstrip() == _LESSONS
            if active:
                if heading is not None:
                    raise ValueError("教訓の見出しが複数あります。")
                heading = i
            continue
        if not active or not line.startswith("- "):
            continue
        sentence = line[2:]
        if (sentence in entries or not sentence or sentence.strip() != sentence
                or not sentence.isprintable() or not _standalone(lines, i)):
            entries[sentence] = None
        else:
            entries[sentence] = i
    if fence or comment:
        raise ValueError("コードブロックかコメントの終わりを確認できません。")
    return heading, entries, end


def lessons(docs):
    try:
        _, entries, _ = _section(docs.get(FILE, "").splitlines(keepends=True))
    except ValueError:
        return {}
    unique = (text for text, i in entries.items() if i is not None)
    return {f"L{i}": text for i, text in enumerate(unique, 1)}


def _validate_lesson(action, before, lesson):
    if (action not in ("add", "edit", "delete") or not isinstance(before, str)
            or not isinstance(lesson, str) or (action == "add") != (before == "")
            or (action == "delete") != (lesson == "")):
        raise ValueError("教訓の変更内容を確認できません。")
    if lesson and (lesson != lesson.strip() or not lesson.isprintable() or lesson.startswith(("```", "~~~"))
                   or "<!--" in lesson or "-->" in lesson
                   or slack_reader.contains_credential(lesson)):
        raise ValueError("教訓は1行の平文で指定してください。")


def _auto_block(items, nl):
    if not items:
        return ""
    body = nl.join("- " + item for item in items)
    return f"{_AUTO}{nl}{nl}{body}{nl}{_SEAL}{fingerprint(body)} -->{nl}{nl}"


def _auto_parts(text):
    """夜間の実測値の直前（まだなければ末尾）にある、Bot が書いたままの教訓だけを扱う。"""
    lines = text.splitlines(keepends=True)
    _, agreed, end = _section(lines)
    head, tail = "".join(lines[:end]), "".join(lines[end:])
    nl = "\r\n" if "\r\n" in text else "\n"
    items = []
    if _AUTO in text or _SEAL in text:
        body = tail.partition(_SEAL)[0]
        items = [line[2:] for line in body.splitlines() if line.startswith("- ")]
        block = _auto_block(items, nl)
        if (not items or len(items) != len(set(items)) or text.count(_AUTO) != 1
                or text.count(_SEAL) != 1 or not tail.startswith(block)):
            raise ValueError("未評価の教訓が手動で編集されています。")
        tail = tail[len(block):]
        if not tail:
            head = head.removesuffix(nl)
    if tail and tail.lstrip("\r\n").splitlines()[:1] != [_NIGHTLY]:
        raise ValueError("未評価の教訓の位置を確認できません。")
    return head, items, tail, nl, agreed


def auto_lessons(docs):
    try:
        _, items, *_ = _auto_parts(docs.get(FILE, ""))
    except ValueError:
        return {}
    return {f"L{i}": text for i, text in enumerate(items, 1)}


def apply_auto_lesson(work_dir, expected, action, before, lesson):
    """手書きの教訓と分けて保存する。取り消しも同じ検査を通す。"""
    _validate_lesson(action, before, lesson)

    def change(text):
        head, items, tail, nl, agreed = _auto_parts(text)
        if _AUTO in lesson or len(lesson) > 240:
            raise ValueError("未評価の教訓は240字以内の本文だけを指定してください。")
        if lesson and (lesson in agreed or lesson in items):
            raise ValueError("同じ教訓があります。")
        if before:
            if before not in items:
                raise ValueError("対象の教訓を特定できません。")
            items.remove(before)
        if lesson:
            items.append(lesson)
        if len("\n".join(items)) > 1200:
            raise ValueError("未評価の教訓が上限を超えます。")
        if items and head and not tail:
            head += nl
        return head + _auto_block(sorted(items), nl) + tail

    return _replace(work_dir, expected, change)


def apply_lesson(work_dir, expected, action, before, lesson):
    _validate_lesson(action, before, lesson)

    def change(text):
        lines = text.splitlines(keepends=True)
        heading, entries, end = _section(lines)
        if lesson and lesson in entries:
            raise ValueError("同じ教訓があります。")
        if action == "add":
            nl = "\r\n" if "\r\n" in text else "\n"
            line = "- " + lesson + nl
            if heading is None:
                prefix = (nl if lines[end - 1].endswith("\n") else nl * 2) if end else ""
                lines.insert(end, prefix + _LESSONS + nl * 2 + line + (nl if end < len(lines) else ""))
                return "".join(lines)
            pos = heading + 1
            if pos < len(lines) and not lines[pos].strip() and lines[pos].endswith("\n"):
                pos += 1
            elif pos == len(lines):
                line = (nl if lines[heading].endswith("\n") else nl * 2) + line
            if pos < len(lines) and lines[pos].strip() and not lines[pos].startswith("- "):
                line += nl
            lines.insert(pos, line)
        else:
            i = entries.get(before)
            if i is None:
                raise ValueError("対象の教訓を特定できません。")
            ending = lines[i][len("- " + before):]
            lines[i] = "- " + lesson + ending if action == "edit" else ""
        return "".join(lines)

    return _replace(work_dir, expected, change)
