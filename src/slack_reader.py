"""依頼元の研究チャンネルに限り、許可利用者と Bot 自身の投稿を資料として返す。"""

import json
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit


def _timestamp(value):
    if not re.fullmatch(r"[0-9]{1,16}\.[0-9]{1,6}", value):
        raise ValueError("Slack の投稿時刻を指定してください。")
    return value


def _parent(channel, thread):
    """リンクは ID の抽出だけに使い、リンク先への通信はしない。"""
    if thread.startswith("https://"):
        url = urlsplit(thread)
        path = re.fullmatch(rf"/archives/{re.escape(channel)}/p([0-9]+)([0-9]{{6}})/?", url.path)
        if not path or not (url.hostname or "").endswith(".slack.com"):
            raise ValueError("このチャンネルの Slack リンクを指定してください。")
        query = parse_qs(url.query)
        thread = query.get("thread_ts", [f"{path[1]}.{path[2]}"])[0]
    return _timestamp(thread.removeprefix(channel + ":"))


def member_channel(client, channel):
    """保存済みの設定を使う前に、依頼先が今も Bot の参加するチャンネルか確かめる。"""
    info = client.conversations_info(channel=channel)["channel"]
    if (info.get("id") != channel or not info.get("is_member") or info.get("is_archived")
            or info.get("is_im") or info.get("is_mpim")):
        return None
    return info


def _identity(client, channel):
    if member_channel(client, channel) is None:
        raise ValueError("研究チャンネルへの参加を確認できません。")
    return client.auth_test()


def _post(message, allowed, bot):
    text = message.get("text", "")
    if not text.strip() or message.get("hidden") or message.get("subtype") not in (
        None, "file_share", "bot_message", "thread_broadcast", "me_message"
    ):
        return None
    user = message.get("user")
    if message.get("bot_id"):
        if message["bot_id"] != bot.get("bot_id"):
            return None
        user = "Research Agent"
    elif user and user == bot.get("user_id"):
        user = "Research Agent"
    elif user not in allowed or message.get("subtype") == "bot_message":
        return None
    # Slack の ts は照合用に保ち、期間を指定されたときに読み違えないよう日時も返す。
    posted = datetime.fromtimestamp(int(message["ts"].split(".")[0]), UTC)
    return {"ts": message["ts"], "posted_at": posted.isoformat(), "user": user, "text": text}


def _more(page):
    return page.get("has_more") or page.get("response_metadata", {}).get("next_cursor")


def search_slack(client, channel, allowed, query, before=None):
    """親投稿を新しい順に検索する。返信を読める量と、モデルに返す抜粋の数を制限する。"""
    term = query.strip().casefold()
    if not term:
        raise ValueError("検索語を指定してください。")
    options = {"latest": _timestamp(before)} if before else {}
    bot = _identity(client, channel)
    matches = []
    result = {"as_of": datetime.now(UTC).isoformat(timespec="seconds"), "matches": matches, "partial_threads": []}
    last, threads = None, 0
    for _ in range(2):
        try:
            page = client.conversations_history(channel=channel, limit=100, **options)
        except Exception:
            if not last:
                raise
            result["incomplete"] = "履歴の続きは未取得です。"
            result["next_before"] = last
            return json.dumps(result, ensure_ascii=False)
        for parent in page["messages"]:
            if last and (threads >= 5 or len(matches) >= 10):
                result["next_before"] = last
                return json.dumps(result, ensure_ascii=False)
            last = parent["ts"]
            ts = parent.get("thread_ts") or last
            key = f"{channel}:{ts}"
            posts = [parent]
            if parent.get("reply_count") and ts == last:
                threads += 1
                try:
                    replies = client.conversations_replies(channel=channel, ts=ts, limit=100)
                except Exception:
                    result["incomplete"] = "返信を取得できないスレッドがあります。"
                    result["partial_threads"].append(key)
                    threads = 5  # 制限時に続けて API を呼ばず、取得済みの親投稿までは検索する。
                else:
                    posts.extend(m for m in replies["messages"] if m.get("thread_ts") == ts and m["ts"] != ts)
                    if _more(replies):
                        result["partial_threads"].append(key)
            for message in posts:
                post = _post(message, allowed, bot)
                if not post or (i := post["text"].casefold().find(term)) < 0:
                    continue
                if len(matches) >= 10:
                    result["partial_threads"].append(key)
                    break
                post["text"] = post["text"][max(0, i - 100):i + len(term) + 140]
                matches.append({"thread_key": key, **post})
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor or threads >= 5 or len(matches) >= 10:
            break
        options["cursor"] = cursor
    if last and _more(page):
        result["next_before"] = last
    return json.dumps(result, ensure_ascii=False)


def read_thread(client, channel, allowed, thread, after=None, *, experiment=None):
    """実験ノートのキー、親投稿の時刻、Slack リンクのいずれかから会話を読む。"""
    ts = _parent(channel, thread)
    options = {"oldest": _timestamp(after)} if after else {}
    bot = _identity(client, channel)
    key = f"{channel}:{ts}"
    posts = []
    result = {"as_of": datetime.now(UTC).isoformat(timespec="seconds"), "thread_key": key, "messages": posts}
    if experiment and (details := experiment(key)):
        result["experiment"] = details
    budget, last = 12000, after
    for _ in range(3):
        try:
            page = client.conversations_replies(channel=channel, ts=ts, limit=100, **options)
        except Exception:
            if not posts and "experiment" not in result:
                raise
            result["incomplete"] = "Slack の会話をすべて取得できませんでした。"
            if last:
                result["next_after"] = last
            return json.dumps(result, ensure_ascii=False)
        for message in page["messages"]:
            if message["ts"] != ts and message.get("thread_ts") != ts:
                continue
            if after and message["ts"] == ts:
                continue
            post = _post(message, allowed, bot)
            if post:
                if posts and (len(post["text"]) > budget or len(posts) >= 50):
                    result["next_after"] = last
                    return json.dumps(result, ensure_ascii=False)
                if len(post["text"]) > budget:
                    post["text"] = post["text"][:budget]
                    post["truncated"] = True
                posts.append(post)
                budget -= len(post["text"])
            last = message["ts"]
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
        options["cursor"] = cursor
    if last and _more(page):
        result["next_after"] = last
    return json.dumps(result, ensure_ascii=False)
