"""毎晩の棚卸しで、更新された本人のメモだけを研究資料から分けて整理する。"""

import json
import logging

from slack_sdk.errors import SlackApiError

from . import config, isolated, memory, model_updates, profiles, prompts, slack_reader, threadstate
from .prompts import render
from .research_memory import fingerprint
from .usage import Usage

log = logging.getLogger(__name__)


def _key(team, owner, scope):
    return "_memory_review:" + fingerprint([team, owner, scope])


def _access(client, owner, channel, scope):
    store, team, current = memory.access(client, owner, channel)
    if scope != current:
        raise ValueError("メモリーの適用範囲が変わりました。")
    return store, team


def history(client, owner, channel, scope):
    if not memory.enabled():
        return []
    store, team = _access(client, owner, channel, scope)
    return store.review_history(team, owner, channel, scope)


def undo(client, owner, channel, scope, change_id):
    store, team = _access(client, owner, channel, scope)
    targets, versions = store.undo_review(team, owner, channel, scope, change_id)
    # 本人が戻した内容を、次の晩にそのまま整理し直すのを防ぐ。
    threadstate.update(_key(team, owner, targets), fingerprint=fingerprint(versions))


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


@prompts.track()
def _analyze(client, run, rows):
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
    prompt = render("memory_review")
    usage = Usage(key, model, effort, task="review")
    usage.sources.add("personal_memory")
    return isolated.run(usage, prompt, payload, lambda text: _drops(text, rows))


def _review(client, run, current, owner):
    store, team = memory._store, memory._team
    groups = {}
    expected = {}
    for row in store.personal(team, owner):
        expected[row["id"]] = row["version"]
        groups.setdefault(tuple(row["targets"].items()), []).append(row)

    def allowed(scope):
        if owner not in config.ALLOWED_USER_IDS or not current() or memory._team != team or memory._store is not store:
            return False
        try:
            return all(memory.access(client, owner, channel) == (store, team, target) for channel, target in scope)
        except ValueError:
            return False
        except SlackApiError as exc:
            if exc.response.get("error") in {"channel_not_found", "not_in_channel", "is_archived"}:
                return False
            raise

    changes, reviewed = set(), {}
    for scope, rows in groups.items():
        if len(rows) < 2 or any(row["updated"] > run["due_at"] for row in rows):
            continue
        key = _key(team, owner, scope)
        versions = {row["id"]: row["version"] for row in rows}
        if threadstate.get(key).get("fingerprint") == fingerprint(versions):
            continue
        if not any(_can_replace(old, keep) for old in rows for keep in rows):
            continue
        if not allowed(scope):
            # 参加しなくなった研究の設定が残っていても、別の範囲の整理は続ける。
            continue
        changes.update(_analyze(client, run, rows))
        reviewed[key] = (scope, versions)
    if not reviewed:
        return "skipped"
    if not all(allowed(scope) for scope, _ in reviewed.values()):
        return "access_changed"
    if not store.review(team, owner, expected, changes, at=run["due_at"]):
        return "access_changed"
    # 次回は前回の整理後から変化した範囲だけを読む。本文はスレッド DB に残さない。
    for key, (_, versions) in reviewed.items():
        threadstate.update(key, fingerprint=fingerprint({k: v for k, v in versions.items() if k not in changes}))
    return "reviewed"


def execute(client, run, current):
    if memory.enabled():
        for owner in sorted(config.ALLOWED_USER_IDS):
            try:
                yield _review(client, run, current, owner)
            except Exception as exc:
                log.warning("personal memory review failed (%s)", type(exc).__name__)
                yield "failed"
