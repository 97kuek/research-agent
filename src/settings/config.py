"""設定値。秘密情報は config/.env、Claude の権限は config/claude-settings.json に置く。"""

import os
import re
import time
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

from research_agent.settings.contracts import PROMPTS_DIR, ROOT_DIR

CONFIG_DIR = ROOT_DIR / "config"
PROFILES_DIR = ROOT_DIR / "profiles"
# git 管理外。スレッドとセッションの対応表、ログ、添付ファイル、Claude の作業場所を置く
RUNTIME_DIR = ROOT_DIR / "runtime"
ATTACHMENTS_DIR = RUNTIME_DIR / "attachments"
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
ENV_FILE = CONFIG_DIR / ".env"
load_dotenv(ENV_FILE)


def _assistant_instructions() -> Path:
    if configured := os.environ.get("AGENT_INSTRUCTIONS_FILE") or os.environ.get("AGENT_PERSONA_FILE"):
        path = Path(configured).expanduser()
        # 旧配布ファイルを明示していた環境でも改名後の共通指示を読む。
        if path.exists() or (ROOT_DIR / path).resolve() != PROFILES_DIR / "persona.md":
            return path
    local = PROFILES_DIR / "persona.local.md"
    return local if local.is_file() else PROMPTS_DIR / "assistant.md"


ASSISTANT_INSTRUCTIONS = _assistant_instructions()
CHANNELS_FILE = ROOT_DIR / Path(os.environ.get("AGENT_CHANNELS_FILE", CONFIG_DIR / "channels.toml")).expanduser()

SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]
SLACK_APP_TOKEN = os.environ["SLACK_APP_TOKEN"]
ALLOWED_USER_IDS = {u.strip() for u in os.environ["ALLOWED_USER_IDS"].split(",") if u.strip()}

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
CODEX_STATE_DIR = ROOT_DIR / Path(os.environ.get("RESEARCH_AGENT_CODEX_HOME", RUNTIME_DIR / "codex")).expanduser()
# 相対パスはリポジトリからの位置として読む（Edit の規則には絶対パスが要る）
WORK_DIR = ROOT_DIR / Path(os.environ.get("CLAUDE_WORK_DIR", "runtime/workspace")).expanduser()
# 許可するツールと、読ませない認証情報の一覧（claude --settings で渡す）
SETTINGS_FILE = Path(os.environ.get("CLAUDE_SETTINGS", CONFIG_DIR / "claude-settings.json")).expanduser()
# リポジトリの CLAUDE.md は assistant を開発する Claude Code 向け。作業場（runtime/workspace）はリポジトリの中にあり、
# Claude Code は親ディレクトリの CLAUDE.md も読むので、assistant として動かす claude には読ませない（claudeMdExcludes で渡す）
CLAUDE_MD_EXCLUDES = [str(ROOT_DIR / "CLAUDE.md"), str(ROOT_DIR / ".claude" / "CLAUDE.md")]
# Slack トークンなど .env の中身は claude に引き継がない（echo $SLACK_BOT_TOKEN で読めてしまうため）
_assistant_env = set(dotenv_values(ENV_FILE)) | {"SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "GITHUB_TOKEN", "NOTION_TOKEN"}
# 利用者は日本時間で生活している。assistant がプロンプトに書く時刻も、CLI のコマンド（date やログ）も日本時間にそろえる
os.environ["TZ"] = os.environ.get("AGENT_TIMEZONE", "Asia/Tokyo")
time.tzset()
CLAUDE_ENV = {k: v for k, v in os.environ.items() if k not in _assistant_env}
# Claude が Bash から使う assistant のコマンド（agent-approval）を PATH に入れる
CLAUDE_ENV["PATH"] = f"{ROOT_DIR / 'bin'}:{CLAUDE_ENV.get('PATH', '')}"
# claude.ai のコネクタが接続し終わるまで待ってから始める。
# 待たないと、セッションを再開したときにコネクタのツールが「切断された」と扱われて使えなくなる
CLAUDE_ENV["MCP_CONNECTION_NONBLOCKING"] = "0"
# Bash の run_in_background を使わせない。使うと claude -p はそのタスクが終わるまで終わらず、
# 実験を裏で始めたターンが時間切れまでスレッドを塞ぐ。実験は nohup とラッパーで始め、終わりは experiments.py が見る
CLAUDE_ENV["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
# 止める手段がないまま CLI が固まってスレッドを塞ぎ続けないための、最後の安全装置。長い処理は裏で動かす前提
TIMEOUT_SEC = int(os.environ.get("CLAUDE_TIMEOUT_SEC", str(6 * 3600)))
TIMEOUT_MESSAGE = "{hours} 時間たっても終わらなかったので止めました"
SESSIONS_FILE = RUNTIME_DIR / "sessions.json"
THREADS_FILE = RUNTIME_DIR / "threads.json"
# assistant の再起動で止まったターンは、次の起動で同じセッションで 1 回だけ続けさせる（assistant.resume_thread）
RESTART_NOTICE = "再起動で作業が途中で止まったので、続きを進めます"
RESTART_GIVE_UP = "続きを進めている途中でまた再起動が入ったので、ここで止めました。続ける場合は、もう一度依頼してください"
# 前の assistant が残した CLI に SIGTERM を送ってから、止まるのを待つ時間（cli.process.stop_leftovers）
STOP_WAIT_SEC = 10

# 実行先を切り替えたときに渡すスレッドのやりとりの上限（文字数、新しい方を残す）
THREAD_HISTORY_MAX_LEN = 8000
# ガードが止めた操作への返事（NFKC で全角をそろえてから照合する）。どちらでもなければ、承認待ちを取り下げて通常の依頼として扱う
APPROVE_PATTERN = re.compile(
    r"^(承認|承認します|ok|okay|おk|おけ|おっけー|オッケー|はい|yes|実行して(ください)?|お願い(します)?|おねがい(します)?)[\s!。.]*$",
    re.IGNORECASE,
)
REJECT_PATTERN = re.compile(r"^(却下|やめる|やめて|やめます|キャンセル|中止|いいえ|no|cancel)[\s!。.]*$", re.IGNORECASE)
APPROVE_ACTION = "approval_approve"
REJECT_ACTION = "approval_reject"
# Bolt がリスナーを動かすスレッドの数。既定の 5 本では、メンションの処理がターンのあいだ 1 本ずつ使うので、
# 埋まるとボタンに 3 秒以内に返せなくなる。ターンは claude を待っているだけなので、多くても負荷にならない
LISTENER_WORKERS = 32

# Claude が作業場の outbox/<スレッド>/ に置いたファイルを、返信のあとにスレッドへ添付する（1 回の依頼で最大 MAX_UPLOADS 件）
MAX_UPLOADS = 10

# claude --effort に渡せる値。stream-json には出ないので、ステータスには渡した値を出す
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# 英単語として "opus" を含むか（"opusで" のように日本語が続いても拾う）
OPUS_PATTERN = re.compile(r"(?<![A-Za-z])opus(?![A-Za-z])", re.IGNORECASE)
# 単語として置いた "--max" などでエフォートを選ぶ（"--maxで" も拾う）。iPhone は -- を — に変えるので、ダッシュも受ける
EFFORT_PATTERN = re.compile(rf"(?<!\S)(?:--|－－|[—–])({'|'.join(EFFORTS)})(?![A-Za-z0-9_-])", re.IGNORECASE)
# スレッド内の返信として扱う message イベントの subtype（編集・削除・自動投稿などは無視する）
THREAD_MESSAGE_SUBTYPES = {None, "thread_broadcast", "file_share"}
SLACK_CHUNK = 3500

# ステータスは Slack 側で 2 分間返信がないと消えるので、それより短い間隔で再送する
STATUS_HEARTBEAT_SEC = 90
STATUS_MAX_LEN = 80
# Slack は status の前にアプリ名を付けるが、loading_messages はそのまま出すので、そちらには assistant が付ける
# （表示名は users:read がないと取れないので、ここに書く。Slack アプリの名前を変えたら、ここも直す）
APP_NAME = "research-agent"
# Claude の段取り（TaskCreate・TaskUpdate）を、スレッドにメッセージとして出す（plan.py）。
# いまのモデルでは CLI がこのツールを外しているので、依頼を処理するときだけ環境変数で戻し、使いどころを指示する
PLAN_ENV = {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"}
PLAN_MARKS = {"pending": "⬜", "in_progress": "⏳", "completed": "✅"}
PLAN_APPROVAL_MARK = "🔐"
# 超えたら、終わった手順を古い方から畳む
PLAN_SHOWN_MAX = 10
WAIT_APPROVAL = "承認待ちです"
WAIT_REPLY = "返事待ちです"
# 見出しの進み具合のバー（終わった手順・残りの手順）。手順 1 つで 1 マス、多いときは PLAN_BAR_MAX マスに縮める
PLAN_BAR = ("▰", "▱")
PLAN_BAR_MAX = 10

