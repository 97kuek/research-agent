"""研究ごとに最初の予定を一度だけ作り、実行時に同じ研究の集計を渡す。"""

import json
import logging
import re
import subprocess
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config, controls, jobs, profiles, threadstate, usage_report
from .prompts import render
from .usage import model_name

log = logging.getLogger(__name__)
_INVITERS = "_weekly_inviters"


def remember_inviter(channel, owner, scope):
    """週報の登録前に停止しても、棚卸しの直近の利用者に登録者を替えない。"""
    with threadstate.edit(_INVITERS) as inviters:
        if channel in inviters:
            return False
        inviters[channel] = {"owner": owner, "scope": scope}
    return True


def register(store, channel, owner, profile):
    if owner not in config.ALLOWED_USER_IDS or not profile or not profile.research:
        return False
    model, effort = config.schedule_defaults()
    return store.ensure_weekly(owner=owner, channel=channel, task=render("weekly_task").strip(),
                               timezone=jobs.WEEKLY_ZONE, model=model, effort=effort,
                               scope=controls.scope(profile), now=time.time())


def sync(client, store):
    """既存の研究と、招待時に登録できなかった研究を補う。停止・削除した予定には触れない。"""
    targets = threadstate.review_targets()
    # 招待者の記録がない旧版の研究だけ、従来の棚卸し対象から週報を作る。
    targets.update(threadstate.get(_INVITERS))
    for channel in targets.keys() - store.weekly_defaults():
        try:
            state = targets[channel]
            profile = profiles.current(client, channel)
            if profile and controls.scope(profile) == state["scope"]:
                register(store, channel, state["owner"], profile)
        except Exception as exc:
            log.warning("週報の登録を保留しました (%s)", type(exc).__name__)


def updated_skills(start, end):
    """稼働中のリポジトリで更新されたスキル名だけを取り出す。配布版では省く。"""
    root = config.AGENTS_DIR.parent
    if not (root / ".git").exists():
        return []
    try:
        files = subprocess.check_output(
            ["git", "log", "-z", "--format=", "--name-only", f"--since=@{int(start)}",
             f"--until=@{int(end) - 1}", "--", ".agents/skills/"],
            cwd=root, timeout=5, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    names = {m[1].decode() for path in files.split(b"\0")
             if (m := re.match(rb"\.agents/skills/([a-z0-9-]{1,64})/", path))}
    return sorted(name for name in names if (config.AGENTS_DIR / "skills" / name / "SKILL.md").is_file())


def on_demand(store, owner, channel, scope):
    """依頼者自身の週報を、次回の配信や実行履歴を動かさずに読み直す。"""
    for job in store.list(owner, channel, ""):
        if job["id"] == jobs.weekly_id(channel) and job["scope"] == scope:
            break
    else:
        if store.deleted_weekly(owner, channel, scope) is None:
            raise ValueError("この研究の週報を確認できません。")
        job = dict(channel=channel, scope=scope, task=render("weekly_task").strip(), timezone=jobs.WEEKLY_ZONE)
    return render("weekly_now", task=job["task"]) + "\n\n" + materials({**job, "due_at": time.time()})


def materials(run):
    """配信を基準とする直近7日間。早めに準備したときは準備開始までの記録を使う。"""
    channel = run["channel"]
    end = min(run["due_at"], time.time())
    start = end - 7 * 86400
    zone = ZoneInfo(run["timezone"])
    experiments = {}
    for key, item in threadstate.experiments().items():
        if (key.startswith(channel + ":") and item.get("id") and item.get("code") is not None
                and start <= (item.get("ended") or 0) < end
                and controls.readable_experiment(item, channel, config.ALLOWED_USER_IDS, run["scope"])):
            experiments[item["id"]] = dict(thread_key=key, 実験名=item["title"], 成功=item["code"] == 0,
                                            リンク=item.get("permalink"))
    count = len(experiments)
    succeeded = sum(item["成功"] for item in experiments.values())
    models = usage_report.weekly_models(threadstate.THREADS_FILE.parent, channel, start, end)
    data = {
        "期間": [datetime.fromtimestamp(t, zone).isoformat(timespec="minutes") for t in (start, end)],
        "終了した実験": dict(合計=count, 成功=succeeded, 失敗=count - succeeded),
        "実験": list(experiments.values()),
        "使用したモデル": [dict(モデル=model_name(model), 回数=n) for model, n in models],
        "今週反映した改善": controls.improvements().applied_since(channel, start, end),
        "更新のあったスキル": updated_skills(start, end),
    }
    return render("weekly_data", data=json.dumps(data, ensure_ascii=False))
