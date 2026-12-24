"""実験の完了を、元の Slack スレッドに通知する。

CLI は依頼に割り当てられたディレクトリに watch.json を置く。実験の実行環境は同じ場所に
started.json と result.json を書く。assistant は実験のコマンドや PID を受け取らず、開始・終了の記録を読む。
通知先は依頼イベントから取得し、監視と通知の状態を runtime/state/experiments.json に保存する。
実験が終わったら、定型の通知は出さず、同じスレッドでターンを動かす（on_finish）。
モデルは結果を確かめて、結果・考察・次のアクションを返す（prompts.REPORT_PROMPT）。
agent-stop-experiment で止めた実験（監視フォルダに stopped.json がある）は、報告を頼まずに監視を終える。
止めたターンのモデルが、そのことを伝えているため。

終わった実験は、作業場の EXPERIMENTS.md（実験記録）に 1 節ずつ足す。スレッドをまたいでも前の実験をたどれるようにするため。
assistant は名前・スレッド・期間・終了コードを書き、結果と考察は報告のターンでモデルが書き込む。

1 つのスレッドには 1 つの実験と、その結果・考察だけをまとめる。実験を登録したスレッドで別の実験を始めるときは、
CLI が監視フォルダに new_thread.json を書き、assistant が新しいスレッドを作って続きを頼む（dispatch.open_experiment_thread）。
"""

import json
import logging
import re
import threading
import time
from functools import lru_cache
from pathlib import Path

from ...domain.experiments import Status
from ..settings.config import RUNTIME_DIR
from ..settings.contracts import LEDGER_FILE, NEW_THREAD_FILE
from . import ledger, manifests
from .experiment_state import cancel_pending, inspect_experiment, marker
from .files import file_version, write_atomic

log = logging.getLogger(__name__)

STATE_FILE = RUNTIME_DIR / "state" / "experiments.json"
DIRECTORY = ".experiments"
TITLE_LEN = 120
BRIEF_LEN = 3000

_lock = threading.Lock()


def load():
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}


@lru_cache(maxsize=1)
def _pending(version: tuple) -> dict:
    return {key: record for key, record in load().items() if not record.get("notified")}


def pending() -> dict:
    """一覧だけを再利用し、各実験の終了記録はポーリングごとに確認する。"""
    return {key: record.copy() for key, record in _pending(file_version(STATE_FILE)).items()}


def report_outcome(key: str) -> str:
    """結果の分析ができなくても監視記録から伝えられる範囲。"""
    code = load().get(key, {}).get("exit_code")
    if code is None:
        return "実験の終了コードを確認できません。"
    outcome = "正常に終了しました" if code == 0 else "異常終了しました"
    return f"実験は{outcome}（終了コード {code}）。"


def _save(records):
    write_atomic(STATE_FILE, json.dumps(records, ensure_ascii=False, indent=2) + "\n")


def _recipient(user):
    return re.fullmatch(r"[UW][A-Z0-9]+", user or "") is not None


class RegistrationError(OSError):
    """実験を照合できるまで元の依頼を保持する。"""


def watch(*, channel: str, thread_ts: str, ts: str, user: str | None, folder: Path, approval_ids: tuple[str, ...] | None = None) -> None:
    """この依頼が作った watch.json があれば、依頼者と紐づけて記録する。"""
    if not _recipient(user):
        return
    request = marker(folder, "watch.json") or {}
    name = request.get("name")
    key = f"{channel}:{thread_ts}:{ts}"
    try:
        # ラッパーが開始記録を公開した後は、名前が読めなくても再実行しない。
        launched = (folder / "started.json").exists() or (folder / "result.json").exists()
        if not launched and new_thread_request(folder):
            return
        # 準備だけでスレッドを占有しない。起動行のリダイレクトはラッパーより先に run.log を作る。
        # 復旧中など承認状況が不明な場合は、遅れて届く結果を引き続き監視する。
        if not launched and approval_ids == () and not any((folder / file).exists() for file in ("run.log", "withdrawn.json", "stopped.json")):
            return
        if not isinstance(name, str) or not (name := " ".join(name.split())[:120]):
            if not launched:
                return
            name = "名前なし"
        with _lock:
            records = load()
            previous = records.get(key)
            if previous and previous.get("notified"):
                return
            record = inspect_experiment(previous or {
                "channel": channel, "thread_ts": thread_ts, "user": user, "name": name, "folder": str(folder), "registered": time.time(),
            })
            withdrawn = (marker(folder, "withdrawn.json") or {}).get("withdrawn") is True
            if approval_ids and record["status"] == Status.PENDING:
                record["approval_ids"] = list(approval_ids)
                # 代わりの承認依頼が残る場合、古い取り下げは次のターンへ持ち越さない。
                if withdrawn:
                    (folder / "withdrawn.json").unlink(missing_ok=True)
            elif approval_ids == () and record["status"] == Status.PENDING and withdrawn:
                if cancel_pending(folder):
                    record = {"name": name, "notified": True, "status": Status.STOPPED, "exit_code": None}
            elif record["status"] != Status.PENDING and "approval_ids" in record:
                record = {field: value for field, value in record.items() if field != "approval_ids"}
            if record != previous:
                records[key] = record
                _save(records)
    except (OSError, ValueError) as error:
        raise RegistrationError("実験の監視記録を保存できません") from error


def refresh(key: str, record: dict) -> dict:
    current = inspect_experiment(record)
    if current != record:
        with _lock:
            records = load()
            if records.get(key) == record:
                records[key] = current
                _save(records)
            else:
                return records[key]
    return current


def change_progress_check(key: str, before: dict, check: dict | None) -> bool:
    """登録・確保・送信の間に対象が変わったら、古い予定を使わない。"""
    with _lock:
        records = load()
        record = records.get(key)
        if not record or record != before or record.get("notified") or record.get("delivery"):
            return False
        if inspect_experiment(record)["status"] != Status.RUNNING or (Path(record["folder"]) / "stopped.json").exists():
            return False
        if check is None:
            record.pop("progress_check", None)
        else:
            record["progress_check"] = check
        _save(records)
        return True


def withdraw_pending(thread: str, ids: set[str]) -> None:
    """最後の承認依頼を却下した実験は、開始も終了報告もしない。"""
    if not ids:
        return
    try:
        _withdraw_pending(thread, ids)
    except (OSError, ValueError):
        log.exception("could not cancel pending experiments")


def _withdraw_pending(thread, ids):
    with _lock:
        records = load()
        changed = False
        for key, record in records.items():
            pending = set(record.get("approval_ids", ()))
            if not key.startswith(thread + ":") or record.get("status") != Status.PENDING or not pending.intersection(ids):
                continue
            record["approval_ids"] = sorted(pending - ids)
            changed = True
            if not record["approval_ids"] and cancel_pending(Path(record["folder"])):
                records[key] = {"name": record["name"], "notified": True, "status": Status.STOPPED, "exit_code": None}
        if changed:
            _save(records)


def approval_origin(thread: str, approval_id: str, directory: str | None = None) -> str | None:
    # 予算の承認を起動行で求めた場合、watch.json は承認後に初めて作る。
    if directory and manifests.ID.fullmatch(f"{thread}:{Path(directory).name}"):
        return Path(directory).name
    for key, record in load().items():
        if key.startswith(thread + ":") and approval_id in record.get("approval_ids", ()):
            return key.rsplit(":", 1)[1]
    return None


def new_thread_request(folder: Path) -> tuple[str, str] | None:
    """CLI が新しいスレッドで続けたいと書いていれば (題, 引き継ぎ) を返す。"""
    request = marker(folder, NEW_THREAD_FILE, limit=BRIEF_LEN * 4 + 1024) or {}
    if request and any((folder / name).exists() for name in ("started.json", "result.json", "stopped.json")):
        return None
    title, brief = request.get("title"), request.get("brief")
    if not isinstance(title, str) or not (title := " ".join(title.split())[:TITLE_LEN]):
        return None
    # 題と引き継ぎは作業場から来るので、メンションに化けないようにする
    title = re.sub(r"<[@!#][^>]*>", "", title).strip() or "名前なし"
    brief = re.sub(r"<[@!#][^>]*>", "", brief if isinstance(brief, str) else "").strip()[:BRIEF_LEN]
    return title, brief


def handled_requests() -> set[str]:
    """再起動が続いて未完了ターンが消えたあとも、実験を履歴から再実行しない。"""
    handled = set()
    for key, record in load().items():
        if key.startswith("plan:") or record.get("status") == Status.PENDING:
            continue
        handled.add(key)
        if approval_ts := record.get("approval_ts"):
            handled.add(f"{key.rsplit(':', 1)[0]}:{approval_ts}")
    return handled


def recover(unfinished: dict[str, dict[str, dict]]) -> None:
    """元の依頼の記録が残っている間に、すでに作られた監視を保存する。"""
    for key, turns in unfinished.items():
        channel, thread_ts = key.split(":", 1)
        for ts, turn in turns.items():
            if folder := turn.get("job_dir"):
                origin = turn.get("experiment_ts") or ts
                path = Path(folder)
                try:
                    watch(channel=channel, thread_ts=thread_ts, ts=origin, user=turn.get("user"), folder=path)
                    record = load().get(f"{key}:{origin}", {})
                    if not record.get("notified") and record.get("status", Status.PENDING) == Status.PENDING:
                        if (path / "started.json").exists() or (path / "result.json").exists():
                            raise RegistrationError("実験の開始または終了記録を確認できません")
                except (OSError, ValueError) as error:
                    log.warning("experiment recovery deferred for %s (%s)", key, type(error).__name__)
                    turn["registration_pending"] = True
                    continue
                turn.pop("registration_pending", None)
                if record.get("notified") or record.get("status") in (Status.RUNNING, Status.COMPLETED, Status.FAILED, Status.STOPPED):
                    turn["monitor_only"] = True
                    if origin != ts:
                        with _lock:
                            records = load()
                            records[f"{key}:{origin}"]["approval_ts"] = ts
                            _save(records)


def stage_report(key: str, text: str, footer: str, *, blocks: tuple[dict, ...] = (), verified: bool | None = None, basis: str = "") -> None:
    """配送に失敗しても、モデルに再度報告を書かせずに済むようにする。"""
    with _lock:
        records = load()
        records[key]["report"] = {"text": text, "footer": footer}
        if verified and basis:
            records[key]["report"]["basis"] = basis
        if verified is not None:
            records[key]["report"]["verified"] = verified
        if blocks:
            records[key]["report"]["blocks"] = blocks
        _save(records)


def delivery(key: str, status: str, *, mentioned: bool | None = None, png: bool = False, figure: str = "") -> dict:
    """送信開始後の強制終了は結果不明として扱い、同じ本文を自動再送しない。"""
    with _lock:
        records = load()
        records[key]["delivery"] = status
        if mentioned is not None:
            records[key]["mentioned"] = mentioned
        if png:
            records[key]["png"] = True
            if figure and (basis := records[key].get("report", {}).get("basis")):
                records[key]["figure"] = {"id": figure, "basis": basis}
        _save(records)
        return records[key]


def mark_notified(key: str, *, manual: bool = False) -> bool:
    try:
        with _lock:
            records = load()
            record = records[key]
            records[key] = {"notified": True, **{field: record[field] for field in ("name", "status", "exit_code", "finished", "approval_ts") if field in record}}
            # 送信完了後は本文やファイル名を残さない。旧記録と手動確認を未計測として扱う。
            verified = record.get("report", {}).get("verified")
            mentioned = record.get("mentioned")
            if not manual and record.get("delivery") == "attachments" and type(verified) is bool and type(mentioned) is bool:
                records[key]["receipt"] = {"verified": verified, "mentioned": mentioned, "png": record.get("png") is True}
                if verified and record.get("status") == Status.COMPLETED and record.get("figure"):
                    records[key]["figure"] = record["figure"]
            _save(records)
    except OSError:
        log.exception("could not save experiment notification %s", key)
        return False
    return True


def append_ledger(record, name, code, stopped, link):
    """作業場の実験記録に、終わった実験の節を足す。書けなくても報告は止めない。"""
    # 監視フォルダは <作業場>/outbox/<スレッド>/.experiments/<チャンネル>/<依頼>（SlackConversation.prepare が作る）
    folder = Path(record["folder"])
    if len(folder.parents) < 5 or folder.parents[1].name != DIRECTORY or folder.parents[3].name != "outbox":
        return
    work_dir = folder.parents[4]
    if not isinstance(link, str) or not link:
        link = "（リンクなし）"
    started = time.strftime("%m/%d %H:%M", time.localtime(record["started"])) if record.get("started") else "不明"
    ended = time.strftime("%m/%d %H:%M", time.localtime(record["finished"])) if record.get("finished") else "不明"
    outcome = "止めた" if stopped else "終了結果なし" if code is None else f"終了コード {code}"
    path = work_dir / LEDGER_FILE
    reference = ""
    try:
        if key := manifests.finish(folder, record):
            reference = f"- 実行記録：`agent-experiments {key}`\n"
    except (OSError, ValueError):
        log.warning("could not save experiment manifest")
    try:
        # 結果を実験記録に書いた直後に再起動しても同じ節を増やさない。
        key = f"{folder.parent.name}:{folder.parents[2].name}:{folder.name}"
        body = f"## {ended} {name}\n- スレッド：{link}\n{reference}- 期間：{started}〜{ended}、{outcome}\n- 結果："
        ledger.append(path, key, body)
    except (OSError, ValueError):
        log.exception("could not append %s to the experiment ledger", name)
