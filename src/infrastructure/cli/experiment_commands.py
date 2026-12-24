"""ガードのフックが受ける、実験の一覧・照会・停止のコマンド。

`agent-experiments` は、同じチャンネルで終わっていない実験の一覧を返す（experiments.py の記録を読む）。
進み具合や終わる見込みは、モデルがログを見て確かめる。
実験 ID があれば同じチャンネル・作業場で記録を照会し、2件なら条件の差分も返す。
`agent-stop-experiment <監視フォルダ>` は、同じチャンネルの実験を止める。実験ラッパーが渡す目印の環境変数
（AGENT_EXPERIMENT_RESULT）を持つプロセスに SIGTERM を送り、監視フォルダに stopped.json を書く。
assistant はこの実験を失敗として報告しない。

ガードのフックから使うので、標準ライブラリだけで書く。
"""

import json
import os
import re
import shlex
import signal
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ...domain.experiments import Status, activity
from ...domain.review import evidence, find_entries, review_version
from ...domain.verification import check
from ..settings.contracts import EXPERIMENT_DIR_ENV, NEW_THREAD_FILE
from ..storage import ledger, manifests, overview
from ..storage.approvals import RUNTIME_DIR
from ..storage.experiment_state import inspect_experiment, marker
from ..storage.files import append_json, read_note

EXPERIMENTS_FILE = RUNTIME_DIR / "state" / "experiments.json"
# 実験の終了見込みと同じ時刻で、開始と進捗確認の基準をモデルに渡す。
JST = ZoneInfo("Asia/Tokyo")
LIST_COMMAND = re.compile(r"^\s*agent-experiments\s*$")
STOP_COMMAND = re.compile(r"^\s*agent-stop-experiment(\s|$)")
STOPPED_FILE = "stopped.json"
MARKER_ENV = "AGENT_EXPERIMENT_RESULT"


def _format(epoch):
    return datetime.fromtimestamp(epoch, JST).strftime("%m/%d %H:%M %Z")


def _records():
    try:
        return json.loads(EXPERIMENTS_FILE.read_text())
    except FileNotFoundError:
        return {}


def _thread_records(thread):
    # 通知済みの記録には channel 等が残らないため、実験 ID で照合する。
    return {key: value for key, value in _records().items() if key.startswith(thread + ":")}


def launch_conflict(thread: str, result: str) -> str | None:
    """監視先とスレッドを照合し、同じ実験の続行・やり直しだけを通す。"""
    from ..settings import prompts

    folder = Path(os.environ.get(EXPERIMENT_DIR_ENV, ""))
    if (not folder.is_absolute() or len(folder.parents) < 3 or f"{folder.parent.name}:{folder.parents[2].name}" != thread
            or result != f'"${EXPERIMENT_DIR_ENV}/result.json"' and result.strip("'\"") != str(folder / "result.json")):
        return '今回の監視フォルダを使い、agent-experiments --help の起動手順を確認する。'
    if (folder / NEW_THREAD_FILE).exists():
        return "引き継ぎ依頼があるため、ここでは起動しない。"
    records = _thread_records(thread)
    records.pop(f"{thread}:{folder.name}", None)  # 同じ依頼の承認・復旧
    if not records:
        return None

    conflict = "このスレッドには既に実験があるため起動しなかった。\n" + prompts.NEW_THREAD_HINT
    conditions = (marker(folder, "watch.json") or {}).get("conditions", {})
    parent = conditions.pop("rerun_of", None) if isinstance(conditions, dict) else None
    if not isinstance(parent, str) or parent not in records or not manifests.ID.fullmatch(parent):
        return conflict
    if not records[parent].get("notified") or records[parent].get("exit_code") is None:
        return "再実行元の終了結果が確定していない。再起動せず状況を確認する。"
    original = marker(folder.parent / parent.rsplit(":", 1)[1], "watch.json")
    saved = original.get("conditions", {}) if original else None
    if not isinstance(saved, dict) or conditions != {k: v for k, v in saved.items() if k != "rerun_of"}:
        return conflict
    return None


def running_experiments(channel: str) -> list[tuple[str, float, str, str, str | None]]:
    """同じチャンネルで、終了コードがまだ書かれていない実験を [(名前, 開始または登録時刻, スレッド, フォルダ, 稼働状態)] で返す。"""
    try:
        records = _records()
    except (OSError, ValueError):
        return []
    found = []
    for record in records.values():
        if record.get("notified") or record.get("channel") != channel or not record.get("folder"):
            continue
        folder = Path(record["folder"])
        record = inspect_experiment(record)
        if record["status"] not in (Status.PENDING, Status.RUNNING):
            continue
        started = record.get("started") or record.get("registered")
        if started is None:
            try:
                started = (folder / "watch.json").stat().st_mtime
            except OSError:
                continue
        found.append((record.get("name", ""), started, record.get("thread_ts", ""), str(folder), activity(record)))
    return sorted(found, key=lambda item: item[1])


def describe_running(channel: str, now: float | None = None) -> str:
    now = now or time.time()
    if not (found := running_experiments(channel)):
        return "このチャンネルで終わっていない実験はない。"
    lines = [f"{_format(now)} 時点でこのチャンネルで終わっていない実験（開始・登録順）:"]
    for name, started, thread_ts, folder, status in found:
        if status != Status.RUNNING:
            label = "開始待ち" if status == Status.PENDING else "起動未確認（承認待ちの記録なし。再実行せず確認）"
            lines.append(f"- {name}: {label}。スレッド {thread_ts}。監視フォルダ {folder}")
            continue
        elapsed = int(now - started)
        minutes, seconds = divmod(elapsed, 60)
        duration = f"{elapsed / 3600:.1f} 時間" if minutes >= 60 else f"{minutes}分{seconds}秒"
        lines.append(f"- {name}: {_format(started)} に開始、{duration}経過。スレッド {thread_ts}。監視フォルダ {folder}")
    return "\n".join(lines)


def stop_experiment(channel: str, folder: str) -> str:
    """同じチャンネルで本人が開始した実験に停止を要求する。"""
    try:
        records = _records()
    except (OSError, ValueError):
        records = {}
    folder = os.path.normpath(folder.rstrip("/")) if folder.startswith("/") else ""
    owner = os.environ.get("AGENT_USER")
    if not owner or not any(record.get("channel") == channel and record.get("user") == owner
                            and not record.get("notified") and record.get("folder") == folder
               for record in records.values()):
        return "このチャンネルで依頼者本人が開始した実験の監視フォルダではない。`agent-experiments` で確かめる。"
    path = Path(folder)
    if (path / "result.json").exists():
        return "この実験はもう終わっている。"
    if not (pids := experiment_processes(str(path / "result.json"))):
        return "この実験のプロセスが見つからない（目印を渡す前のラッパーで始めた実験か、別のマシンの実験）。管理者に終了状況の確認を依頼する。"
    (path / STOPPED_FILE).write_text(json.dumps({"stopped": time.time()}) + "\n")
    signaled = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            signaled += 1
        except (ProcessLookupError, PermissionError):
            pass
    if not signaled:
        (path / STOPPED_FILE).unlink(missing_ok=True)
        return "停止要求を送れませんでした。終了状況を確認してください。"
    return f"{signaled} 個のプロセスに停止を要求しました。終了は未確認です。agent-experiments で確認できます。"


def experiment_processes(result: str | Path, proc: Path = Path("/proc")) -> list[int]:
    """実験ラッパーが目印を渡したプロセスの番号を返す。読めないプロセスは飛ばす。"""
    prefix, target = f"{MARKER_ENV}=".encode(), os.path.normpath(result)
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            environ = (entry / "environ").read_bytes()
        except OSError:
            continue
        if any(item.startswith(prefix) and os.path.normpath(os.fsdecode(item[len(prefix):])) == target
               for item in environ.split(b"\0")):
            found.append(int(entry.name))
    return found


def answer(command: str, thread: str, work: Path | None = None) -> str | None:
    """agent-experiments・agent-stop-experiment なら、実行して結果の文を返す。ほかのコマンドなら None。"""
    channel = thread.split(":", 1)[0]
    if LIST_COMMAND.match(command):
        return describe_running(channel)
    if command.strip().startswith("agent-experiments "):
        try:
            keys = shlex.split(command)[1:]
            if len(keys) == 2 and keys[0] == "--check":
                return json.dumps(check(json.loads(keys[1])), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, ArithmeticError, RecursionError):
            return "照合できません。実験設計スキルの入力形式と、未確認の値がないか確認してください。"
        if keys[:1] == ["--help"]:
            if len(keys) != 1:
                return "起動手順は Bash に `agent-experiments --help` の1行だけを渡して取得してください。"
            from ..settings import prompts

            records = _thread_records(thread)
            if records:
                return (f"このスレッドの直近の実験 ID は {next(reversed(records))}。終了済みも含む。\n"
                        + prompts.NEW_THREAD_HINT + "\n\n" + prompts.EXPERIMENT_INSTRUCTIONS)
            return prompts.EXPERIMENT_INSTRUCTIONS
        if work and keys == ["--review"]:
            try:
                entries = evidence(ledger.read(work), channel, None)
                snapshot = read_note(work / "RESEARCH.md"), read_note(work / "AGENTS.md")
                if journal := os.environ.get("AGENT_LOOKUP"):
                    append_json(Path(journal), {"review": review_version(snapshot, entries)})
                return json.dumps({"experiments": entries}, ensure_ascii=False)
            except (OSError, ValueError):
                return "振り返りの資料を取得できません。実験記録と研究メモを確認してください。"
        if work and keys[:1] == ["--compare"]:
            try:
                return json.dumps(overview.compare(work, channel, keys[1:]), ensure_ascii=False)
            except (ValueError, OSError):
                return "比較できません。同じチャンネルの実験記録にある異なる実験 ID を2〜12件指定してください。"
        if work and len(keys) == 2 and keys[0] == "--find":
            try:
                return json.dumps(find_entries(ledger.read(work), channel, keys[1]), ensure_ascii=False)
            except (OSError, ValueError):
                return "実験記録を検索できません。検索語と EXPERIMENTS.md を確認してください。"
        if not work or len(keys) not in (1, 2):
            return "使い方: agent-experiments 実験ID [比較先ID]"
        records = []
        for key in keys:
            record = manifests.lookup(work, channel, key)
            if not record:
                return "このチャンネルの作業場で実行履歴を確認できません。EXPERIMENTS.md も確認してください。"
            records.append(record)
        data = {"runs": records}
        if len(records) == 2:
            data["changes"] = manifests.difference(*records)
        return json.dumps(data, ensure_ascii=False)
    if not STOP_COMMAND.match(command):
        return None
    try:
        args = shlex.split(command)[1:]
    except ValueError:
        args = []
    if len(args) != 1:
        return "使い方: agent-stop-experiment <監視フォルダ>"
    return stop_experiment(channel, args[0])
