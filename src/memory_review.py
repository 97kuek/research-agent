"""毎晩の棚卸しで、更新された本人のメモだけを研究資料から分けて整理する。"""

import json
import logging
import tempfile
from pathlib import Path

from . import config, memory, model_updates, profiles, slack_reader, threadstate
from .prompts import render
from .research_memory import fingerprint
from .usage import Usage

log = logging.getLogger(__name__)

def _can_replace(old, keep):
    if old["id"] == keep["id"] or old["use"] != keep["use"]:
        return False
    if keep["expires"] and (not old["expires"] or keep["expires"] < old["expires"]):
        return False
    if old["basis"] == "stated":
        return keep["basis"] == "stated" and old["section"] == keep["section"] and old["text"] == keep["text"]
    return keep["basis"] == "stated" or keep["updated"] >= old["updated"]


def _drops(text, rows):
    """モデルは番号だけ選べる。本文・出所・期限・適用先の変更は受け付けない。"""
    pairs = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(pairs, list):
        raise ValueError
    remove, retain = set(), set()
    for pair in pairs:
        if (not isinstance(pair, list) or len(pair) != 2
                or any(type(n) is not int or not 1 <= n <= len(rows) for n in pair)):
            raise ValueError
        old, keep = (rows[n - 1] for n in pair)
        if old["id"] in remove or not _can_replace(old, keep):
            raise ValueError
        remove.add(old["id"])
        retain.add(keep["id"])
    if remove & retain:
        raise ValueError
    return remove


def _analyze(client, run, run_turn, rows):
    channel = run["channel"]
    admin = profiles.current(client, channel)
    if not admin or admin.external:
        raise ValueError
    model, effort = model_updates.defaults_for(channel, admin)
    # ID、投稿元、研究の資料は入力に含めない。通常の棚卸しと同じ隔離設定でツールを渡さない。
    fields = ("section", "text", "use", "basis", "updated", "expires")
    payload = json.dumps([dict(番号=i, **{k: row[k] for k in fields})
                          for i, row in enumerate(rows, 1)], ensure_ascii=False)
    if slack_reader.contains_credential(payload):
        raise ValueError
    key = f"memory-review:{run['run_id']}"
    usage = Usage(key, model, effort, None, False, review=True)
    error = True
    try:
        with tempfile.TemporaryDirectory() as folder:
            isolated = profiles.Profile("nightly-review", render("memory_review"), '{"autoMemoryEnabled":false}',
                                        work_dir=Path(folder), effort=effort)
            text, _, failed = run_turn(client, channel, None, payload, None, model, isolated, usage,
                                       {"AGENT_THREAD": key}, 0)
        if failed:
            raise RuntimeError
        drop = _drops(text, rows)
        error = False
        return drop
    except Exception as exc:
        if not usage.failure:
            usage.failed(exc)
        raise
    finally:
        usage.finish(error)


def _review(client, run, run_turn, current, owner):
    store, team = memory._store, memory._team
    groups = {}
    expected = {}
    for row in store.own(team, owner):
        if row["kind"] == "personal" and row["status"] == "active":
            expected[row["id"]] = row["version"]
            groups.setdefault(tuple(row["targets"].items()), []).append(row)

    def allowed(scope):
        return (owner in config.ALLOWED_USER_IDS and current() and memory._team == team and memory._store is store
                and all(memory.access(client, owner, channel) == (store, team, target) for channel, target in scope))

    changes, reviewed = set(), {}
    for scope, rows in groups.items():
        if len(rows) < 2 or any(row["updated"] > run["due_at"] for row in rows):
            continue
        key = "_memory_review:" + fingerprint([team, owner, scope])
        versions = {row["id"]: row["version"] for row in rows}
        if threadstate.get(key).get("fingerprint") == fingerprint(versions):
            continue
        if not any(_can_replace(old, keep) for old in rows for keep in rows):
            continue
        if not allowed(scope):
            return "access_changed"
        changes.update(_analyze(client, run, run_turn, rows))
        reviewed[key] = (scope, versions)
    if not reviewed:
        return "skipped"
    if not all(allowed(scope) for scope, _ in reviewed.values()) or not store.review(team, owner, expected, changes):
        return "access_changed"
    # 次回は前回の整理後から変化した範囲だけを読む。本文はスレッド DB に残さない。
    for key, (_, versions) in reviewed.items():
        threadstate.update(key, fingerprint=fingerprint({k: v for k, v in versions.items() if k not in changes}))
    return "reviewed"


def execute(client, run, run_turn, current):
    if memory.enabled():
        for owner in sorted(config.ALLOWED_USER_IDS):
            try:
                yield _review(client, run, run_turn, current, owner)
            except Exception as exc:
                log.warning("personal memory review failed (%s)", type(exc).__name__)
                yield "failed"
