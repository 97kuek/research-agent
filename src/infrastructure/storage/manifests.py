"""実験開始時の観測と申告を区別し、同じ監視フォルダの結果に結び付ける。"""

import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

from ...domain.review import UnverifiedMeasurement
from ...domain.verification import measurements
from .experiment_state import inspect_experiment, marker
from .files import write_atomic

FILE = "manifest.json"
ID = re.compile(r"[A-Z][A-Z0-9]{1,30}:\d{1,16}\.\d{1,9}:\d{1,16}\.\d{1,9}")
HASH = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"v?\d{1,12}(?:[.-]\d{1,12}){0,4}|[0-9a-f]{40}|[0-9a-f]{64}")
MAX_FILE = 4 * 1024 * 1024


def _git(*args):
    try:
        return subprocess.check_output(  # noqa: S603
            ["/usr/bin/git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            stderr=subprocess.DEVNULL, timeout=2,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _contents(root, relative, extensions):
    path = root / relative
    if path.suffix not in extensions or not path.is_relative_to(root):
        return None
    if any(part.startswith(".") for part in path.relative_to(root).parts):
        return None
    try:
        if path.resolve() != path:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_FILE:
                data = source.read(MAX_FILE + 1)
                if len(data) <= MAX_FILE:
                    return data
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _digest(root, relative, extensions):
    data = _contents(root, relative, extensions)
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _fingerprint(work, path, extensions, kind, commit):
    """実行した内容がコミット内の同じファイルと一致するときだけ復元先を示す。"""
    data = _contents(work, path, extensions)
    if data is None:
        return {}
    fields = {kind + "_sha256": hashlib.sha256(data).hexdigest()}
    if commit:
        relative = (work / path).relative_to(work)
        oid = _git("rev-parse", "--verify", f"{commit.decode('ascii')}:./{relative}")
        if oid:
            algorithm = "sha256" if len(commit) == 64 else "sha1"
            digest = hashlib.new(algorithm, f"blob {len(data)}\0".encode(), usedforsecurity=False)
            digest.update(data)
            if digest.hexdigest().encode() == oid:
                fields[kind + "_blob"] = digest.hexdigest()
    return fields


def _declared(raw, channel):
    if not isinstance(raw, dict):
        return {}
    fields = {}
    for key in ("dataset_version", "model_version"):
        value = raw.get(key)
        if isinstance(value, str) and VERSION.fullmatch(value):
            fields[key] = value
    for key in ("seed", "batch_size", "epochs"):
        value = raw.get(key)
        if type(value) is int and 0 <= value < 2**64:
            fields[key] = value
    for key in ("learning_rate", "budget_usd"):
        value = raw.get(key)
        if type(value) in (int, float) and 0 <= value < 1e12 and math.isfinite(value):
            fields[key] = value
    parent = raw.get("rerun_of")
    if isinstance(parent, str) and ID.fullmatch(parent) and parent.startswith(channel + ":"):
        fields["rerun_of"] = parent
    return fields


def _observed(raw):
    fields = {}
    if not isinstance(raw, dict):
        return fields
    for key in ("commit", "script_blob", "config_blob", "script_sha256", "config_sha256", "uv_lock_sha256"):
        value = raw.get(key)
        is_git = key == "commit" or key.endswith("_blob")
        if isinstance(value, str) and (HASH.fullmatch(value) or is_git and re.fullmatch("[0-9a-f]{40}", value)):
            fields[key] = value
    if isinstance(raw.get("python"), str) and re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,3}", raw["python"]):
        fields["python"] = raw["python"]
    if type(raw.get("dirty")) is bool:
        fields["dirty"] = raw["dirty"]
    if raw.get("machine") in ("x86_64", "aarch64", "ppc64le", "riscv64"):
        fields["machine"] = raw["machine"]
    for k in ("seed", "batch_size", "epochs"):
        if type(raw.get(k)) is int and 0 <= raw[k] < 2**64:
            fields[k] = raw[k]
    return fields


def _id(folder):
    return f"{folder.parent.name}:{folder.parents[2].name}:{folder.name}"


def _save(folder, data):
    write_atomic(folder / FILE, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def capture(folder: Path, argv: list[str]) -> None:
    """起動権を取得したラッパーだけが呼ぶ。引数、環境変数、ファイル名や内容は保存しない。"""
    if (len(folder.parents) < 5 or not ID.fullmatch(_id(folder)) or folder.parents[1].name != ".experiments"
            or folder.parents[3].name != "outbox" or any(p.is_symlink() for p in (folder, *folder.parents[:4]))):
        return
    work = Path.cwd()
    facts = {"machine": os.uname().machine}
    commit = _git("rev-parse", "--verify", "HEAD")
    if commit:
        facts["commit"] = commit.decode("ascii", "ignore")
        status = _git("status", "--porcelain", "--untracked-files=normal", "--", ".", ":(exclude)outbox", ":(exclude).research-agent-ledger.lock")
        if status is not None:
            facts["dirty"] = bool(status)
    # 直接指定されたスクリプトだけ。シェル文字列の再解釈や任意の設定ファイルの解析はしない。
    if len(argv) >= 2 and re.fullmatch(r"python[0-9.]*|bash|sh", Path(argv[0]).name) and not argv[1].startswith("-"):
        facts.update(_fingerprint(work, argv[1], {".py", ".sh"}, "script", commit))
        if Path(argv[0]).name.startswith("python"):
            facts["uv_lock_sha256"] = _digest(work, "uv.lock", {".lock"})
            # 別の実行ファイルをバージョン確認のために起動しない。
            binary = shutil.which(argv[0])
            if binary and os.path.realpath(binary) == os.path.realpath(sys.executable):
                facts["python"] = ".".join(map(str, sys.version_info[:3]))
        for i, arg in enumerate(argv[2:], start=2):
            key, sep, value = arg.partition("=")
            if not sep:
                value = argv[i + 1] if i + 1 < len(argv) else ""
            if key in ("--seed", "--epochs", "--batch-size", "--batch_size") and re.fullmatch("[0-9]{1,20}", value):
                facts[key[2:].replace("-", "_")] = int(value)
            if key == "--config":
                facts.pop("config_blob", None)
                facts.pop("config_sha256", None)
                facts.update(_fingerprint(work, value, {".json", ".yaml", ".yml", ".toml"}, "config", commit))
    watch = marker(folder, "watch.json") or {}
    _save(folder, {"schema": 1, "id": _id(folder), "observed": _observed(facts), "declared": _declared(watch.get("conditions"), folder.parent.name)})


def finish(folder: Path, record: dict) -> str | None:
    """通知を再試行しても確定済みの条件・成果物を取り直さない。旧形式は取得できた結果だけ残す。"""
    key = _id(folder)
    if not ID.fullmatch(key) or any(p.is_symlink() for p in (folder, *folder.parents[:4])):
        return None
    if record.get("channel") != folder.parent.name or record.get("thread_ts") != folder.parents[2].name:
        return None
    saved = marker(folder, FILE) or {}
    if saved.get("id") != key or saved.get("schema") != 1:
        saved = {}
    if "result" not in saved:
        result = {"status": record["status"], "exit_code": record["exit_code"], "started": record.get("started")}
        if record["exit_code"] is not None:
            try:
                result["result_mtime"] = (folder / "result.json").lstat().st_mtime
            except OSError:
                pass
        if digest := _digest(folder, "metrics.json", {".json"}):
            result["metrics_sha256"] = digest
        result["files"] = [p.name for p in (folder / "run.log", folder / "metrics.json", folder / "artifacts")
                           if not p.is_symlink() and (p.is_dir() if p.name == "artifacts" else p.is_file())]
        _save(folder, {"schema": 1, "id": key, "observed": _observed(saved.get("observed")),
                       "declared": _declared(saved.get("declared"), folder.parent.name), "result": result})
    return key


def lookup(work: Path, channel: str, key: str, *, claims: str = "") -> dict | None:
    if not ID.fullmatch(key) or not key.startswith(channel + ":"):
        return None
    _, thread, request = key.split(":")
    folder = work / "outbox" / thread / ".experiments" / channel / request
    saved = marker(folder, FILE)
    if saved is None and not os.path.lexists(folder / FILE):
        saved = {}
    elif not saved or saved.get("schema") != 1 or saved.get("id") != key:
        return None
    facts = _observed(saved.get("observed"))
    declared = _declared(saved.get("declared"), channel)
    result = saved.get("result") or {}
    if not isinstance(result, dict):
        return None
    outcome = {}
    # 旧版は終了時の manifest がない。監視と同じ判定を使い、今の条件や測定値を遡って認定しない。
    if "result" not in saved and not any(p.is_symlink() for p in (folder, *folder.parents[:4])):
        state = inspect_experiment({"folder": str(folder)})
        if state["status"] in ("completed", "failed", "stopped"):
            result = state
            outcome["source"] = "markers"
    if not saved and not outcome:
        return None
    if result.get("status") in ("completed", "failed", "stopped"):
        outcome["status"] = result["status"]
    for k in ("exit_code", "started", "result_mtime"):
        v = result.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 2**34:
            outcome[k] = v
    if isinstance(result.get("metrics_sha256"), str) and HASH.fullmatch(result["metrics_sha256"]):
        outcome["metrics_sha256"] = result["metrics_sha256"]
        data = _contents(folder, "metrics.json", {".json"})
        outcome["metrics_match"] = data is not None and hashlib.sha256(data).hexdigest() == outcome["metrics_sha256"]
        if data and outcome["metrics_match"] and (values := measurements(claims)):
            try:
                metrics = json.loads(data, parse_float=Decimal, parse_int=Decimal)
            except (ValueError, RecursionError, ArithmeticError) as error:
                raise ValueError("測定ファイルを読めません") from error
            if isinstance(metrics, dict):
                for name, number in values:
                    if name in metrics and (not isinstance(metrics[name], Decimal) or metrics[name] != number):
                        raise UnverifiedMeasurement("測定ファイルの指標と一致しません")
    if isinstance(result.get("files"), list):
        outcome["files"] = [f for f in ("run.log", "metrics.json", "artifacts") if f in result["files"]]
    missing = [k for k in ("commit", "dirty", "script_sha256", "config_sha256", "seed", "dataset_version", "model_version")
               if k not in facts and k not in declared]
    if facts.get("dirty"):
        missing.append("uncommitted_changes")
    if "metrics_sha256" not in outcome:
        missing.append("metrics_sha256")
    elif not outcome["metrics_match"]:
        missing.append("original_metrics")
    conflicts = sorted(k for k in facts.keys() & declared.keys() if facts[k] != declared[k])
    return {"id": key, "observed": facts, "declared": declared, "result": outcome, "missing": missing, "conflicts": conflicts}


def difference(left, right):
    changes = {}
    for group in ("observed", "declared"):
        a, b = left[group], right[group]
        for key in sorted(a.keys() | b.keys()):
            if a.get(key) != b.get(key) and key != "rerun_of":
                changes[f"{group}.{key}"] = [a.get(key), b.get(key)]
    return changes
