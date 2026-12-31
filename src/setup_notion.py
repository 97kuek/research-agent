"""サーバーの端末から本人の Notion 内部接続キーを登録する。"""

import getpass
import os
import re
import stat
import sys
import warnings
from pathlib import Path

import dotenv

from .notion_api import Notion

ENV_FILE = Path(__file__).resolve().parents[1] / "config" / ".env"
CHECK_HINT = "Slack で「@Research Agent Notion につながってる？」と送ってください。"


def _register(owner):
    name = f"NOTION_TOKEN_{owner}"
    if name in os.environ:
        return f"環境変数 {name} が優先されます。サーバーの環境変数を更新してください。"
    before = ENV_FILE.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid():
        return "config/.env は本人が所有する通常のファイルを使用してください。"
    if stat.S_IMODE(before.st_mode) != 0o600:
        return "chmod 600 config/.env を実行してから、もう一度お試しください。"
    values = dotenv.dotenv_values(ENV_FILE)
    allowed = os.getenv("ALLOWED_USER_IDS", values.get("ALLOWED_USER_IDS")) or ""
    if owner not in {s.strip() for s in allowed.split(",")}:
        return "この Slack メンバー ID は利用者として登録されていません。"

    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        token = getpass.getpass("Notion の内部接続キーを貼り付けて Enter（入力は表示されません）　").strip()
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        return "Notion の内部接続キーを確認してください。"
    try:
        listing = Notion(token).targets("database")
    except Exception:
        return "Notion に接続できません。キーと読み取り権限を確認してください。"
    if not isinstance(listing, dict) or not isinstance(listing.get("items"), list):
        return "Notion 接続の確認ができませんでした。"
    if values.get(name) == token:
        return None
    if values.get(name):
        print("キーを変更すると、このアカウントの Notion 連携と連携先を使う定期実行の再設定が必要です。")
        if input("変更する場合は yes と入力してください　").strip() != "yes":
            return "変更を取り消しました。"

    # 接続確認中に別の設定が変更されたら、古い確認で上書きしない。
    current = ENV_FILE.lstat()
    if before.st_ino != current.st_ino or before.st_ctime_ns != current.st_ctime_ns:
        return "設定が変わりました。もう一度お試しください。"
    if dotenv.set_key(ENV_FILE, name, token)[0] is not True:
        return "設定を保存できませんでした。"


def main():
    args = sys.argv[1:]
    if len(args) != 1 or not re.fullmatch(r"[UW][A-Z0-9]+", args[0]):
        print("使い方　.venv/bin/python -I -m src.setup_notion SlackメンバーID　キーは引数に書かず、端末で入力します。")
        return 1
    if not sys.stdin.isatty():
        print("対話できる端末で実行してください。")
        return 1
    try:
        error = _register(args[0])
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        error = "入力を中止しました。"
    except Exception:
        error = "設定を保存できませんでした。config/.env を確認してください。"
    if error:
        print(error)
        return 1
    print(CHECK_HINT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
