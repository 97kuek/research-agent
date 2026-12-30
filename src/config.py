"""設定値。秘密情報は config/.env、Claude の権限は .agents/claude-settings.json に置く。"""

import os
import re
import shutil
import sys
from functools import lru_cache
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

from .model_catalog import EFFORTS
from .prompts import AGENTS_DIR, PROFILES_DIR

ROOT_DIR = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT_DIR / "config"
# 全チャンネル共通のペルソナ（口調・振る舞い）
PERSONA_FILE = PROFILES_DIR / "persona.md"
CHANNELS_FILE = CONFIG_DIR / "channels.toml"
# git 管理外。スレッドとセッションの対応表、ログ、添付ファイル、CLI の作業場所を置く
RUNTIME_DIR = ROOT_DIR / "runtime"
ATTACHMENTS_DIR = RUNTIME_DIR / "attachments"
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
ENV_FILE = CONFIG_DIR / ".env"


def _notion_keys(values):
    return {key.removeprefix("NOTION_TOKEN_"): value.strip() for key, value in values.items()
            if re.fullmatch(r"NOTION_TOKEN_[UW][A-Z0-9]+", key) and value and value.strip()}


# 起動元の環境変数を優先し、ファイルで登録した Notion の鍵だけを再起動なしで読み替える。
NOTION_TOKENS = _notion_keys(os.environ)


@lru_cache(maxsize=1)
def _file_keys(path, inode, modified):
    return _notion_keys(dotenv_values(path, interpolate=False))


def notion_tokens():
    try:
        info = ENV_FILE.stat()
    except FileNotFoundError:
        return NOTION_TOKENS
    return _file_keys(ENV_FILE, info.st_ino, info.st_mtime_ns) | NOTION_TOKENS


load_dotenv(ENV_FILE)

SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]
SLACK_APP_TOKEN = os.environ["SLACK_APP_TOKEN"]
ALLOWED_USER_IDS = {u.strip() for u in os.environ["ALLOWED_USER_IDS"].split(",") if u.strip()}
ADMIN_USER_IDS = {u.strip() for u in os.getenv("ADMIN_USER_IDS", "").split(",") if u.strip()}
ADMIN_CHANNEL_ID = os.getenv("ADMIN_CHANNEL_ID", "").strip()
SCHEDULE_TIMEZONE = os.getenv("SCHEDULE_TIMEZONE", "Asia/Tokyo")
RESEARCH_ROOT = Path(os.getenv("RESEARCH_ROOT", "~/research")).expanduser()

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
# 相対パスはリポジトリからの位置として読む（Edit の規則には絶対パスが要る）
WORK_DIR = ROOT_DIR / Path(os.environ.get("CLAUDE_WORK_DIR", "runtime/workspace")).expanduser()
# 許可するツールと、読ませない認証情報の一覧（claude --settings で渡す）
SETTINGS_FILE = Path(os.environ.get("CLAUDE_SETTINGS", AGENTS_DIR / "claude-settings.json")).expanduser()
# Bot の開発文書だけを除き、各作業場の同名ファイルは読めるようにする。
CLAUDE_MD_EXCLUDES = [str(ROOT_DIR / name) for name in ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md")]
# サービスから直接渡された場合も、Slack、GitHub、Notion の認証情報は子プロセスに渡さない。
_PRIVATE = set(dotenv_values(ENV_FILE)) | {k for k in os.environ if k.startswith("NOTION_")} | {
    "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS", "ADMIN_USER_IDS", "ADMIN_CHANNEL_ID",
    "GITHUB_TOKEN", "GH_TOKEN",
}
CLI_ENV = {k: v for k, v in os.environ.items() if k not in _PRIVATE}
CLI_ENV["AGENT_PYTHON"] = sys.executable
CLI_ENV["PATH"] = f"{AGENTS_DIR / 'bin'}:{CLI_ENV.get('PATH', '')}"
TIMEOUT_SEC = int(os.environ.get("CLAUDE_TIMEOUT_SEC", "1800"))
SESSIONS_FILE = RUNTIME_DIR / "sessions.json"
# スレッドごとの状態（題、終わっていない依頼、承認待ちの投稿）。threadstate.py
THREADS_FILE = RUNTIME_DIR / "threads.json"
# 時間切れになったら、同じセッションでこの回数だけ続きをさせる（作業はセッションに残っている）
TIMEOUT_CONTINUES = 1
TIMEOUT_NOTICE = "{minutes}分経過。処理を続けます。"
TIMEOUT_GIVE_UP = "{minutes}分の制限に{times}回達したため、処理を停止しました。"
# bot の再起動で止まったターンは、次の起動で同じセッションで 1 回だけ続けさせる（bot.resume_thread）。
# 依頼が CLI に届く前に止まったかもしれないので、元の依頼も渡す
RESTART_NOTICE = "再起動で中断した作業を再開します。"
RESTART_GIVE_UP = "再起動が続いたため、自動再開を停止しました。続けるには、このスレッドで再開を依頼してください。"
# 前の bot が残した CLI に SIGTERM を送ってから、止まるのを待つ時間（cli.stop_leftovers）
STOP_WAIT_SEC = 10

# 管理者の承認後に非公開 GitHub に PR を作る。両方空ならローカルに保存する。
# GITHUB_TOKEN は fine-grained PAT（対象リポジトリの Contents と Pull requests を Read and write）
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "")  # owner/name
# 修正案を作る作業用の worktree と、積んでいる PR・確認待ちの状態を置く
FEEDBACK_DIR = RUNTIME_DIR / "feedback"
GIT_AUTHOR = ("research-agent", "research-agent@localhost")
DIFF_MAX_LEN = 3000
# 修正案を取り消す返事。承認の返事には操作と共通の APPROVE_PATTERN を使い、ボタンを案内する。
CANCEL_PATTERN = re.compile(r"^(やめる|やめて|やめます|キャンセル|中止|cancel)[\s!。.]*$", re.IGNORECASE)
# 明示的な返事だけを扱う。質問と操作変更の区別は会話中のモデルが行う。
APPROVE_PATTERN = re.compile(
    r"^(承認|承認します|ok|okay|おk|おけ|おっけー|オッケー|はい|yes|実行して(ください)?|お願い(します)?|おねがい(します)?)[\s!。.]*$",
    re.IGNORECASE,
)
# 承認の依頼に付けるボタン（bot.approval_buttons）
APPROVE_ACTION = "approval_approve"
REJECT_ACTION = "approval_reject"
# Bolt がリスナーを動かすスレッドの数。既定の 5 本では、メンションの処理がターンのあいだ 1 本ずつ使うので、
# 埋まるとボタンに 3 秒以内に返せなくなる。ターンは CLI を待っているだけなので、多くても負荷にならない
LISTENER_WORKERS = 32

# CLI が作業場の outbox/<依頼ごとのフォルダ>/ に置いたファイルを、返信のあとにスレッドへ添付する（1 回の依頼で最大 MAX_UPLOADS 件）
MAX_UPLOADS = 10

# 起動時に管理者が承認した版の完全な ID も復元する。
MODELS = {
    "sonnet": {"label": "Sonnet", "provider": "claude", "id": "sonnet"},
    "opus": {"label": "Opus", "provider": "claude", "id": "opus"},
    "haiku": {"label": "Haiku", "provider": "claude", "id": "haiku"},
    "astra": {"label": "Codex · Astra", "provider": "codex", "id": "gpt-6.3-astra"},
    "sol": {"label": "Codex · Sol", "provider": "codex", "id": "gpt-6.2-sol"},
    "luna": {"label": "Codex · Luna", "provider": "codex", "id": "gpt-6-luna"},
    "terra": {"label": "Codex · Terra", "provider": "codex", "id": "gpt-6.1-terra"},
}


def _initial_models():
    """起動時は実行ファイルだけを調べる。モデルの応答は招待時の案内で確認する。"""
    if not shutil.which(CODEX_BIN) and shutil.which(CLAUDE_BIN):
        return "opus", "opus"
    return "sol", "astra"


def schedule_defaults(model=None, effort=None):
    """新しい予定では今回の指定を優先し、未指定なら Claude Code がある環境で Opus を選ぶ。"""
    return model or ("opus" if shutil.which(CLAUDE_BIN) else "sol"), effort or DEFAULT_EFFORT


DEFAULT_MODEL, ADMIN_MODEL = _initial_models()
DEFAULT_EFFORT = "medium"
# 単語として置いた "--max" などでエフォートを選ぶ（"--maxで" も拾う）。iPhone は -- を — に変えるので、ダッシュも受ける
EFFORT_PATTERN = re.compile(rf"(?<!\S)(?:--|－－|[—–])({'|'.join(EFFORTS)})(?![A-Za-z0-9_-])", re.IGNORECASE)
# スレッド内の返信として扱う message イベントの subtype（編集・削除・bot 投稿などは無視する）
THREAD_MESSAGE_SUBTYPES = {None, "thread_broadcast", "file_share"}
SLACK_CHUNK = 3500

# ステータスは Slack 側で 2 分間返信がないと消えるので、それより短い間隔で再送する
STATUS_HEARTBEAT_SEC = 90
