"""Slack 接続の前に、初回導入と起動時に共通の設定を点検する。"""

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from slack_sdk import WebClient


def check(*, doctor: bool, online: bool = False) -> bool:
    from ..cli import guard, health, toolsets
    from ..settings import config
    from ..settings.models import catalog
    from ..storage import profiles
    from . import schedule

    errors = []
    scopes = ""

    def note(message: str) -> None:
        if doctor:
            print(message)

    if not config.SLACK_BOT_TOKEN.startswith("xoxb-"):
        errors.append("config/.env の SLACK_BOT_TOKEN に OAuth & Permissions の Bot User OAuth Token を設定してください。")
    if not config.SLACK_APP_TOKEN.startswith("xapp-"):
        errors.append("config/.env の SLACK_APP_TOKEN に Basic Information で作成した connections:write 付きの App-Level Token を設定してください。")
    if not errors and online:
        try:
            auth = WebClient(token=config.SLACK_BOT_TOKEN, timeout=8).auth_test()
            scopes = getattr(auth, "headers", {}).get("x-oauth-scopes", "")
            note("Slack の Bot 認証を確認しました。Socket Mode と投稿は未確認です。")
        except Exception:
            errors.append("Slack の Bot 認証に失敗しました。通信とインストール先を確認してください。")
    elif not errors:
        note("Slack の接続は未確認です。doctor --online で Bot 認証を確認できます。")
    if not config.ALLOWED_USER_IDS or not all(re.fullmatch(r"[UW][A-Z0-9]+", u) for u in config.ALLOWED_USER_IDS):
        errors.append("config/.env の ALLOWED_USER_IDS に Slack のメンバー ID を指定してください。")
    if config.ADMIN_IDS - config.ALLOWED_USER_IDS:
        errors.append("AGENT_ADMIN_IDS は ALLOWED_USER_IDS の中から指定してください。")
    try:
        ZoneInfo(os.environ["TZ"])
        if config.TIMEOUT_SEC < 1:
            raise ValueError
    except (KeyError, ValueError):
        errors.append("config/.env の AGENT_TIMEZONE と AGENT_TIMEOUT_SEC を確認してください。")
    try:
        schedule.builtins(None)
    except (OSError, ValueError, TypeError, KeyError):
        errors.append("config/jobs.toml の時刻・曜日・項目名を確認してください。")
    models = catalog.current()
    alias = catalog.default(models)
    needed = {models[alias].backend}
    note(f"既定モデルは {alias} です。")
    try:
        default = profiles.load("research", {"work_dir": str(profiles.REGISTER_ROOT)})
        if not toolsets.runs_on_host(default):
            errors.append("AGENT_WORKSPACE_ROOT はリポジトリ外に指定し、研究用の権限とガードを確認してください。")
        if default.guard_file:
            guard.load_rules(default.guard_file)
        for _, entry in profiles.entries():
            if entry["profile"] == "reader":
                errors.append("旧 reader 設定があります。実行を許可するチャンネルはリポジトリ外の専用 work_dir を指定し、profile を削除してください。")
                continue
            if entry.get("model", alias) not in models or entry.get("effort", "high") not in config.EFFORTS:
                raise ValueError
            profile = profiles.load(entry["profile"], entry)
            needed.add(models[profile.model or alias].backend)
            if profile.research_canvas is not None:
                if not isinstance(profile.research_canvas, str) or not re.fullmatch(r"[CG][A-Z0-9]{1,30}", profile.research_canvas):
                    errors.append("research_canvas は共有先のチャンネル ID で指定してください。")
                elif online and "canvases:write" not in scopes:
                    note("制限あり　研究の現在地の Canvas を更新するには canvases:write を追加し、アプリを再インストールしてください。")
            if profile.guard_file:
                guard.load_rules(profile.guard_file)
            if profile.is_research:
                if not toolsets.runs_on_host(profile) or not profile.work_dir.is_absolute():
                    errors.append("研究用の work_dir はリポジトリ外の専用ディレクトリを絶対パスで指定し、実行権限を確認してください。")
                if not profile.research_owner:
                    note("制限あり　research_owner が未確定の作業場は夜間の棚卸しを行いません。")
            path = profile.work_dir.resolve()
            while not path.exists():
                path = path.parent
            if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
                errors.append("作業場または作成先に書き込めません。")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, re.error):
        errors.append("channels.toml、.agents/access のプロファイルと権限設定を確認してください。")
    if doctor:
        logins = health.logins()
        for backend, name in (("claude", "Claude Code"), ("codex", "Codex")):
            if backend == "codex" and backend in needed and not shutil.which("bwrap"):
                errors.append("Codex の振り返りや報告に使う制限環境に bubblewrap を導入してください。")
            if backend in needed and logins[name] != "ログイン確認済み":
                login = 'CODEX_HOME="$PWD/runtime/codex" codex login' if backend == "codex" else "claude"
                errors.append(f"{name} を導入して実行ユーザーでログインしてください。既定の構成ではリポジトリ直下で {login} を実行します。")
            else:
                note(f"{name}　{logins[name]}")
        for binary, feature in (("nvidia-smi", "GPU 状況"), ("soffice", "Office 変換")):
            if not shutil.which(binary):
                note(f"任意機能　{feature} は利用できません。")
        note("Slack の履歴検索権限とモデルの利用枠は未確認です。")
    for message in dict.fromkeys(errors):
        print("要確認　" + message)
    if errors:
        print("修正後に research-agent doctor を実行してください。")
    elif doctor:
        print("必須項目の確認が完了しました。")
    return not errors


def confirm_delivery(key: str) -> None:
    """運用者が元スレッドで確認した未確定の配送だけを閉じる。投稿はしない。"""
    from ..settings.config import RUNTIME_DIR
    from ..storage import experiments

    with (RUNTIME_DIR / "assistant.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = experiments.load().get(key, {})
        delivery = record.get("delivery")
        if delivery != "held" and not (delivery in ("partial", "unknown", "attachments") and record.get("report")):
            raise ValueError
        if not experiments.mark_notified(key, manual=True):
            raise OSError


def main() -> None:
    parser = argparse.ArgumentParser(description="Research Agent を起動する")
    sub = parser.add_subparsers(dest="command")
    doctor = sub.add_parser("doctor", help="投稿や推論をせずに導入状態を確認する")
    doctor.add_argument("--online", action="store_true", help="Slack の Bot 認証も確認する")
    init = sub.add_parser("init", help="Slack 接続前に研究用の作業場を準備する")
    init.add_argument("directory", type=Path, help="リポジトリ外の専用ディレクトリ")
    record = sub.add_parser("record", help="標準入力から手元の実験結果を読み、EXPERIMENTS.md に追加")
    record.add_argument("channel", help="この作業場の Slack チャンネル ID")
    record.add_argument("name", help="一意の実験名（英数字・ハイフン・下線・ドット、64字以内）")
    compare = sub.add_parser("compare", help="実験記録を2〜12件比較する。最初の ID が基準")
    compare.add_argument("ids", nargs="+")
    preview = sub.add_parser("overview", help="作業場の研究レポートを HTML で標準出力に出す")
    preview.add_argument("channel", help="この作業場の Slack チャンネル ID")
    confirm = sub.add_parser("confirm-delivery", help="サービス停止中に、Slack で受信を確認した実験報告を通知済みにする")
    confirm.add_argument("key", help="experiments.json の実験キー")
    args = parser.parse_args()
    if args.command == "init":
        from ..storage.research import initialize

        try:
            initialize(args.directory.expanduser())
        except (OSError, ValueError, RuntimeError):
            parser.exit(1, "リポジトリ外に書き込み可能な研究用ディレクトリを指定してください。\n")
        print("研究メモを準備しました。既存ファイルはそのままです。Slack のチャンネル設定は変更していません。")
        return
    if args.command in ("record", "overview", "compare"):
        from ..slack.overview import render
        from ..storage import ledger, overview

        work = Path.cwd()
        try:
            if args.command == "record":
                body = sys.stdin.read(4002)
                if len(body) >= 4002:
                    raise ValueError
                key, created = ledger.record(work, args.channel, args.name, body)
                print(key, "記録しました" if created else "登録済みです")
            elif args.command == "compare":
                print(json.dumps(overview.compare(work, args.ids[0].partition(":")[0], args.ids), ensure_ascii=False))
            else:
                from ..storage import experiments

                if not (work / "RESEARCH.md").is_file():
                    raise ValueError
                data = overview.snapshot(work, args.channel, experiments.load())
                print(render(data)[1][1])
        except (OSError, ValueError):
            parser.exit(1, "共有作業場とチャンネル、実験記録、実験 ID を確認してください。既存の記録と異なる内容は上書きできません。\n")
        return
    if args.command == "confirm-delivery":
        try:
            confirm_delivery(args.key)
        except BlockingIOError:
            parser.exit(1, "稼働中のため更新できません。保守停止中に実行してください。\n")
        except (OSError, ValueError):
            parser.exit(1, "未確認の報告を更新できません。監視記録と実験 IDを確認してください。\n")
        print("確認済みとして記録しました。投稿や実験の実行はありません。")
        return
    if args.command:
        logging.disable(logging.CRITICAL)
    try:
        valid = check(doctor=bool(args.command), online=getattr(args, "online", False))
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, ImportError, AttributeError):
        parser.exit(1, "設定を読めません。config/.env と .agents のモデル・指示ファイルを確認してください。\n")
    if not valid:
        raise SystemExit(1)
    if args.command:
        return
    from . import assistant

    assistant.main()
