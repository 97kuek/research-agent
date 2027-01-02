"""管理者が選んだ修正案を手元の HEAD から独立した作業コピーで準備する。

Slack に提示したツリーだけを承認後に専用ブランチへ記録する。
自動反映を明示した場合は、承認前の隔離テストと承認後の GitHub CI を両方確認する。
"""

import base64
import hashlib
import http.client
import json
import logging
import re
import secrets
import subprocess
import threading
import tomllib
from pathlib import Path

from dotenv import dotenv_values

from . import config, deployment, github_merge, prompts, proposal_tests, state_file
from .config import CLI_ENV, FEEDBACK_DIR, GIT_AUTHOR, GITHUB_REPO, GITHUB_TOKEN, PROFILES_DIR, ROOT_DIR
from .profiles import Profile, base_settings, persona

log = logging.getLogger(__name__)
WORKTREE = FEEDBACK_DIR / "worktree"
REPOSITORY = FEEDBACK_DIR / "repository.git"
STATE_FILE = FEEDBACK_DIR / "state.json"
_SLIDE_ASSETS = Path(".agents/skills/slides/assets")
_SLIDE_FILES = {"template.html", "components.html", "check.js"}
_lock = threading.Lock()
_CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|(?:xox[baprs]|xapp)-[\w-]{12,}|ntn_[\w-]{20,}|"
    r"github_pat_\w{20,}|gh[pousr]_\w{20,}|(?i:authorization[\s:]+bearer\s+[\w./+-]{8,})|"
    r"(?<![A-Za-z])sk-[\w-]{20,}|AKIA[A-Z0-9]{16}|https?://[^/\s]+:[^/\s]+@|hooks\.slack\.com/services/"
)
_SECRET = re.compile(
    _CREDENTIAL.pattern + "|"
    r"(?i:\b(?:[\w-]*[_-])?(?:token|password|secret|api[_-]?key)\b['\"]?[ \t]*[:=][ \t]*"
    r"(?:['\"][^'\"\s]{4,}|[\w./+-]{8,}(?=\s|$)))"
)


def _token():
    # 初回発行を待っている間も Slack の依頼を受けられるようにする。
    if config.GITHUB_DEPLOY and not GITHUB_TOKEN:
        return dotenv_values(config.ENV_FILE, interpolate=False).get("GITHUB_TOKEN") or ""
    return GITHUB_TOKEN


def enabled():
    return bool(GITHUB_REPO and _token())


def _load():
    """操作の開始時に、管理先とその作業コピー・確認状況をまとめて確定する。"""
    channel = config.ADMIN_CHANNEL_ID
    if channel and not re.fullmatch(r"[CG][A-Z0-9]+", channel):
        raise ValueError("管理チャンネル ID を確認してください。")
    # 旧版で開始した作業は Git の登録先を動かさずに引き継ぐ。
    state = state_file.read(STATE_FILE)
    previous = state.get("pending")
    if not channel or (previous and previous["thread"].startswith(channel + ":")):
        return STATE_FILE, WORKTREE, state
    path = STATE_FILE.with_stem(f"state-{channel}")
    return path, WORKTREE.with_name(f"worktree-{channel}"), state_file.read(path)


def matches_card(draft, key, card, owner):
    """判断待ちの一覧とボタン操作で、本人が確認できる最新の差分を同じ条件で選ぶ。"""
    review = draft.get("review") or {}
    return (draft.get("thread") == key and draft.get("branch") == card["branch"]
            and draft.get("approved_by") in (None, owner)
            and (not card["digest"] or review.get("shown") and review.get("digest") == card["digest"]))


def pending():
    _, _, state = _load()
    return state.get("pending")


def start(thread, permalink):
    """収集するのはコミット済みのファイルだけ。Slack の本文を Git に渡さない。"""
    with _lock:
        if config.ADMIN_CHANNEL_ID and not thread.startswith(config.ADMIN_CHANNEL_ID + ":"):
            raise ValueError("現在の管理チャンネルから依頼してください。")
        path, worktree, state = _load()
        if current := state.get("pending"):
            return current
        base = _git(ROOT_DIR, "rev-parse", "HEAD")
        if not REPOSITORY.exists():
            _git(ROOT_DIR, "init", "--bare", "-q", str(REPOSITORY))
        if worktree.exists() or worktree.is_symlink():
            _remove(worktree)
        _git(REPOSITORY, "fetch", "-q", "--no-tags", str(ROOT_DIR), base)
        _git(REPOSITORY, "worktree", "add", "-q", "--detach", str(worktree), base)
        state_file.write(path, {"pending": {
            "thread": thread, "permalink": permalink, "base": base, "branch": f"feedback/{secrets.token_hex(8)}",
            "destination": GITHUB_REPO, "remote": enabled() or bool(config.GITHUB_DEPLOY),
            "deploy": config.GITHUB_DEPLOY, "session": None,
        }})
    return None


def session(model, effort):
    """確認中の修正は開始時と同じ CLI で続ける。旧版の出所不明な ID は再利用しない。"""
    current = pending()
    if current.get("session") and current.get("model"):
        return current["model"], current["effort"], current["session"]
    return model, effort, None


def set_session(session_id, model, effort):
    with _lock:
        path, _, state = _load()
        state["pending"].update(session=session_id, model=model, effort=effort)
        state_file.write(path, state)


def profile(base):
    _, worktree, _ = _load()
    settings = base_settings()
    settings["autoMemoryEnabled"] = False
    permissions = settings.setdefault("permissions", {})
    permissions["allow"] = ["Read", "Grep", "Glob", f"Edit(/{worktree}/**)"]
    permissions.setdefault("deny", []).extend(["Bash", "Edit(~/.claude/**)", "Edit(./.git)", "Edit(./.git/**)",
                                              "Edit(./config/.env)", "Read(./config/.env)"])
    template = prompts.read(PROFILES_DIR / "feedback.md")
    prompt = persona() + "\n\n" + template.format(root=worktree)
    return Profile(f"{base.name}+feedback", prompt, json.dumps(settings, ensure_ascii=False),
                   work_dir=worktree, edit_dir=worktree, effort=base.effort)


class UnsupportedChange(RuntimeError):
    """管理者に表示できる、変更範囲についての案内。"""


def _allowed(name, *, modified=False):
    path = Path(name)
    if not name.isprintable() or re.search(r"[<>`\\]|(^|/)(?:\.git|\.env|\.ssh|\.aws|\.codex)(?:/|$)", name):
        return False
    if path.stem.lower() in ("credentials", "secrets", "auth", "token", "id_rsa", "id_ed25519"):
        return False
    if name in ("config/.env.example", "config/slack-manifest.yaml", "pyproject.toml", "uv.lock"):
        return True
    if path.parent == Path("config"):
        return ".example." in name and path.suffix in (".toml", ".json", ".yaml", ".yml")
    if len(path.parts) == 1:
        return path.suffix == ".md"
    if any(part.startswith(".") for part in path.parts[1:]):
        return False
    if path.parent == _SLIDE_ASSETS and path.name in _SLIDE_FILES:
        return modified
    if path.is_relative_to(".agents/skills") and path.suffix == ".mplstyle":
        return True
    if path.parts[0] not in ("src", "tests", "docs", ".agents"):
        return False
    return path.suffix in (".py", ".sh", ".md", ".txt", ".json", ".toml", ".yaml", ".yml") or (
        path.parent == Path(".agents/bin") and not path.suffix
    )


def _check_worktree(worktree):
    metadata = worktree / ".git"
    if (worktree.is_symlink() or metadata.is_symlink() or not metadata.is_file()
            or metadata.read_text().strip() != f"gitdir: {REPOSITORY}/worktrees/{worktree.name}"):
        raise RuntimeError("フィードバックの作業コピーを確認できません。")


def _remove(worktree):
    _check_worktree(worktree)
    _git(REPOSITORY, "worktree", "remove", "--force", str(worktree))


def _snapshot(p, worktree):
    """作業コピーの全変更を点検して、固定したツリーから表示する差分を作る。"""
    _check_worktree(worktree)
    if _git(worktree, "rev-parse", "HEAD") != p["base"]:
        raise RuntimeError("変更の基点が変わりました。破棄してやり直してください。")
    _git(worktree, "read-tree", "--reset", p["base"])
    status = _git(worktree, "status", "--porcelain", "-z", "--no-renames", "--ignored", "--untracked-files=all")
    broken, paths = [], []
    for entry in status.split("\0"):
        if not entry:
            continue
        name = entry[3:]
        path = worktree / name
        if (entry.startswith("!!") or _SECRET.search(name) or path.is_symlink()
                or not path.resolve().is_relative_to(worktree.resolve())):
            raise UnsupportedChange("許可範囲外のファイルまたはリンクを変更から外してください。")
        if not _allowed(name, modified=entry.startswith(" M ")):
            # 任意のパスやファイルの内容は Slack に載せない。
            if Path(name).parent == _SLIDE_ASSETS and path.name in _SLIDE_FILES:
                raise UnsupportedChange(f"{path.name} は既存ファイルの編集だけが対象です。追加・削除を元に戻してください。")
            if path.suffix in (".html", ".js"):
                raise UnsupportedChange("HTML と JavaScript はスライド用の既存ファイルだけ編集できます。"
                                        "対象は template.html、components.html、check.js です。")
            raise UnsupportedChange("自動修正の対象外のファイルが含まれています。対象の変更を外して再度依頼してください。")
        if p.get("deploy") and name in ("pyproject.toml", "uv.lock", "src/startup.py", "src/deployment.py"):
            raise UnsupportedChange("依存関係や起動・更新処理は手動で更新してください。これらの変更を外すと自動反映できます。")
        paths.append(name)
        if not path.exists():
            continue
        if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 1_000_000:
            raise UnsupportedChange("通常のテキストファイルだけを変更できます。")
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise UnsupportedChange("バイナリファイルを変更から外してください。") from None
        # 既存テストのダミー値は、後段で追加・削除・前後の行を含む差分全体を検査する。
        # 認証情報の形式そのものは常にファイル全体で検査する。
        check = _CREDENTIAL if entry.startswith(" M tests/") else _SECRET
        if re.search(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]", text) or check.search(text):
            raise UnsupportedChange("バイナリまたは認証情報の疑いがある変更を除いてください。")
        try:
            if name.endswith(".json"):
                json.loads(text)
            if name.endswith(".toml"):
                tomllib.loads(text)
            if name.endswith(".py"):
                compile(text, name, "exec")
        except (json.JSONDecodeError, tomllib.TOMLDecodeError, SyntaxError):
            broken.append(name)
    if paths:
        _git(worktree, "--literal-pathspecs", "add", "-A", "--", *paths)
    tree = _git(worktree, "write-tree")
    diff = _git(worktree, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", p["base"], tree)
    if _SECRET.search(diff) or re.search(r"^Binary files ", diff, re.M):
        raise UnsupportedChange("差分から認証情報の疑いがある箇所やバイナリを除いてください。")
    return tree, diff, broken


def _digest(diff):
    return hashlib.sha256(diff.encode()).hexdigest()


def proposal():
    """提示済みのファイルと差分が同じ場合だけ、前回の確認を引き継ぐ。"""
    with _lock:
        path, worktree, state = _load()
        p = state["pending"]
        if p.get("commit"):
            raise RuntimeError("承認済みの変更です。")
        previous = p.pop("review", None)
        if previous:
            state_file.write(path, state)  # 差分の検査中に中断しても、古いボタンで保存させない。
        tree, diff, broken = _snapshot(p, worktree)
        if diff and not broken:
            digest = _digest(diff)
            shown = previous == {"tree": tree, "digest": digest, "shown": True}
            if p.get("deploy") and not shown:
                if p["deploy"] not in ("public", "private") or not p["destination"]:
                    raise UnsupportedChange("GITHUB_REPO と GITHUB_DEPLOY の設定を確認してください。")
                proposal_tests.run(REPOSITORY, tree)
            p["review"] = dict(tree=tree, digest=digest, shown=shown)
            state_file.write(path, state)
        return diff, broken


def mark_shown(diff):
    """Slack に差分の全文を届けた後にのみ呼ぶ。"""
    with _lock:
        path, _, state = _load()
        review = state["pending"].get("review")
        if not review or review["digest"] != _digest(diff):
            raise RuntimeError("提示した差分が一致しません。")
        review["shown"] = True
        state_file.write(path, state)


def _reviewed(p, worktree):
    review = p.get("review")
    if not review or not review["shown"]:
        raise RuntimeError("全文を提示した有効な差分がありません。")
    tree, diff, broken = _snapshot(p, worktree)
    if broken or tree != review["tree"] or _digest(diff) != review["digest"]:
        raise RuntimeError("提示後に変更がありました。差分を再確認してください。")
    return tree, diff


def approve(*, owner=None, card_ts=None, confirm=None, progress=None):
    with _lock:
        path, worktree, state = _load()
        p = state["pending"]
        tree, diff = _reviewed(p, worktree)
        deploy = p.get("deploy", "")
        if deploy and not _token():
            raise deployment.Stopped("GitHub の認証待ちです。管理者が config/.env に GITHUB_TOKEN を保存後、同じボタンで承認できます。")
        if (GITHUB_REPO != p["destination"] or config.GITHUB_DEPLOY != deploy
                or enabled() != p["remote"] or bool(GITHUB_REPO) != bool(_token())):
            raise RuntimeError("GitHub の設定が不完全か変更されました。破棄してやり直してください。")
        if p.get("approved_by") not in (None, owner):
            raise RuntimeError("承認者が異なります。")
        if deploy:
            if not owner or not card_ts or not confirm:
                raise RuntimeError("管理チャンネルから承認してください。")
            deployment.check(p)
            confirm()
        existing = _check_remote(p) if enabled() else None
        if not p.get("commit"):
            p["commit"] = _git(REPOSITORY, "commit-tree", tree, "-p", p["base"], "-m", "Update Research Agent")
            _git(REPOSITORY, "update-ref", f"refs/heads/{p['branch']}", p["commit"])
            p["approved_by"] = owner
            state_file.write(path, state)
        result = {"branch": p["branch"], "commit": p["commit"], "diff": diff}
        if enabled():
            pr = existing or _publish(p)
            status = "merged" if pr.get("merged_at") or pr.get("merged") else pr["state"]
            result.update(number=pr["number"], url=pr["html_url"], status=status)
            if deploy:
                p["pr_number"] = pr["number"]
                state_file.write(path, state)
                if progress:
                    progress(pr["number"])

                def before_merge():
                    deployment.check(p)
                    confirm()
                    p["ci_commit"] = p["commit"]
                    state_file.write(path, state)

                sha = github_merge.merge(_api, p, pr, before_merge=before_merge)
                _git(ROOT_DIR, "fetch", "--no-tags", f"https://github.com/{GITHUB_REPO}.git",
                     "refs/heads/main:refs/remotes/origin/main")
                confirm()
                deployment.prepare(p, pr, sha, card_ts)
                result.update(status="deploying", sha=sha)
        state_file.write(path, {})
        try:
            _remove(worktree)
        except Exception as exc:
            # 保存は確定済み。残った作業コピーは次の start で再度確認する。
            log.warning("修正案の保存後に作業コピーを片付けられませんでした (%s)", type(exc).__name__)
        return result


def _check_remote(p):
    """同じ変更の PR は main が進んだ後も参照できる。新規作成時だけ基点を照合する。"""
    if not re.fullmatch(r"[\w-]+/[\w.-]+", GITHUB_REPO, re.ASCII):
        raise RuntimeError("GITHUB_REPO は owner/name を指定してください。")
    repo = _api("GET", "")
    visibility = p.get("deploy") or "private"
    if (visibility not in ("public", "private") or repo.get("private") is not (visibility == "private")
            or repo.get("visibility", "private") != visibility
            or repo.get("full_name", "").lower() != GITHUB_REPO.lower()):
        raise deployment.Stopped("GitHub の送信先または公開範囲（公開・非公開）が設定と異なります。")
    owner = GITHUB_REPO.split("/")[0]
    prs = _api("GET", f"/pulls?state=all&head={owner}:{p['branch']}")
    if prs:
        pr = prs[0]
        if (len(prs) != 1 or not p.get("commit") or pr["head"]["sha"] != p["commit"]
                or pr["base"]["ref"] != "main" or p.get("pr_number", pr["number"]) != pr["number"]):
            raise RuntimeError("同じ名前の別の PR が見つかりました。")
        return pr
    if p.get("pr_number"):
        raise deployment.Stopped("前回作成した PR の状態を確認してください。")
    if _api("GET", "/commits/main").get("sha") != p["base"]:
        raise deployment.Stopped("GitHub の main と変更の基点が異なります。最新の版で修正案を作り直してください。")


def _publish(p):
    branch = p["branch"]
    _git(REPOSITORY, "push", "-q", f"https://github.com/{GITHUB_REPO}.git", f"{p['commit']}:refs/heads/{branch}")
    return _api("POST", "/pulls", {
        "title": "Research Agent の改善案", "head": branch, "base": "main",
        "body": ("管理者が承認した変更です。CI 成功後にマージし、本番に反映します。" if p.get("deploy")
                 else "管理者が差分を確認した変更です。本番への反映は別途行ってください。"),
    })


def discard(*, reviewed=False):
    with _lock:
        path, worktree, state = _load()
        p = state.get("pending")
        if not p or p.get("commit"):
            raise RuntimeError("破棄できる修正案を確認できません。")
        if reviewed:
            _reviewed(p, worktree)
        if worktree.exists():
            _remove(worktree)
        state_file.write(path, {})


def close_saved(commit, owner):
    """PR の結果が不明な依頼を閉じる。保存済みのブランチと GitHub には触れない。"""
    with _lock:
        path, worktree, state = _load()
        p = state.get("pending")
        if (not p or not commit or p.get("commit") != commit or not p["remote"]
                or p.get("approved_by") not in (None, owner)
                or _git(REPOSITORY, "rev-parse", "--verify", f"refs/heads/{p['branch']}") != commit):
            raise RuntimeError("保存したブランチか承認者を確認できません。")
        if worktree.exists():
            _remove(worktree)
        state_file.write(path, {})


def _git(cwd, *args):
    name, email = GIT_AUTHOR
    env = {k: v for k, v in CLI_ENV.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", LC_ALL="C",
               GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    if args[0] == "push" or (args[0] == "fetch" and cwd == ROOT_DIR):
        basic = base64.b64encode(f"x-access-token:{_token()}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "http.followRedirects=false", *args],
                            cwd=cwd, env=env, capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f"git {args[0]} に失敗しました。")
    output = result.stdout.decode("utf-8")
    return output if args[0] == "diff" else output.rstrip("\n")


def _api(method, path, body=None):
    # 移転先へ認証ヘッダーを転送せず、設定したリポジトリ以外への送信を止める。
    connection = http.client.HTTPSConnection("api.github.com", timeout=30)
    try:
        connection.request(
            method, f"/repos/{GITHUB_REPO}{path}", body=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {_token()}", "Accept": "application/vnd.github+json",
                     "User-Agent": "research-agent", "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise RuntimeError(f"GitHub API エラー（{response.status}）")
        return json.load(response)
    finally:
        connection.close()
