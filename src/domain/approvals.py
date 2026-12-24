"""スレッド単位の承認と、一度だけ使える許可の状態遷移。"""

import hashlib

GRANT_TTL_SEC = 3600


def _digest(command):
    return hashlib.sha256(command.encode()).hexdigest()


def entry_for(state, thread, now):
    entry = state.setdefault(thread, {"pending": [], "granted": []})
    entry["granted"] = [g for g in entry["granted"] if g["until"] > now]
    return entry


def _matches(item, digest, owner, workspace, experiment_dir):
    return (item["hash"] == digest and item.get("owner") == owner and item.get("workspace") == workspace
            and item.get("experiment_dir") == experiment_dir)


def request(entry, command, reason, now, new_id, *, owner="", workspace="", experiment_dir=None):
    digest = _digest(command)
    for item in entry["pending"]:
        if _matches(item, digest, owner, workspace, experiment_dir):
            return item["id"]
    item = {"id": new_id(), "hash": digest, "command": command, "reason": reason, "at": now, "owner": owner, "workspace": workspace}
    if experiment_dir:
        item["experiment_dir"] = experiment_dir
    entry["pending"].append(item)
    return item["id"]


def consume(entry, command, *, owner="", workspace="", experiment_dir=None):
    digest = _digest(command)
    for grant in entry["granted"]:
        if _matches(grant, digest, owner, workspace, experiment_dir):
            entry["granted"].remove(grant)
            return True
    return False


def split(pending, ids):
    """承認待ちを (答えるもの, 残すもの) に分ける。ids がなければ全部に答える。"""
    if ids is None:
        return pending, []
    return [item for item in pending if item["id"] in ids], [item for item in pending if item["id"] not in ids]


def grant(entry, ids, now):
    items, entry["pending"] = split(entry["pending"], ids)
    entry["granted"] += [{**{k: item.get(k) for k in ("hash", "owner", "workspace", "experiment_dir")}, "until": now + GRANT_TTL_SEC} for item in items]
    return items
