"""Codex Exec の起動、権限と JSONL イベントの変換。"""

import json
import logging
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from fnmatch import fnmatchcase
from pathlib import Path

from ...application.ports import ModelResult, SessionNotFound
from ...application.usage import Tokens
from ...domain.profile import Profile
from ..cli import guard
from ..settings.config import ATTACHMENTS_DIR, CODEX_BIN, CODEX_STATE_DIR, ENV_FILE, ROOT_DIR, RUNTIME_DIR, SERVER_ENV, TIMEOUT_SEC
from ..settings.contracts import EXPERIMENT_DIR_ENV, EXPERIMENT_WRAPPER, LAB_SEMINAR_TEMPLATE
from ..settings.models import catalog
from ..settings.prompts import skill_files
from ..storage import memory, sessions, workspace
from .process import cli_failure, stream_json
from .toolsets import CODEX_LOCAL, codex_web, hook_command, runs_on_host, tool_environment

log = logging.getLogger(__name__)
# ChatGPT の Slack アプリの ID と、Claude の Slack コネクタのツール名の接頭辞（その後ろのツール名は両方で同じ）
SLACK_APP = "asdk_app_69a1d78e929881919bba0dbda1f6436d"
SLACK_TOOL_PREFIX = "mcp__claude_ai_Slack__"

def _for_bwrap(files):
    """Linux の bwrap で、指定どおりの読み書きになるように規則を直す。

    bwrap は次の規則を扱えない（起動に失敗するか、許したはずの場所が読めない）。
    - deny の中の deny: 祖先がすでに deny なら意味が同じなので外す
    - 許可のある場所の中で、存在しないパスの deny: 守る中身がないので外す
    - deny の中の read・write: deny をやめて一覧だけ読める read にし、許可に至らない子を 1 つずつ deny にする
    """
    special = {path: access for path, access in files.items() if path.startswith(":")}
    rules = {Path(path): access for path, access in files.items() if not path.startswith(":")}

    def inherited(path):
        return next((rules[parent] for parent in path.parents if parent in rules), special.get(":root", "deny"))

    def hide_except(directory, allowed):
        rules[directory] = "read"
        for child in directory.iterdir():
            if child in rules or child in allowed:
                continue
            if any(child in path.parents for path in allowed):
                hide_except(child, allowed)
            else:
                rules[child] = "deny"

    for path in sorted(rules, key=lambda path: len(path.parts)):
        if rules.get(path) != "deny":
            continue
        if inherited(path) == "deny" or not (path.exists() or path.is_symlink()):
            del rules[path]
            continue
        allowed = {other for other, access in rules.items() if access != "deny" and path in other.parents}
        if allowed and path.is_dir() and not path.is_symlink():
            hide_except(path, allowed)
    return {**special, **{str(path): access for path, access in rules.items()}}


def _permissions(files, *, protected=(), network=False, workspace=None):
    files = _for_bwrap(files)
    rules = [f'{json.dumps(path, ensure_ascii=False)} = "{access}"' for path, access in files.items()]
    # 作業場からの相対パスも、存在しないものを deny にすると bwrap が起動しない。glob はそのまま渡せる
    protected = [path for path in protected
                 if any(char in path for char in "*?[") or workspace is None or (Path(workspace) / path).exists()]
    denied = ["**/.env", "**/.env.*", *protected]
    scoped = ", ".join(f'{json.dumps(path)} = "deny"' for path in denied)
    rules.append(f'":workspace_roots" = {{ {scoped} }}')
    return [
        'default_permissions = "slack"',
        "permissions.slack.filesystem = { " + ", ".join(rules) + " }",
        f'permissions.slack.network.enabled = {str(network).lower()}',
    ]


def _config_overrides(profile, env=None, *, ssh_socket=None):
    """サンドボックスの権限、モデルへの指示、ツールの設定を、codex exec の -c の形で作る。"""
    permissions = json.loads(profile.settings).get("permissions", {})
    allow, deny = set(permissions.get("allow", ())), set(permissions.get("deny", ()))
    work_dir = profile.work_dir.resolve()
    if runs_on_host(profile):
        # 環境変数の値は引数に展開せず、assistant の認証を除いた子プロセスの環境を使う。
        access = ['sandbox_mode = "danger-full-access"', 'shell_environment_policy.inherit = "all"']
    else:
        shell = bool(profile.guard_file and "Bash" in allow and "Bash" not in deny)
        files, environment = _file_access(profile, allow, deny, shell, ssh_socket)
        if env and (folder := env.get(EXPERIMENT_DIR_ENV)):
            environment[EXPERIMENT_DIR_ENV] = folder
        access = [
            *_permissions(files, protected=(".codex", ".agents"), network=shell, workspace=work_dir),
            'shell_environment_policy.inherit = "none"',
            *(f"shell_environment_policy.set.{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in environment.items()),
        ]
    return [
        *access,
        'approval_policy = "never"',
        f"developer_instructions = {json.dumps(profile.prompt, ensure_ascii=False)}",
        f"model_reasoning_effort = {json.dumps(profile.effort)}",
        # 作業場の .codex 設定や hooks は信頼しない。assistant が追加したフックだけを実行する
        f'projects = {{ {json.dumps(str(work_dir))} = {{ trust_level = "untrusted" }} }}',
        'allow_login_shell = false',
        *_tool_settings(allow, deny, local=profile.toolset == "local"),
    ]


def executable_access(binary: str) -> dict[str, str]:
    """Linux ではサンドボックスの中からも CLI 本体を再実行する。"""
    if executable := shutil.which(binary):
        path = Path(executable)
        return {str(path.absolute()): "read", str(path.resolve()): "read"}
    return {}


def _file_access(profile, allow, deny, shell, ssh_socket):
    """(パス → read・write・deny, シェルに渡す環境変数) を返す。後から入れたパスほど優先される。"""
    work_dir, root = profile.work_dir.resolve(), ROOT_DIR.resolve()
    allow_writes = not ({"Edit", "Write"} & deny)
    guarded_write = profile.guard_file and "Edit" in allow and not (work_dir.is_relative_to(root) or root.is_relative_to(work_dir))
    files = {":root": "deny", ":minimal": "read", str(root): "deny"}
    files[str(work_dir)] = "write" if allow_writes and guarded_write else "read"
    if root.is_relative_to(work_dir):
        files[str(work_dir)] = "deny"
    environment = {}
    if shell:
        shell_files, environment = _shell_access(work_dir, ssh_socket)
        files.update(shell_files)
    files.update(executable_access(CODEX_BIN))
    # 添付の親ディレクトリは共有される。依頼で受け取った実ファイルだけ許可する
    files[str(ATTACHMENTS_DIR.resolve())] = "deny"
    paths = {*profile.attachment_access, *(path for path, _ in profile.attachments)}
    files.update((str(path.resolve()), "read") for path in sorted(paths) if path.is_file() and not path.is_symlink())
    if profile.is_research:
        files.update((str(path), "read") for path in skill_files())
        if LAB_SEMINAR_TEMPLATE.is_file() and not LAB_SEMINAR_TEMPLATE.is_symlink():
            files[str(LAB_SEMINAR_TEMPLATE)] = "read"
    if profile.outbox:
        files[str(profile.outbox.parent)] = "deny"
        files[str(profile.outbox)] = "write" if allow_writes else "read"
        files[str(EXPERIMENT_WRAPPER)] = "read"
    # work_dir に assistant のリポジトリや runtime を指定した場合も、秘密と他スレッドの状態は読ませない
    private = ("state", "logs", memory.DIRECTORY)
    for path in (ENV_FILE, CODEX_STATE_DIR, *(RUNTIME_DIR / name for name in private)):
        files[str(path.resolve())] = "deny"
    if profile.memory_file:
        files[str(profile.memory_file.parent.resolve())] = "deny"
    return files, environment


def _shell_access(work_dir, ssh_socket):
    """ガードのあるシェルに足す読み取りと環境変数。SSH はサーバーの agent と接続設定を使い、秘密鍵そのものは見せない。"""
    files, environment = {}, {}
    ssh = Path.home() / ".ssh"
    files[str(ssh.resolve())] = "deny"
    for name in ("config", "known_hosts", "known_hosts2"):
        path = ssh / name
        if path.is_file() and not path.is_symlink():
            files[str(path.resolve())] = "read"
    if ssh_socket and (socket_path := Path(ssh_socket)).is_absolute() and socket_path.is_socket():
        socket_path = socket_path.resolve()
        files[str(socket_path)] = "read"
        environment["SSH_AUTH_SOCK"] = str(socket_path)
    files[str(Path(sys.base_prefix).resolve())] = "read"
    files[str(work_dir / ".git")] = "read"
    environment["PATH"] = os.environ.get("PATH") or os.defpath
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    if timezone := os.environ.get("TZ"):
        environment["TZ"] = timezone
    return files, environment


def _tool_settings(allow, deny, *, local=False):
    if local:
        return list(CODEX_LOCAL)
    # WebSearch と WebFetch は、Codex では 1 つのホスト型ツール。シェルの通信許可とは別に決める
    web_tools = {"WebSearch", "WebFetch"}
    live_web = web_tools <= allow and not any(rule.split("(")[0] in web_tools for rule in deny)
    # Slack は ChatGPT アカウントのアプリ経由で読む。Claude に許した Slack のツールだけを有効にし、投稿などは渡さない
    slack_tools = sorted(
        rule.removeprefix(SLACK_TOOL_PREFIX) for rule in allow
        if rule.startswith(SLACK_TOOL_PREFIX) and SLACK_TOOL_PREFIX.removesuffix("__") not in deny
        and not any(fnmatchcase(rule, pattern) for pattern in deny)
    )
    return [
        codex_web(live_web),
        "apps._default.enabled = false",
        f"apps.{SLACK_APP}.enabled = {str(bool(slack_tools)).lower()}",
        f"apps.{SLACK_APP}.default_tools_enabled = false",
        *(f"apps.{SLACK_APP}.tools.{tool}.enabled = true" for tool in slack_tools),
    ]


def _hook_settings(profile, thread, journal):
    matcher = "^(Bash|apply_patch|update_plan)$" if journal else "^(Bash|apply_patch)$"
    hook = hook_command(profile, thread, journal) + " || exit 2"
    return (
        "features.hooks=true",
        f'hooks.PreToolUse=[{{matcher={json.dumps(matcher)},'
        f'hooks=[{{type="command",command={json.dumps(hook, ensure_ascii=False)},timeout=30}}]}}]',
    )


SESSION_MISSING = ("no rollout found for thread id", "no saved session found", "no conversation found")
IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")


_TOOLS = {"command_execution": "Bash", "web_search": "WebSearch", "file_change": "Edit",
          "collab_tool_call": "Agent", "mcp_tool_call": "mcp__", "dynamic_tool_call": "other"}


class _Events:
    """codex exec --json の出力を読み、進捗を on_event に渡す。段取りは、フックが書く journal を優先する。"""

    def __init__(self, model, session_id, on_event, thread=""):
        self.thread = thread
        self.resume = session_id
        self.previous = self._exchange() if session_id else None
        self.model, self.session_id, self.on_event = model, session_id, on_event
        self.completed = self.failed = self.native_plan = False
        self.last_message = self.error = ""
        self.plan_journal = None
        self._tools = set()

    def _exchange(self, totals=None):
        session = self.resume if totals is None else self.session_id
        if self.thread and session:
            try:
                return sessions.exchange_codex_usage(self.thread, session, totals)
            except (OSError, ValueError):
                log.warning("could not update Codex usage")
        return None

    def _usage(self, usage):
        # turn.completed はモデルを変えても同一セッションの累計を返す。
        totals = [usage.get("input_tokens"), usage.get("cached_input_tokens", 0), usage.get("output_tokens")]
        if any(type(n) is not int or n < 0 for n in totals) or totals[0] < totals[1]:
            return
        self._exchange(totals)
        if self.resume and self.session_id == self.resume:
            previous = self.previous
            if not isinstance(previous, list) or len(previous) != 3 or any(type(n) is not int or n < 0 for n in previous):
                return
            totals = [n - old for n, old in zip(totals, previous)]
        inputs, cached, output = totals
        if not 0 <= cached <= inputs or output < 0:
            return
        self.on_event({"type": "usage", "tokens": Tokens(inputs - cached, output, cached)})
        log.info("turn usage model=%s input=%d cached=%d output=%d", self.model, inputs, cached, output)

    def read(self, event):
        kind = event.get("type")
        if kind == "thread.started" and event.get("thread_id"):
            self.session_id = event["thread_id"]
            self.on_event({"session_id": self.session_id})
        self.drain_plan()
        if kind == "turn.started":
            progress = {"type": "progress"}
            if isinstance(event.get("model"), str):
                progress["model_name"] = event["model"]
            self.on_event(progress)
        elif kind == "turn.completed":
            self.completed = True
            self._usage(event.get("usage") or {})
        elif kind == "turn.failed":
            self.failed = True
            self.error = (event.get("error") or {}).get("message") or self.error
        elif kind == "error":
            self.error = event.get("message") or self.error
        elif kind in ("item.started", "item.updated", "item.completed"):
            self._read_item(kind, event.get("item") or {})

    def _read_item(self, kind, item):
        # -o のファイルが空のときに備えて、最後に完了した回答だけを残す
        self.last_message = ""
        if kind == "item.completed" and item.get("type") == "agent_message" and item.get("phase") != "commentary":
            self.last_message = (item.get("text") or "").strip()
        progress = {"type": "progress"}
        if tool := _TOOLS.get(item.get("type")):
            # 開始と完了が両方届く。完了だけの項目も 1 回に数える。
            if item.get("type") == "mcp_tool_call":
                tool = f"mcp__{item.get('tool', '')}"
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id not in self._tools:
                self._tools.add(item_id)
                progress["tools"] = [tool]
            elif not item_id and kind == "item.completed":
                progress["tools"] = [tool]
        if item.get("type") == "todo_list" and not self.native_plan:
            progress["tasks"] = {
                str(i): {"subject": step["text"], "status": "completed" if step["completed"] else "pending"}
                for i, step in enumerate(item.get("items", ()), 1)
            }
        if "tasks" in progress or "tools" in progress:
            self.on_event(progress)

    def drain_plan(self):
        while self.plan_journal and (line := self.plan_journal.readline()):
            self.native_plan = True
            self.on_event(json.loads(line))


def cli_environment(env, *, host=False):
    """研究用の実行環境と、モデル一覧取得・報告などの最小環境を分ける。"""
    cli_env = SERVER_ENV.copy() if host else {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ") if key in os.environ}
    cli_env["CODEX_HOME"] = str(CODEX_STATE_DIR)
    for key in ("AGENT_THREAD", "AGENT_USER", "AGENT_APPROVAL_DIR", "AGENT_LOOKUP", EXPERIMENT_DIR_ENV):
        if env and key in env:
            cli_env[key] = env[key]
    return cli_env


def _command(profile, model, env, session_id, journal, output, *, ephemeral=False):
    command = [
        str(Path(executable).resolve()) if (executable := shutil.which(CODEX_BIN)) else CODEX_BIN,
        "exec", "--json", "--strict-config",
        "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "-C", str(profile.work_dir.resolve()),
        "-m", (profile.target or catalog.current()[model]).id, "-o", str(output),
        "--dangerously-bypass-hook-trust",  # assistant が足したフックを、非対話で使う
    ]
    overrides = _config_overrides(profile, env, ssh_socket=os.environ.get("SSH_AUTH_SOCK"))
    plan = journal if not ephemeral and profile.role == "executor" else None
    overrides.extend(_hook_settings(profile, (env or {}).get("AGENT_THREAD", ""), plan))
    if ephemeral or profile.role == "scheduled":
        command.append("--ephemeral")
    if ephemeral or profile.role != "executor":
        overrides.extend(("features.image_generation=false", "features.plugins=false", "features.sleep_tool=false"))
    if ephemeral:
        # 診断・報告には渡した材料だけを使う。通常の研究用のシェルには影響させない。
        overrides.extend(("project_doc_max_bytes=0", "features.shell_tool=false", "features.view_image=false"))
    elif profile.work_dir.resolve().is_relative_to(ROOT_DIR.resolve()):
        overrides.append("project_doc_max_bytes=0")
    else:
        overrides.append('project_doc_fallback_filenames=["CLAUDE.md"]')
    for override in overrides:
        command.extend(("-c", override))
    # 等号で渡さないと、CLI が後ろの位置引数まで画像と解釈する
    command.extend(f"--image={path}" for path, mime in profile.attachments if mime in IMAGE_TYPES)
    if session_id:
        command.extend(("resume", session_id))
    command.append("-")
    return command


def run_codex(prompt: str, session_id: str | None, model: str, profile: Profile, on_event: Callable[[dict], None],
              env: dict[str, str] | None = None, *, timeout: int = TIMEOUT_SEC, ephemeral: bool = False) -> ModelResult:
    """codex exec を動かし、実行結果を返す。"""
    if profile.guard_file:
        guard.load_rules(profile.guard_file)
    CODEX_STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if profile.outbox:
        workspace.prepare_outbox(profile.outbox)
    events = _Events(model, session_id, on_event, (env or {}).get("AGENT_THREAD", ""))
    # 累積トークンの差分を計算するスレッドと、操作を許すスレッドを分ける。
    env = tool_environment(profile, env)
    with tempfile.TemporaryDirectory() as temp:
        journal, output = Path(temp) / "plan.jsonl", Path(temp) / "reply.txt"
        command = _command(profile, model, env, session_id, journal, output, ephemeral=ephemeral)
        journal.touch(mode=0o600)
        with journal.open(encoding="utf-8") as plan_journal:
            events.plan_journal = plan_journal
            code, stderr = stream_json(command, prompt, profile.work_dir, cli_environment(env, host=runs_on_host(profile)), events.read, timeout)
            events.drain_plan()
        if code == 0 and events.completed and not events.failed:
            reply = output.read_text(encoding="utf-8").strip() if output.exists() else ""
            return ModelResult(reply or events.last_message or ("" if ephemeral else "(返答なし)"), events.session_id)
    detail = f"{events.error} {stderr}".lower()
    if session_id and any(message in detail for message in SESSION_MISSING):
        raise SessionNotFound(session_id)
    return cli_failure("Codex", model, code, detail, events.session_id)
