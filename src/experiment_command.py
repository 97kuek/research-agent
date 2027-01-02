"""実験案の入力時に書式を検査し、カード作成時と開始直前に作業場も照合する。"""

import filecmp
import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path

from . import guard

_INVALID = "command を python run.py または python -m package.module の形式に直し、実験案を再送してください。"
_UNSAFE = "作業場の外、隠しファイル、リンクは実験に指定できません。"
# 同じ秒に同じ長さで編集した -m の主ファイルも、確認したソースから読み直す。
_MODULE_FLAGS = ["-B", "-X", "pycache_prefix=/dev/null"]


def recorded_argv(argv):
    """以前の実験ノートと照合するときだけ、Bot が追加したキャッシュ設定を外す。"""
    module = 3 + len(_MODULE_FLAGS)
    if argv[1:module + 1] == ["-E", "-s", *_MODULE_FLAGS, "-m"]:
        return argv[:3] + argv[module:]
    return argv


def _local(root, name):
    path = Path(name)
    if path.is_absolute():
        if not path.is_relative_to(root):
            raise ValueError(_UNSAFE)
        path = path.relative_to(root)
    current = root
    for part in path.parts:
        current /= part
        if part.startswith(".") or current.is_symlink():
            raise ValueError(_UNSAFE)
    if current.is_file() and current.stat().st_nlink != 1:
        raise ValueError(_UNSAFE)
    return current


def _python(root):
    venv = root / ".venv"
    exe = venv / "bin/python"
    if venv.is_symlink() or exe.parent.is_symlink():
        raise ValueError(_UNSAFE)
    if not exe.exists() and not exe.is_symlink():
        return sys.executable
    # venv は通常、システムまたは uv の Python へのリンク。仮想環境を選ぶため起動用のパスは解決しない。
    target = exe.resolve(strict=True)
    home = target.parent.parent
    uv = (target.parent.name == "bin" and home.name.startswith("cpython-")
          and home.parent == Path.home() / ".local/share/uv/python")
    managed = target.parent in (Path("/usr/bin"), Path("/usr/local/bin")) or uv
    if (not target.is_file() or not os.access(target, os.X_OK)
            or not (managed and re.fullmatch(r"python3(?:\.\d+t?)?", target.name)
                    or target == Path(sys.executable).resolve()
                    or target == exe and filecmp.cmp(target, sys.executable, shallow=False))):
        raise ValueError("作業場の仮想環境の Python を確認できませんでした。")
    return str(exe)


def _script(root, parts):
    if parts[1] != "-m":
        return _local(root, parts[1])
    # import して調べると、承認前にモジュール本体や __init__.py が実行される。
    module = _local(root, parts[2].replace(".", "/"))
    for package in module.relative_to(root).parents:
        if package.parts and not _local(root, package / "__init__.py").is_file():
            raise ValueError("作業場の Python パッケージを確認できませんでした。")
    if module.is_dir() and _local(root, module / "__init__.py").is_file():
        return _local(root, module / "__main__.py")
    return _local(root, module.with_suffix(".py"))


def _argument_paths(args, gpu):
    # 起動側が GPU を UUID で固定するので、プログラムから見える番号は 0。
    devices = {"device": {"cuda", "cuda:0"}, "gpu": {"0"}, "gpu-id": {"0"}} if gpu else {"device": {"cpu"}}
    for i, arg in enumerate(args):
        key, eq, value = arg.partition("=")
        flag = key.lstrip("-").replace("_", "-").lower()
        if (key in ("-c", "-m", "--") or (eq and not key.startswith("--")) or "=" in value
                or key.startswith("-") and "/" in key
                or flag in {"env", "exec", "eval", "shell", "cmd", "command", "delete", "remove", "force",
                            "overwrite", "upload", "publish", "push", "distributed", "torchrun", "deepspeed"}):
            raise ValueError(_INVALID)
        if flag in devices and key.startswith("--"):
            selected = value if eq else (args[i + 1] if i + 1 < len(args) else None)
            if selected not in devices[flag]:
                raise ValueError("実験の指定と一致する CPU または GPU 1枚だけを使えます。")
        elif (key.startswith("-") and re.search(r"gpu|device|cuda|accelerator|local-rank|visible|^g(?:$|[0-9])", flag)
              or "VISIBLE_DEVICES" in key.upper()):
            raise ValueError("GPU の割り当ては実験の設定で指定してください。")
        for item in (value if eq else key).split(","):
            if ":" in item and not (gpu and item == "cuda:0"):
                raise ValueError(_INVALID)
            yield item


def parse(command: str, gpu_index: int) -> tuple[list[str], list[str], list[str]]:
    """設定・作業場に触れず、ガード用の原形、起動形、作業場と照合する引数を返す。"""
    if not isinstance(command, str) or not command.isprintable() or not re.fullmatch(r"""[\w ./=+,:'"-]+""", command):
        raise ValueError(_INVALID)
    try:
        original = shlex.split(command)
    except ValueError:
        raise ValueError(_INVALID) from None
    if original[:2] == ["uv", "run"]:
        raise ValueError("実験の開始では uv run を使えません。環境を準備してから python で指定してください。")
    if len(original) < 2:
        raise ValueError(_INVALID)
    parts = original
    # 実験ノートからの再利用。Python 本体のパスは Bot 側で作業場と照合する。
    if original[0].startswith("/") and original[1:3] == ["-E", "-s"]:
        parts = ["python", *recorded_argv(original)[3:]]
    elif original[0] not in ("python", "python3", ".venv/bin/python"):
        raise ValueError(_INVALID)
    if len(parts) >= 3 and parts[1] == "-m":
        names = parts[2].split(".")
        if not all(name.isidentifier() for name in names) or names[0] in sys.stdlib_module_names:
            raise ValueError(_INVALID)
        args = parts[3:]
    elif len(parts) >= 2 and parts[1].endswith(".py") and not parts[1].startswith("-"):
        args = parts[2:]
    else:
        raise ValueError(_INVALID)
    return original, parts, list(_argument_paths(args, gpu_index >= 0))


def prepare(profile, model: str, command: str, gpu_index: int) -> tuple[list[str], str]:
    """起動引数と主スクリプトの SHA-256 を返す。実行・承認の消費はしない。"""
    # MCP の書式検査では Bot の .env を読み込まない。
    from .config import MODELS, PROFILES_DIR, ROOT_DIR

    if type(gpu_index) is not int or not -1 <= gpu_index <= 999 or not isinstance(model, str) or model not in MODELS:
        raise ValueError("モデルまたは GPU の指定が不正です。")
    original, parts, paths = parse(command, gpu_index)
    if not profile.research:
        raise ValueError("実験には研究用のガードが必要です。")
    if not profile.experiments:
        raise ValueError("このチャンネルでは新しい実験の開始が無効です。")
    try:
        permissions = json.loads(profile.settings)["permissions"]
        rules = guard.load_rules(PROFILES_DIR / profile.name / "guard.toml")
        if (not isinstance(permissions.get("allow"), list) or "Bash" not in permissions["allow"]
                or any(p == "Bash" or p.startswith("Bash(") for p in permissions.get("deny", []) + permissions.get("ask", []))
                or not rules):
            raise ValueError
    except (OSError, KeyError, AttributeError, TypeError, ValueError, re.error):
        raise ValueError("研究用のガードと Bash の実行権限を確認できませんでした。") from None
    try:
        root = profile.work_dir.resolve(strict=True)
        if not root.is_dir() or root != profile.work_dir or ROOT_DIR.is_relative_to(root):
            raise ValueError(_UNSAFE)
        python = _python(root)
        prefix = [python, "-E", "-s"]
        if original[0].startswith("/") and original[:3] != prefix:
            raise ValueError(_INVALID)
        if parts[0] == ".venv/bin/python" and python != str(root / parts[0]):
            raise ValueError("指定された作業場の .venv/bin/python がありません。")
        # GPU の承認だけを実験カードで扱う。入力と、起動形を戻した後の両方を調べる。
        other = [r for r in rules if not (gpu_index >= 0 and r.get("name") == "gpu")]
        if any(guard.match(text, other) for text in {command, " ".join(original), " ".join(parts)}):
            raise ValueError("ガードで禁止または個別の承認が必要な操作は、実験に含められません。")
        script = _script(root, parts)
        for path in paths:
            _local(root, path)
        if not script.is_file():
            raise ValueError("作業場にある実験用の Python ファイルを指定してください。")
        with script.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        if parts[1] == "-m":
            prefix.extend(_MODULE_FLAGS)
        return [*prefix, *parts[1:]], digest
    except (OSError, RuntimeError):
        raise ValueError("作業場の Python または実験ファイルを確認できませんでした。") from None
