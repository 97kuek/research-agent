"""Slack への接続前に設定を診断し、起動した Bot の異常終了を監視する。"""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import deployment

ROOT = Path(__file__).resolve().parents[1]
CONFIG_ERROR = os.EX_CONFIG


def _available(args, env):
    """診断に CLI の出力（アカウント名や秘密情報を含み得る）を取り込まない。"""
    try:
        return subprocess.run(args, env=env, timeout=10, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _writable(path):
    # 初回のフォルダは招待まで作らない。作成可能な親があるか調べる。
    if path.resolve() != path.absolute():
        return False
    while not path.exists():
        path = path.parent
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


def check(config, *, detailed=False):
    """起動に必要な条件と、任意機能の利用可否を分ける。Slack への通信は行わない。"""
    errors = []
    if config.ENV_FILE.exists() and config.ENV_FILE.stat().st_mode & 0o077:
        errors.append("config/.env の読み取り権限を制限してください（chmod 600 config/.env）。")
    for key, prefix in (("SLACK_BOT_TOKEN", "xoxb-"), ("SLACK_APP_TOKEN", "xapp-")):
        token = getattr(config, key)
        if not token.startswith(prefix) or not re.fullmatch(r"[a-zA-Z0-9-]+", token[len(prefix):]):
            errors.append(f"config/.env の {key} に {prefix} から始まる値を保存してください。")
    users, admins = config.ALLOWED_USER_IDS, config.ADMIN_USER_IDS
    if not users or any(not re.fullmatch("[UW][A-Z0-9]+", uid) for uid in users | admins):
        errors.append("ALLOWED_USER_IDS と ADMIN_USER_IDS には Slack のメンバー ID を指定してください。")
    if not users & admins:
        message = "最初の管理者の ID を ALLOWED_USER_IDS と ADMIN_USER_IDS の両方に指定してください。"
        if config.ADMIN_CHANNEL_ID:
            print("注意　" + message)
        else:
            errors.append(message)
    try:
        ZoneInfo(config.SCHEDULE_TIMEZONE)
    except (ValueError, ZoneInfoNotFoundError):
        errors.append("SCHEDULE_TIMEZONE に Asia/Tokyo などの地域名を指定してください。")
    if config.TIMEOUT_SEC <= 0:
        errors.append("CLAUDE_TIMEOUT_SEC に正の秒数を指定してください。")
    for path, label in ((config.RUNTIME_DIR, "runtime"), (config.WORK_DIR, "CLAUDE_WORK_DIR"),
                        (config.RESEARCH_ROOT, "RESEARCH_ROOT")):
        if not _writable(path):
            errors.append(f"{label} の実体と書き込み権限を確認してください。")
    if config.RESEARCH_ROOT.resolve().is_relative_to(config.ROOT_DIR):
        errors.append("RESEARCH_ROOT はリポジトリの外に指定してください。")
    if not config.SETTINGS_FILE.is_file():
        errors.append("CLAUDE_SETTINGS の設定ファイルを確認してください。")
    installed = False
    for provider, name, binary, login in (("codex", "Codex", config.CODEX_BIN, ["login", "status"]),
                                           ("claude", "Claude Code", config.CLAUDE_BIN, ["auth", "status"])):
        if not shutil.which(binary):
            continue
        installed = True
        if detailed:
            if _available([binary, *login], config.CLI_ENV):
                print(f"{name}　ログイン済み")
            elif provider == config.MODELS[config.DEFAULT_MODEL]["provider"]:
                errors.append(f"初期モデルに使う {name} にログインしてください。")
            else:
                print(f"注意　{name} を使う場合はログインしてください。")
    if not installed:
        errors.append("Codex CLI または Claude Code をインストールしてログインしてください。")
    if detailed:
        print(f"初期モデル　研究 {config.DEFAULT_MODEL} ／ 管理 {config.ADMIN_MODEL}")
        isolated = _available(["/usr/bin/bwrap", "--ro-bind", "/", "/", "--unshare-pid",
                               "--proc", "/proc", "--", "/usr/bin/true"], config.CLI_ENV)
        if not isolated:
            memory = config.RUNTIME_DIR / "memory"
            if memory.exists() and any(memory.iterdir()):
                errors.append("既存のメモリーを保護するため、bubblewrap の実行権限を確認してください。")
            else:
                print("注意　メモリーと実験の作図には bubblewrap が必要です。")
        if not shutil.which("libreoffice"):
            print("注意　Office 文書の PDF 変換には LibreOffice が必要です。")
    for error in errors:
        print("要修正　" + error)
    if detailed and not errors:
        print("基本設定を確認しました。Slack との接続は起動時、モデルの応答は招待時に確認します。")
    return not errors


def _worker(detailed):
    try:
        from . import config
        if not check(config, detailed=detailed):
            return CONFIG_ERROR
    except (KeyError, ValueError, OSError, RuntimeError):
        print("config/.env の必須項目、秒数、フォルダの設定を確認してください。")
        return CONFIG_ERROR
    if detailed:
        return 0

    from slack_bolt.error import BoltError
    from slack_sdk.errors import SlackApiError
    from .slack_delivery import slack_configuration_error

    try:
        from . import bot
        bot.main()
    except (SlackApiError, BoltError) as exc:
        # Bolt は初回の auth.test エラーを BoltError で包む。
        error = exc if isinstance(exc, SlackApiError) else exc.__context__
        if isinstance(error, SlackApiError) and not slack_configuration_error(error):
            print("Slack に接続できませんでした。")
            return 1
        print("Slack の接続設定を確認してください。トークンの種類・アプリ・権限を照合してください。")
        return CONFIG_ERROR
    except (RuntimeError, ValueError) as exc:
        print(f"起動を停止しました（{type(exc).__name__}）。二重起動、保存先とメモリーの状態を確認してください。")
        return CONFIG_ERROR
    return deployment.RESTART if deployment.requested.is_set() else 0


def _open_log():
    runtime = ROOT / "runtime"
    if not _writable(runtime):
        raise PermissionError
    runtime.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(runtime / "bot.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "a", encoding="utf-8", buffering=1)


def _serve():
    """子だけが Slack に接続する。停止指示、設定エラー、正常終了では再起動しない。"""
    try:
        log = _open_log()
    except (OSError, RuntimeError):
        print("runtime と bot.log の保存先や権限を確認してください。")
        return CONFIG_ERROR
    with log:
        verifying = None
        while True:
            stopping = False
            with subprocess.Popen([sys.executable, "-I", "-u", "-m", "src.startup", "--worker"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace") as child:
                def stop(signum, frame):
                    nonlocal stopping
                    stopping = True
                    child.terminate()
                previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
                timer = None
                if verifying:
                    timer = threading.Timer(90, child.terminate)
                    timer.start()
                try:
                    for line in child.stdout:
                        if verifying and line.rstrip().endswith(" INFO src.bot Slack Socket Mode hello received"):
                            timer.cancel()
                            verifying = None
                        log.write(line)
                        print(line, end="", flush=True)
                    code = child.wait()
                finally:
                    if timer:
                        timer.cancel()
                    for sig, handler in previous.items():
                        signal.signal(sig, handler)
            if stopping:
                return 0
            if verifying:
                try:
                    deployment.restore(verifying)
                except Exception as exc:
                    log.write(f"本番更新後に旧版へ戻せませんでした（{type(exc).__name__}）。作業状態を確認してください。\n")
                    return CONFIG_ERROR
                verifying = None
                log.write("Slack に再接続できず、旧版を起動します。\n")
                continue
            if code == deployment.RESTART:
                try:
                    verifying = deployment.switch()
                except Exception as exc:
                    log.write(f"本番更新を停止しました（{type(exc).__name__}）。現在の版を起動します。\n")
                continue
            if code in (-signal.SIGTERM, -signal.SIGHUP, -signal.SIGINT):
                return 0
            if code in (0, CONFIG_ERROR):
                return code
            log.write(f"{time.strftime('%F %T')} Bot が終了しました（{code}）。10秒後に再起動します。\n")
            time.sleep(10)


def main():
    parser = argparse.ArgumentParser(description="Research Agent を起動します。")
    parser.add_argument("--check", action="store_true", help="Slack に接続せず、導入設定を確認します。")
    args = parser.parse_args()
    if not (ROOT / "config" / "slack-manifest.yaml").is_file():
        print("Research Agent のソース一式を取得し、ルートで uv sync --locked を実行してください。")
        return CONFIG_ERROR
    try:
        release = version("research-agent-for-slack")
    except PackageNotFoundError:
        print("このフォルダで uv sync --locked を実行してから起動してください。")
        return CONFIG_ERROR
    os.umask(0o077)
    os.chdir(ROOT)
    os.environ["PATH"] = f"{Path.home() / '.local/bin'}:{os.environ.get('PATH', '')}"
    print("Research Agent", release, flush=True)
    return _worker(True) if args.check else _serve()


if __name__ == "__main__":
    sys.exit(_worker(False) if sys.argv[1:] == ["--worker"] else main())
