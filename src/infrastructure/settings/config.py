"""設定値。秘密情報は config/.env、共通の権限は .agents/access/ に置く。"""

import os
import time
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

from .contracts import AGENTS_DIR, ROOT_DIR

CONFIG_DIR = ROOT_DIR / "config"
ACCESS_DIR = AGENTS_DIR / "access"
# git 管理外。スレッドとセッションの対応表、ログ、添付ファイル、Claude の作業場所を置く
RUNTIME_DIR = ROOT_DIR / "runtime"
ATTACHMENTS_DIR = RUNTIME_DIR / "attachments"
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
ENV_FILE = CONFIG_DIR / ".env"
load_dotenv(ENV_FILE)
CHANNELS_FILE = ROOT_DIR / Path(os.environ.get("AGENT_CHANNELS_FILE", CONFIG_DIR / "channels.toml")).expanduser()

SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_APP_TOKEN = os.environ.get("SLACK_APP_TOKEN", "")
ALLOWED_USER_IDS = {u.strip() for u in os.environ.get("ALLOWED_USER_IDS", "").split(",") if u.strip()}

ADMIN_IDS = {u.strip() for u in os.environ.get("AGENT_ADMIN_IDS", "").split(",") if u.strip()}
PREFERRED_MODEL = os.environ.get("AGENT_DEFAULT_MODEL")
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
CODEX_STATE_DIR = ROOT_DIR / Path(os.environ.get("RESEARCH_AGENT_CODEX_HOME", RUNTIME_DIR / "codex")).expanduser()
# 相対パスはリポジトリからの位置として読む（Edit の規則には絶対パスが要る）
WORK_DIR = ROOT_DIR / Path(os.environ.get("AGENT_WORK_DIR") or os.environ.get("CLAUDE_WORK_DIR", "runtime/workspace")).expanduser()
# 許可するツールと、読ませない認証情報の一覧（claude --settings で渡す）
SETTINGS_FILE = Path(os.environ.get("AGENT_SETTINGS") or os.environ.get("CLAUDE_SETTINGS") or ACCESS_DIR / "base.toml").expanduser()
if not SETTINGS_FILE.exists() and SETTINGS_FILE.resolve() == CONFIG_DIR / "claude-settings.json":
    SETTINGS_FILE = ACCESS_DIR / "base.toml"
# リポジトリの CLAUDE.md は assistant を開発する Claude Code 向け。作業場（runtime/workspace）はリポジトリの中にあり、
# Claude Code は親ディレクトリの CLAUDE.md も読むので、assistant として動かす claude には読ませない（claudeMdExcludes で渡す）
CLAUDE_MD_EXCLUDES = [str(ROOT_DIR / "CLAUDE.md"), str(ROOT_DIR / ".claude" / "CLAUDE.md")]
# assistant の認証や設定はどちらの CLI にも渡さない。
_assistant_env = set(dotenv_values(ENV_FILE)) | {"SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS", "AGENT_ADMIN_IDS", "GITHUB_TOKEN", "NOTION_TOKEN"}
# 利用者は日本時間で生活している。assistant がプロンプトに書く時刻も、CLI のコマンド（date やログ）も日本時間にそろえる
os.environ["TZ"] = os.environ.get("AGENT_TIMEZONE", "Asia/Tokyo")
time.tzset()
SERVER_ENV = {k: v for k, v in os.environ.items() if k not in _assistant_env}
SERVER_ENV["PATH"] = f"{ROOT_DIR / 'bin'}:{SERVER_ENV.get('PATH', '')}"
CLAUDE_ENV = SERVER_ENV.copy()
# claude.ai のコネクタが接続し終わるまで待ってから始める。
# 待たないと、セッションを再開したときにコネクタのツールが「切断された」と扱われて使えなくなる
CLAUDE_ENV["MCP_CONNECTION_NONBLOCKING"] = "0"
# Bash の run_in_background を使わせない。使うと claude -p はそのタスクが終わるまで終わらず、
# 実験を裏で始めたターンが時間切れまでスレッドを塞ぐ。実験は nohup とラッパーで始め、終わりは experiments.py が見る
CLAUDE_ENV["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
# 止める手段がないまま CLI が固まってスレッドを塞ぎ続けないための、最後の安全装置。長い処理は裏で動かす前提
TIMEOUT_SEC = int(os.environ.get("AGENT_TIMEOUT_SEC") or os.environ.get("CLAUDE_TIMEOUT_SEC", str(6 * 3600)))
TIMEOUT_MESSAGE = "{hours} 時間たっても終わらなかったので止めました"
SESSIONS_FILE = RUNTIME_DIR / "state" / "sessions.json"
THREADS_FILE = RUNTIME_DIR / "state" / "threads.json"
# assistant の再起動で止まったターンは、次の起動で同じセッションで 1 回だけ続けさせる（assistant.resume_thread）
RESTART_NOTICE = "再起動で作業が途中で止まったので、続きを進めます"
RESTART_GIVE_UP = "続きを進めている途中でまた再起動が入ったので、ここで止めました。続ける場合は、もう一度依頼してください"
# 前の assistant が残した CLI に SIGTERM を送ってから、止まるのを待つ時間（cli.process.stop_leftovers）
STOP_WAIT_SEC = 10

# 実行先を切り替えたときに渡すスレッドのやりとりの上限（文字数、新しい方を残す）
THREAD_HISTORY_MAX_LEN = 8000
APPROVE_ACTION = "approval_approve"
REJECT_ACTION = "approval_reject"
# Bolt がリスナーを動かすスレッドの数。既定の 5 本では、メンションの処理がターンのあいだ 1 本ずつ使うので、
# 埋まるとボタンに 3 秒以内に返せなくなる。ターンは claude を待っているだけなので、多くても負荷にならない
LISTENER_WORKERS = 32

# Claude が作業場の outbox/<スレッド>/ に置いたファイルを、返信のあとにスレッドへ添付する（1 回の依頼で最大 MAX_UPLOADS 件）
MAX_UPLOADS = 10

# 努力量を指定するオプション
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# スレッド内の返信として扱う message イベントの subtype（編集・削除・自動投稿などは無視する）
THREAD_MESSAGE_SUBTYPES = {None, "thread_broadcast", "file_share"}
SLACK_CHUNK = 3500

# Claude の段取り（TaskCreate・TaskUpdate）を、スレッドにメッセージとして出す（plan.py）。
# いまのモデルでは CLI がこのツールを外しているので、依頼を処理するときだけ環境変数で戻し、使いどころを指示する
PLAN_ENV = {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"}
