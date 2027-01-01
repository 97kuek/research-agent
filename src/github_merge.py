"""承認された差分の CI を待ち、main に入った内容を確かめる。"""

import re
import time

from .deployment import Stopped


def _pull(api, number, pending):
    pr = api("GET", f"/pulls/{number}")
    head, base = pr["head"], pr["base"]
    repo = pending["destination"].lower()
    if (pr["number"] != number or head["sha"] != pending["commit"] or head["ref"] != pending["branch"]
            or base["ref"] != "main" or base["sha"] != pending["base"]
            or any((side.get("repo") or {}).get("full_name", "").lower() != repo
                   or side["repo"].get("visibility") != pending["deploy"] for side in (head, base))):
        raise Stopped("PR の変更内容、変更元、または公開範囲が変わりました。改めて修正案を確認してください。")
    if not pr["merged"] and (pr["state"] != "open" or pr["draft"]):
        raise Stopped("PR が下書きまたは終了済みです。GitHub で状態を確認してください。")
    return pr


def _wait_for_ci(api, pending, number):
    # push と pull_request の両方で同じワークフローが走る。承認した PR の最新の実行だけを使う。
    path = f"/actions/workflows/ci.yml/runs?event=pull_request&head_sha={pending['commit']}"
    deadline = time.monotonic() + 18 * 60
    while time.monotonic() < deadline:
        runs = api("GET", path)["workflow_runs"]
        matching = (r for r in runs if r["event"] == "pull_request" and r["path"] == ".github/workflows/ci.yml"
                    and r["head_sha"] == pending["commit"] and r["head_branch"] == pending["branch"]
                    and (r.get("head_repository") or {}).get("full_name", "").lower() == pending["destination"].lower()
                    and any(p["number"] == number and p["base"]["sha"] == pending["base"]
                            for p in r["pull_requests"]))
        latest = max(matching, key=lambda r: r["id"], default=None)
        if latest and latest["status"] == "completed":
            if latest["conclusion"] != "success":
                raise Stopped("GitHub のテストが成功しませんでした。PR の Checks を確認してください。")
            return
        time.sleep(10)
    raise Stopped("18分以内に GitHub のテスト結果を確認できませんでした。PR の Checks を確認してください。")


def merge(api, pending, pr, *, before_merge):
    """再試行時は既存のマージを照合する。承認したツリーと一致した本番候補の SHA だけを返す。"""
    number = pr["number"]
    current = _pull(api, number, pending)
    if current["merged"]:
        # マージ後にブランチが削除されると、Actions から PR をたどれない場合がある。
        if pending.get("ci_commit") != pending["commit"]:
            raise Stopped("マージ済みですが、承認した版のテスト成功を確認できず、本番反映を止めました。")
    else:
        _wait_for_ci(api, pending, number)
        current = _pull(api, number, pending)
    if current["merged"]:
        sha = current["merge_commit_sha"]
    else:
        if api("GET", "/commits/main")["sha"] != pending["base"]:
            raise Stopped("テスト中に main が更新されました。最新の main から修正案を作り直してください。")
        before_merge()
        result = api("PUT", f"/pulls/{number}/merge", {"sha": pending["commit"], "merge_method": "merge"})
        if not result.get("merged"):
            raise Stopped("マージを確認できませんでした。GitHub で PR の状態を確認してください。")
        sha = result["sha"]
    # GitHub のマージ API は変更元のコミットだけを固定できる。直前の main 更新もここで検出する。
    main = api("GET", "/commits/main")
    if (not re.fullmatch("[0-9a-f]{40}", sha or "") or main["sha"] != sha
            or [p["sha"] for p in main["parents"]] != [pending["base"], pending["commit"]]
            or main["commit"]["tree"]["sha"] != pending["review"]["tree"]):
        raise Stopped("マージ済みですが、main と承認内容の一致を確認できず、本番反映を止めました。")
    return sha
