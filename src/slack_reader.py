"""依頼元の研究チャンネルに限り、許可利用者と Bot 自身の投稿を資料として返す。"""

import json
import re
from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from slack_sdk.errors import SlackApiError

EXCLUDED_EVENT = "research_agent_excluded"


def _timestamp(value):
    if not re.fullmatch(r"[0-9]{1,16}\.[0-9]{1,6}", value):
        raise ValueError("Slack の投稿時刻を指定してください。")
    return value


def _archive_post(url, channel, *, require_slack=True):
    """Slack の投稿パスは、時刻から小数点を除いた番号を持つ。"""
    path = re.fullmatch(rf"/archives/{re.escape(channel)}/p([0-9]+)/?", url.path)
    if not path or (require_slack and not re.fullmatch(r"[a-zA-Z0-9-]+\.slack(?:-gov)?\.com", url.netloc)):
        raise ValueError("このチャンネルの Slack リンクを指定してください。")
    return path[1]


def permalink(client, channel, ts, *, pending=False):
    """指定したチャンネルの投稿だけを Slack のリンクとして使う。通信エラーの扱いは呼び出し側で決める。"""
    result = client.chat_getPermalink(channel=channel, message_ts=ts)
    url = result.get("permalink")
    if (result.get("ok", True) is not True or result.get("channel", channel) != channel
            or not isinstance(url, str) or not re.fullmatch(r"https://[^\s<>|]+", url)):
        raise ValueError("Slack の投稿リンクを確認できません。")
    parsed = urlsplit(url)
    if not parsed.hostname:
        raise ValueError("Slack の投稿先を確認できません。")
    if pending or parsed.path.startswith("/archives/"):
        post = _archive_post(parsed, channel, require_slack=pending)
        seconds, fraction = _timestamp(ts).split(".")
        if post != seconds + fraction and (pending or post != seconds + fraction.ljust(6, "0")):
            raise ValueError("Slack の投稿時刻が一致しません。")
    if pending:
        # 判断待ちには投稿のリンクと、返信先を開くための情報だけを渡す。
        base, _, query = url.partition("?")
        if len(url) > 2048 or "#" in base:
            raise ValueError("判断待ちの元の投稿を確認できません。")
        if not re.fullmatch(rf"thread_ts=[0-9]+\.[0-9]+(?:&cid={re.escape(channel)})?", query):
            return base
    return url


def _parent(channel, thread):
    """リンクは ID の抽出だけに使い、リンク先への通信はしない。"""
    if thread.startswith("https://"):
        url = urlsplit(thread)
        post = _archive_post(url, channel)
        ts = _timestamp(f"{post[:-6]}.{post[-6:]}")
        query = parse_qs(url.query)
        thread = query.get("thread_ts", [ts])[0]
    return _timestamp(thread.removeprefix(channel + ":"))


def member_channel(client, channel):
    """保存済みの設定を使う前に、依頼先が今も Bot の参加するチャンネルか確かめる。"""
    info = client.conversations_info(channel=channel)["channel"]
    if (info.get("id") != channel or not info.get("is_member") or info.get("is_archived")
            or info.get("is_im") or info.get("is_mpim")):
        return None
    return info


def internal_channel(client, channel):
    """参加中で、外部組織との共有がないと確認できたチャンネルに限る。"""
    info = member_channel(client, channel)
    return info if info and info.get("is_ext_shared") is False else None


def card_exists(client, admin, ts):
    """確認済みの管理先で、削除が確実なときだけ False。空の履歴や権限不足なら保留する。"""
    try:
        page = client.conversations_replies(channel=admin, ts=ts, limit=1)
    except SlackApiError as exc:
        return False if exc.response.get("error") in ("thread_not_found", "message_not_found") else None
    except OSError:
        return None
    messages = page.get("messages")
    if page.get("ok", True) is not True or not isinstance(messages, list):
        return None
    for message in messages:
        if message.get("ts") == ts and message.get("channel", admin) == admin:
            return message.get("subtype") != "tombstone"
    return None


def _identity(client, channel):
    if member_channel(client, channel) is None:
        raise ValueError("研究チャンネルへの参加を確認できません。")
    return client.auth_test()


def _pauses(state):
    from . import threadstate

    return [(Decimal(start), Decimal(end or "Infinity")) for start, end in threadstate.watch_pauses(state)]


def _thread_info(key, channel, allowed, scope, requester):
    """終了分析では検索の抜粋にも、スレッドを読むときと同じ閲覧範囲を適用する。"""
    if scope is None and requester is None:
        return (), {}
    from . import controls, threadstate

    state = threadstate.get(key)
    run = state.get("experiment")
    details = {}
    if run and scope is not None:
        if controls.readable_experiment(run, channel, allowed, scope):
            details = {k: run[k] for k in ("question", "source_thread") if run.get(k)}
            if requester is not None and "question" in details:
                details["question"] = redact(details["question"])
        elif requester is not None:
            return None, {}
    return _pauses(state) if requester is not None else (), details


def _post(channel, message, allowed, bot, *, pauses=(), requester=None):
    # 検索結果を組み立てる Bot の中でだけ読み込み、CLI に設定や認証情報を渡さない。
    from . import memory

    text = message.get("text", "")
    if not text.strip() or message.get("hidden") or message.get("is_ephemeral") or message.get("subtype") not in (
        None, "file_share", "bot_message", "thread_broadcast", "me_message"
    ):
        return None
    # タイムアウトなどで、送信した投稿 ID をまだ記録できていない間も除外する。
    if (message.get("metadata") or {}).get("event_type") == EXCLUDED_EVENT:
        return None
    if message.get("channel", channel) != channel or memory.excluded(channel, message["ts"]):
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
    elif pauses:
        # 停止中に編集した本文や、再開後にメンションを足した相談も自動では取り込まない。
        edited = (message.get("edited") or {}).get("ts")
        mentioned = bot.get("user_id") and f"<@{bot['user_id']}>" in text
        if edited or not mentioned:
            for ts in (message["ts"], edited):
                if not ts:
                    continue
                instant = Decimal(ts)
                if any(start < instant < end for start, end in pauses):
                    return None
    if requester is not None:
        if user != "Research Agent":
            user = "依頼者" if user == requester else "他の参加者"
        text = redact(text)
    # Slack の ts は照合用に保ち、期間を指定されたときに読み違えないよう日時も返す。
    posted = datetime.fromtimestamp(int(message["ts"].split(".")[0]), UTC)
    return {"ts": message["ts"], "posted_at": posted.isoformat(), "user": user, "text": text}


def _more(page):
    return page.get("has_more") or page.get("response_metadata", {}).get("next_cursor")


def _pages(listing, **options):
    """最後まで読めなければ、受領確認や棚卸しを確定させない。"""
    cursors = set()
    while True:
        page = listing(limit=100, **options)
        if page.get("ok", True) is not True:
            raise ValueError("Slack の履歴を確認できません。")
        yield page["messages"]
        if not _more(page):
            return
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor or cursor in cursors:
            raise ValueError("Slack の履歴の続きを確認できません。")
        cursors.add(cursor)
        options["cursor"] = cursor


def report_message(client, channel, thread, metadata):
    """送信結果が不明なときだけ、指定先で Bot 自身が送った親投稿または返信を探す。"""
    bot_id = client.auth_test().get("bot_id")
    if not isinstance(bot_id, str) or not bot_id:
        raise ValueError("Bot を確認できません。")
    listing = client.conversations_history if thread is None else client.conversations_replies
    options = {} if thread is None else {"ts": thread}
    for messages in _pages(listing, channel=channel, include_all_metadata=True, **options):
        for message in messages:
            if (message.get("bot_id") != bot_id or message.get("channel", channel) != channel
                    or message.get("hidden") or message.get("metadata") != metadata):
                continue
            parent, ts = message.get("thread_ts"), message.get("ts")
            if thread is None:
                # 返信が付いた親投稿は、自身の ts が thread_ts にも入る。
                if parent not in (None, ts) or message.get("subtype") not in (None, "bot_message"):
                    continue
            elif parent != thread or ts == thread:
                continue
            _timestamp(ts)
            return message


_CREDENTIAL = re.compile(
    r"(?:xox[a-z]-|xapp-|github_pat_|gh[pousr]_|(?<![A-Za-z])sk-)[\w-]+|ntn_[\w-]{20,}|AKIA[A-Z0-9]{16}|"
    r"(?i:(?:token|password|secret|api[_-]?key)['\"]?\s*[:=]\s*|bearer\s+)[^\n]+|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*"
)


# Hit@1 や Recall@5 の順位だけは残す。数値で始まるドメインはメールとして扱う。
_RANK = r"(?<=[A-Za-z])@(?![\w-]+\.[^\W\d_])[0-9]+(?![A-Za-z0-9_-]|\.\w)"
_UNSAFE_AT = r"(?<![\w.+-])[\w.+-]*(?!" + _RANK + r")@[\w.-]*"
_PRIVATE = re.compile(
    r"<(?:[@#!]|[a-z]+:)[^<>]*>|(?i:https?://|www\.)\S+|" + _UNSAFE_AT
    + r"|[UWCGABDT][A-Z0-9]{8,}|" + _CREDENTIAL.pattern
)


def contains_credential(text):
    return bool(_CREDENTIAL.search(text))


def contains_private_text(text):
    return bool(_PRIVATE.search(text))


def public_metric(point):
    """別の実験や夜間の棚卸しで引用できる指標名と単位に限る。"""
    label = point["name"] + " " + point["unit"]
    return not contains_private_text(label) and not any(c in label for c in "<>`")


def redact(text):
    return _PRIVATE.sub("［省略］", text)


def _excerpt(text, limit):
    text = redact(text)
    return text if len(text) <= limit else text[:limit] + "…"


def _context_posts(client, channel, thread, owner, bot, after, until, earlier):
    from . import threadstate

    posts = deque(maxlen=6)
    # 前日分は期間を広げず、返信が翌日になった依頼の投稿 ID だけを指定する。
    for request in [None, *reversed(earlier)]:
        if len(posts) == posts.maxlen:
            break
        pages = _pages(client.conversations_replies, channel=channel, ts=thread, oldest=request or f"{after:.6f}",
                       latest=request or f"{until:.6f}", inclusive=True)
        for messages in pages:
            # Slack の応答を待つ間に返信設定が変わった場合も反映する。
            pauses = _pauses(threadstate.get(f"{channel}:{thread}"))
            for message in messages:
                ts = message["ts"]
                if (message.get("channel", channel) != channel or (message.get("thread_ts") or ts) != thread
                        or float((message.get("edited") or {}).get("ts", ts)) > until):
                    continue
                if request:
                    if ts != request:
                        continue
                elif not after < float(_timestamp(ts)) <= until:
                    continue
                post = _post(channel, message, {owner}, bot, pauses=pauses)
                if not post:
                    continue
                if not request:
                    posts.append(post)
                elif post["user"] == owner:
                    posts.appendleft(post)
                    break
    return posts


def nightly_conversations(client, channel, allowed, threads, *, after, until, earlier=None, reviewed=None):
    """新しい順に指定された最大6スレッドで、対象期間の本人と当 Bot の発言だけを抜粋する。"""
    targets = [(ts, owner) for ts, owner in threads[:6] if owner in allowed]
    if not targets or until <= after or not internal_channel(client, channel):
        return []
    bot = client.auth_test()
    samples = []
    for thread, owner in targets:
        try:
            posts = _context_posts(client, channel, _timestamp(thread), owner, bot, after, until,
                                   (earlier or {}).get(thread, []))
        except SlackApiError as exc:
            if exc.response.get("error") == "thread_not_found":
                continue
            raise
        if posts:
            chat = []
            for post in posts:
                row = {"発言者": "Research Agent", "本文": _excerpt(post["text"], 400)}
                if post["user"] == owner:
                    row["発言者"] = "依頼者"
                if reviewed is not None:
                    # 受領確認が遅れた Bot の投稿も、整理を確定する直前に除外対象か照合する。
                    reviewed.add(post["ts"])
                chat.append(row)
            samples.append({"会話": chat})
    return samples


def search_slack(client, channel, allowed, query, before=None, *, scope=None, requester=None):
    """親投稿を新しい順に検索する。返信を読める量と、モデルに返す抜粋の数を制限する。"""
    term = query.strip().casefold()
    if not term:
        raise ValueError("検索語を指定してください。")
    options = {"latest": _timestamp(before)} if before else {}
    bot = _identity(client, channel)
    matches = []
    seen = set()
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
            if parent.get("channel", channel) != channel:
                continue
            ts = parent.get("thread_ts") or last
            key = f"{channel}:{ts}"
            has_replies = parent.get("reply_count") and ts == last
            if not has_replies and term not in parent.get("text", "").casefold():
                continue
            pauses, _ = _thread_info(key, channel, allowed, scope, requester)
            if pauses is None:
                continue
            posts = [parent]
            if has_replies:
                threads += 1
                try:
                    replies = client.conversations_replies(channel=channel, ts=ts, limit=100)
                except Exception:
                    result["incomplete"] = "返信を取得できないスレッドがあります。"
                    result["partial_threads"].append(key)
                    threads = 5  # 制限時に続けて API を呼ばず、取得済みの親投稿までは検索する。
                else:
                    if requester is not None:
                        pauses, _ = _thread_info(key, channel, allowed, scope, requester)
                        if pauses is None:
                            continue
                    posts.extend(m for m in replies["messages"] if m.get("thread_ts") == ts and m["ts"] != ts)
                    if _more(replies):
                        result["partial_threads"].append(key)
            for message in posts:
                # 「チャンネルにも送信」した返信は履歴と親の返信一覧の両方に現れる。
                if message["ts"] in seen:
                    continue
                post = _post(channel, message, allowed, bot, pauses=pauses, requester=requester)
                if not post or (i := post["text"].casefold().find(term)) < 0:
                    continue
                if len(matches) >= 10:
                    result["partial_threads"].append(key)
                    break
                post["text"] = post["text"][max(0, i - 100):i + len(term) + 140]
                matches.append({"thread_key": key, **post})
                seen.add(post["ts"])
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor or threads >= 5 or len(matches) >= 10:
            break
        options["cursor"] = cursor
    if last and _more(page):
        result["next_before"] = last
    return json.dumps(result, ensure_ascii=False)


def read_thread(client, channel, allowed, thread, after=None, *, scope=None, requester=None):
    """実験ノートのキー、親投稿の時刻、Slack リンクのいずれかから会話を読む。"""
    ts = _parent(channel, thread)
    options = {"oldest": _timestamp(after)} if after else {}
    bot = _identity(client, channel)
    key = f"{channel}:{ts}"
    posts = []
    result = {"as_of": datetime.now(UTC).isoformat(timespec="seconds"), "thread_key": key, "messages": posts}
    pauses, details = _thread_info(key, channel, allowed, scope, requester)
    if pauses is None:
        raise ValueError("この研究の実験スレッドを指定してください。")
    if details:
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
        if requester is not None:
            pauses, _ = _thread_info(key, channel, allowed, scope, requester)
            if pauses is None:
                raise ValueError("この実験の参照範囲が変わりました。")
        for message in page["messages"]:
            if message.get("channel", channel) != channel or (message.get("thread_ts") or message["ts"]) != ts:
                continue
            if after and message["ts"] == ts:
                continue
            post = _post(channel, message, allowed, bot, pauses=pauses, requester=requester)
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


_REFERENCE = re.compile(
    r"<?https?://[^\s<>]+>?|(?:(?:doi|arxiv|pmid)\s*[:：]\s*|10\.\d{4,9}(?:/|%2f))\S+",
    re.IGNORECASE,
)


def chunk_size(text, limit):
    """URL や文献 ID は次の投稿にまとめる。履歴で別の回答とつなぐ必要がなくなる。"""
    if len(text) <= limit:
        return len(text)
    for ref in _REFERENCE.finditer(text, 0, limit * 2):
        if 0 < ref.start() < limit < ref.end():
            return ref.start()
    return limit


_PAPER_ID = re.compile(
    r"(?<![\w./:@%?=&#-])(?:"
    r"(?:https?://(?:dx\.)?doi\.org/|doi\s*[:：]\s*)?"
    r"(?P<doi>10\.\d{4,9}/(?:[-._()/:a-z0-9]|;(?!10\.\d{4,9}/)){1,200})(?![-._()/:])|"
    r"(?:https?://(?:www\.)?arxiv\.org/(?:abs|pdf|html)/|arxiv\s*[:：]\s*)"
    r"(?P<arXiv>(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?)|"
    r"https?://aclanthology\.org/(?P<ACL>\d{4}\.[a-z0-9-]+\.\d+|[a-z]\d{2}-\d{4})|"
    r"(?:https?://pubmed\.ncbi\.nlm\.nih\.gov/|pmid\s*[:：]\s*)(?P<PMID>\d{1,9})|"
    r"https?://openreview\.net/(?:forum|pdf)\?id=(?P<OpenReview>[\w-]{1,64})"
    r")(?![\w%])", re.ASCII | re.IGNORECASE,
)


def _paper_ids(post):
    ids = []
    # URL 内の区切りを戻す。途中で切れた ID を別の文献として渡さない。
    text = re.sub("%2[fF]", "/", post["text"])
    for match in _PAPER_ID.finditer(text):
        if post.get("truncated") and match.end() == len(text):
            continue
        kind = match.lastgroup
        value = match[kind]
        if contains_credential(value) or "//" in value:
            continue
        if kind == "doi":
            value = value.lower().rstrip(".;:")
            if value.endswith(")") and value.count(")") > value.count("("):
                value = value[:-1]
        ids.append(f"{kind}:{value}")
    return list(dict.fromkeys(ids))


def _channel_papers(client, channel, after):
    """親は新しい順、各スレッドの返信は古い順。返信の途中だけ同じ親を再取得する。"""
    before, separator, resume = (after or "").partition(":")
    options = {"latest": _timestamp(before)} if after is not None else {}
    if separator:
        if Decimal(_timestamp(resume)) < Decimal(before):
            raise ValueError("返信の続きの指定を確認してください。")
        options["inclusive"] = True
    if not internal_channel(client, channel):
        raise ValueError("内部の研究チャンネルを確認できません。")
    bot = client.auth_test()
    posts = []
    result = {"posts": posts}
    budget = 12000

    def add(message, thread):
        nonlocal budget
        post = _post(channel, message, set(), bot)
        if not post:
            return True
        if len(post["text"]) > 12000:
            post.update(text=post["text"][:12000], truncated=True)
        if ids := _paper_ids(post):
            size = sum(map(len, ids))
            if posts and (len(posts) >= 50 or size > budget):
                return False
            posts.append({"thread_key": f"{channel}:{thread}", "posted_at": post["posted_at"], "ids": ids})
            budget -= size
        if post.get("truncated"):
            result["truncated"] = True
        return True

    try:
        page = client.conversations_history(channel=channel, limit=100, **options)
    except Exception:
        return {**result, "incomplete": "チャンネルの履歴を取得できませんでした。"}
    last, threads = None, 0
    for parent in page["messages"]:
        if parent.get("channel", channel) != channel:
            continue
        ts = _timestamp(parent["ts"])
        if before and Decimal(ts) >= Decimal(before) and not (resume and ts == before):
            continue
        if resume and ts != before:
            result["incomplete"] = "続きを読むスレッドを確認できませんでした。"
            resume = ""
        if parent.get("thread_ts") not in (None, ts):
            # チャンネルにも表示された返信は、親の返信一覧で一度だけ数える。
            last = ts
            continue
        if threads >= 5 or (not resume and not add(parent, ts)):
            return {**result, "next_after": last}
        last = ts
        if not parent.get("reply_count") and not resume:
            continue
        if len(posts) >= 50 or budget <= 0:
            # 最後の親だけで上限に達したら、返信は続きの要求で初めて読む。
            return {**result, "next_after": f"{ts}:{ts}"}
        threads += 1
        options = {"oldest": resume} if resume else {}
        start = previous = resume or ts
        resume = ""
        try:
            replies = client.conversations_replies(channel=channel, ts=ts, limit=100, **options)
        except Exception:
            result["incomplete"] = "返信を取得できないスレッドがあります。"
            threads = 5  # 制限時に API を続けて呼ばない。
            continue
        for message in replies["messages"]:
            if message.get("channel", channel) != channel or message.get("thread_ts") != ts:
                continue
            current = _timestamp(message["ts"])
            if Decimal(current) <= Decimal(previous):
                continue
            if not add(message, ts):
                return {**result, "next_after": f"{ts}:{previous}"}
            previous = current
        if previous == start:
            result["incomplete"] = "返信を確認できないスレッドがあります。"
        elif _more(replies):
            return {**result, "next_after": f"{ts}:{previous}"}
    if resume or (_more(page) and not last):
        result["incomplete"] = "チャンネルの履歴の続きを確認できませんでした。"
    if last and _more(page):
        result["next_after"] = last
    return result


def paper_history(client, channel, thread, after=None, *, scope="thread"):
    """当 Bot 投稿から文献 ID と時刻を返す。既出かどうかはモデルが照合する。"""
    if scope == "channel":
        return json.dumps(_channel_papers(client, channel, after), ensure_ascii=False)
    if scope != "thread":
        raise ValueError("文献履歴の範囲を確認してください。")
    page = json.loads(read_thread(client, channel, set(), thread, after))
    result = {key: page[key] for key in ("next_after", "incomplete") if key in page}
    posts = []
    for post in page["messages"]:
        if post.get("truncated"):
            result["truncated"] = True
        if ids := _paper_ids(post):
            posts.append({"posted_at": post["posted_at"], "ids": ids})
    return json.dumps({"posts": posts, **result}, ensure_ascii=False)
