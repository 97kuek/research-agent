"""Slack の入口。メンションとスレッド内の返信を受け、選択した CLI の結果を同じスレッドに返す。

先頭に fb を付けた依頼は、Bot のコードや設定を直すフィードバックとして feedback.py で扱う。
ガードが止めた操作は、依頼のメッセージのボタンで実行させる（approvals.py）。答えが出たら、依頼のメッセージは消す。
エージェントがその操作をせずに済ませて取り下げた依頼は、スレッドに出さない（出していたら消す）。
スレッドの前の投稿で CLI に届いていないもの（bot を呼ぶ前に書いた文や、まだ渡していない添付）も、依頼に添えて渡す（attachments.py）。
エージェントが作業場の outbox に置いたファイルは、返信のあとにスレッドへ添付する（workspace.py）。
1 つのスレッドでターンが続いても、段取りは引き継ぐ（plan.py）。
bot の再起動で止まったターンは、次の起動でスレッドに知らせて、同じセッションで 1 回だけ続けさせる（resume_thread）。
"""

import hashlib
import json
import logging
import re
import secrets
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

from . import approvals, attachments, config, controls, experiments, feedback, model_updates
from . import profiles, ratings, request_tools, scheduler, sessions, threadstate, workspace
from .claude import run_claude
from .cli import stop_leftovers
from .codex import run_codex
from .config import (
    ALLOWED_USER_IDS,
    APPROVE_ACTION,
    APPROVE_PATTERN,
    CANCEL_PATTERN,
    DIFF_MAX_LEN,
    EFFORT_PATTERN,
    EFFORTS,
    FEEDBACK_PATTERN,
    LISTENER_WORKERS,
    MAX_ATTACHMENT_BYTES,
    MAX_UPLOADS,
    MODELS,
    PLAN_ENV,
    REJECT_ACTION,
    REJECT_PATTERN,
    RESTART_GIVE_UP,
    RESTART_NOTICE,
    RUNTIME_DIR,
    SLACK_APP_TOKEN,
    SLACK_BOT_TOKEN,
    SLACK_CHUNK,
    THREAD_HISTORY_MAX_LEN,
    THREAD_MESSAGE_SUBTYPES,
    TIMEOUT_CONTINUES,
    TIMEOUT_GIVE_UP,
    TIMEOUT_NOTICE,
    TIMEOUT_SEC,
    WORK_DIR,
)
from .plan import PlanReporter
from .prompts import render
from .status import StatusReporter
from .usage import Usage

# Bolt は App を作った時点のログレベルを引き継ぐので、App より先に設定する
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger(__name__)

app = App(token=SLACK_BOT_TOKEN, listener_executor=ThreadPoolExecutor(max_workers=LISTENER_WORKERS))
thread_locks = defaultdict(threading.RLock)
seen_events = set()


def pick_model(prompt):
    """メンション直後の独立した 1 語だけを選択とみなし、本文のモデル名は保つ。"""
    words = prompt.split(maxsplit=1)
    if words and (name := unicodedata.normalize("NFKC", words[0]).lower()) in MODELS:
        return name, words[1] if len(words) > 1 else ""
    return None, prompt


def pick_effort(prompt, *, after_model=False):
    """メッセージからエフォートを選び、(エフォート, 指定を除いたプロンプト) を返す。指定がなければエフォートは None。"""
    words = prompt.split(maxsplit=1)
    if words and (after_model or len(words) == 1) and (level := words[0].lower()) in EFFORTS:
        return level, words[1] if len(words) > 1 else ""
    if m := EFFORT_PATTERN.match(prompt):
        return m.group(1).lower(), prompt[m.end():].strip()
    return None, prompt


def post_chunks(client, channel, thread_ts, text, last_blocks=(), footer=None, *, rate=False):
    """長い文は分けて投稿し、投稿したメッセージの ts をすべて返す。thread_ts が None ならチャンネルに投稿する。

    last_blocks は最後のメッセージに足すブロック（ボタンなど）。
    """
    posted = []
    chunks = [text[i : i + SLACK_CHUNK] for i in range(0, len(text), SLACK_CHUNK)] or [""]
    for index, chunk in enumerate(chunks):
        blocks = [{"type": "markdown", "text": chunk}]
        last = index == len(chunks) - 1
        if last:
            blocks.extend(last_blocks)
            if footer:
                blocks.append({"type": "context", "elements": [{"type": "plain_text", "text": footer}]})
                chunk += "\n\n" + footer  # 通知、読み上げ、プレーンテキストでの再送にも残す
            if rate:
                blocks.append(ratings.buttons())
        try:
            res = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=chunk, blocks=blocks)
        except SlackApiError as exc:
            # タイムアウトなど成否不明のときに、同じ返信を二重に投稿しない。
            if exc.response.get("error") not in {"invalid_blocks", "invalid_blocks_format"}:
                raise
            res = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=chunk)
            if last_blocks and last:
                posted.append(res["ts"])
                res = client.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                               text="直前のコマンドを確認してください。", blocks=list(last_blocks))
        else:
            if last and rate:
                ratings.register(channel, thread_ts, res)
        posted.append(res["ts"])
    return posted


_NOTICE = object()


def post_reply(client, channel, thread_ts, text, footer=_NOTICE):
    """通常・実験・定期の最終回答は footer を渡す（計測不能なら None）。通知には評価を付けない。"""
    final = footer is not _NOTICE
    return post_chunks(client, channel, thread_ts, text, footer=footer if final else None, rate=final)[-1]


def accept(event):
    """二重に届いたイベントと、許可していないユーザーのメッセージを除外する。"""
    # 再接続時などに同じイベントが二重に届くことがある
    event_key = f"{event['channel']}:{event['ts']}"
    if event_key in seen_events:
        return False
    seen_events.add(event_key)
    if event.get("user") not in ALLOWED_USER_IDS:
        log.info("ignored message from %s", event.get("user"))
        return False
    return True


def permalink(client, channel, ts):
    try:
        return client.chat_getPermalink(channel=channel, message_ts=ts)["permalink"]
    except Exception:
        log.warning("could not get permalink for %s:%s", channel, ts)
        return ""


def thread_history(client, channel, thread_ts, exclude_ts):
    """スレッドのやりとりを「利用者: / bot:」の行にして返す（フィードバックの文脈として CLI に渡す）。"""
    try:
        messages = client.conversations_replies(channel=channel, ts=thread_ts, limit=100)["messages"]
    except Exception:
        log.warning("could not read thread %s:%s", channel, thread_ts)
        return ""
    lines = [
        f"{'bot' if m.get('bot_id') else '利用者'}: {m.get('text', '')}"
        for m in messages
        if m.get("ts") != exclude_ts and m.get("text") and m.get("user") in ALLOWED_USER_IDS
    ]
    return "\n".join(lines)[-THREAD_HISTORY_MAX_LEN:]


def report(client, text):
    """フィードバック反映の報告チャンネルに投稿する（channels.toml で設定していなければ何もしない）。"""
    try:
        if channel := profiles.report_channel(client):
            post_reply(client, channel, None, text)
    except Exception:
        log.exception("failed to post report")


def route(client, event, prompt, model, effort=None):
    """依頼を振り分ける：確認待ちのフィードバックへの返事 / 承認待ちの操作への返事 /
    fb 付きの新しいフィードバック / 通常の依頼。effort はメッセージで指定したエフォート（なければチャンネルの既定）。"""
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    key = sessions.thread_key(channel, thread_ts)
    admin = (channel == config.ADMIN_CHANNEL_ID and event.get("user") in config.ADMIN_USER_IDS
             and event.get("user") in ALLOWED_USER_IDS)
    if admin:
        with thread_locks[key]:
            if (feedback.pending() or {}).get("thread") == key:
                answer = unicodedata.normalize("NFKC", prompt).strip()
                if CANCEL_PATTERN.match(answer):
                    finish_feedback(client, key, approve=False)
                elif APPROVE_PATTERN.match(answer):
                    post_reply(client, channel, thread_ts, "差分を確認し、ボタンで承認してください。")
                else:
                    try:
                        feedback.add_request()
                    except RuntimeError:
                        post_reply(client, channel, thread_ts, "保存済みです。送信結果を確認してください。")
                        return
                    threadstate.update(key, feedback_card=None)
                    handle_request(client, event, f"【修正の依頼】{prompt}", model, effort, feedback_mode=True)
                return
    if approvals.pending(key):
        answer = unicodedata.normalize("NFKC", prompt).strip()
        approve, reject = APPROVE_PATTERN.match(answer), REJECT_PATTERN.match(answer)
        if approve or reject:
            finish_approval(client, event, model, effort, approve=bool(approve))
            return
        # 承認の返事でなければ、承認待ちは取り下げて、新しい指示として扱う
        approvals.withdraw(key)
        clear_approval_messages(client, channel, key)
        prompt = render("withdrawn", prompt=prompt)
    if not admin or not (m := FEEDBACK_PATTERN.match(prompt)):
        handle_request(client, event, prompt, model, effort)
        return
    request = prompt[m.end() :].strip()
    if not request and not event.get("files"):
        post_reply(client, channel, thread_ts, "何を直しましょう？")
        return
    if event.get("thread_ts") and (history := thread_history(client, channel, thread_ts, event["ts"])):
        request += f"\n\n【このスレッドのやりとり】\n{history}"
    request_feedback(client, event, request, model, effort)


def request_feedback(client, event, request, model=None, effort=None):
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    key = sessions.thread_key(channel, thread_ts)
    with thread_locks[key]:
        try:
            busy = feedback.start(key, permalink(client, channel, thread_ts))
        except Exception:
            log.exception("failed to start feedback")
            post_reply(client, channel, thread_ts, "修正用の作業場を準備できませんでした。")
            return
        if busy:
            link = f"[確認待ちの修正案]({busy['permalink']})" if busy.get("permalink") else "確認待ちの修正案"
            post_reply(client, channel, thread_ts, f"{link}があります。そちらを閉じてから fb で再度依頼してください。")
            return
        sessions.register(key)
        handle_request(client, event, f"【Bot の修正依頼】{request}", model, effort, feedback_mode=True)


def post_proposal(client, channel, thread_ts, is_error):
    """全文を提示した版だけを承認対象にする。編集や配信に失敗した案は再編集できる。"""
    key = sessions.thread_key(channel, thread_ts)
    pending = feedback.pending()
    if not pending or pending["thread"] != key:
        return
    try:
        diff, broken = feedback.proposal()
        if not diff:
            feedback.discard()
            post_reply(client, channel, thread_ts, "差分がないため、修正案を閉じました。")
            return
        if len(diff) > DIFF_MAX_LEN:
            uploaded = client.files_upload_v2(channel=channel, thread_ts=thread_ts, content=diff,
                                               filename="changes.patch", title="変更内容の全文")
            if not uploaded.get("ok") or not uploaded.get("files"):
                raise RuntimeError("差分を添付できませんでした。")
        else:
            shown = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text="変更内容の全文",
                       blocks=[{"type": "section", "text": {"type": "plain_text", "text": diff, "emoji": False}}])
            if not shown.get("ts") or not shown.get("ok", True) or shown.get("channel", channel) != channel:
                raise RuntimeError("差分の表示を確認できませんでした。")
        if broken or is_error:
            problem = "構文エラー　" + "、".join(broken) if broken else "編集が途中で止まりました。"
            post_reply(client, channel, thread_ts, problem + " 修正内容を返信するか「やめる」で閉じてください。")
            return
        feedback.mark_shown(diff)
        token = secrets.token_hex(16)
        remote = pending["remote"]
        label = "PR を作成" if remote else "ブランチに保存"
        destination = pending["destination"] if remote else "ローカルの修正用リポジトリ"
        text = f"保存先　{destination}　{pending['branch']}\n追加の修正は、このスレッドに返信してください。"
        buttons = [{"type": "button", "action_id": "feedback_" + choice, "value": token,
                    "text": {"type": "plain_text", "text": title}}
                   for choice, title in (("approve", label), ("reject", "却下"))]
        posted = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text,
                    blocks=[{"type": "section", "text": {"type": "plain_text", "text": text}},
                            {"type": "actions", "elements": buttons}])
        if not posted.get("ts") or not posted.get("ok", True) or posted.get("channel", channel) != channel:
            raise RuntimeError("承認ボタンの表示を確認できませんでした。")
        threadstate.update(key, feedback_card=dict(ts=posted["ts"], token=token, branch=pending["branch"],
                                                   digest=feedback.pending()["review"]["digest"]))
    except Exception:
        log.exception("failed to post proposal")
        post_reply(client, channel, thread_ts, "差分の検査か表示に失敗しました。修正を依頼するか「やめる」で閉じてください。")


def finish_feedback(client, key, approve):
    channel, thread_ts = key.split(":", 1)
    try:
        if approve:
            saved = feedback.approve()
            if saved.get("url"):
                text = f"PR を作成しました。{saved['url']}\n本番への反映は管理者が行ってください。"
                report(client, f"PR #{saved['number']}　{saved['url']}")
            else:
                text = f"修正用ブランチに保存しました。\n`{saved['repo']}`　`{saved['branch']}`\n本番は変更していません。"
        else:
            feedback.discard()
            text = "修正案を破棄しました。"
        threadstate.update(key, feedback_card=None)
    except Exception:
        log.exception("failed to finish feedback")
        text = "処理の完了を確認できません。保存先と差分を確認してください。"
    post_reply(client, channel, thread_ts, text)


@app.action(re.compile(r"^feedback_(approve|reject)$"))
def on_feedback(ack, body, client):
    ack()
    user, channel = body["user"]["id"], body["channel"]["id"]
    if user not in ALLOWED_USER_IDS or user not in config.ADMIN_USER_IDS or channel != config.ADMIN_CHANNEL_ID:
        return
    message, action = body["message"], body["actions"][0]
    key = sessions.thread_key(channel, message.get("thread_ts", ""))
    with thread_locks[key]:
        card = threadstate.get(key).get("feedback_card")
        pending = feedback.pending() or {}
        review = pending.get("review") or {}
        if (not card or pending.get("thread") != key or card["ts"] != message.get("ts")
                or card["token"] != action.get("value") or card["branch"] != pending.get("branch")
                or not review.get("shown") or card["digest"] != review.get("digest")):
            return
        finish_feedback(client, key, approve=action["action_id"] == "feedback_approve")


def finish_approval(client, event, model, effort, approve, ids=None, message_ts=None):
    """承認待ちの操作を閉じ、結果を伝えて CLI に続きをさせる。承認なら、同じコマンドが 1 回だけ通るようになる。

    実行できるのは、ボタンを押したメッセージに全文を掲示した分だけ。
    もう答えが出ていたら、何もしない（ボタンの 2 度押しなど）。
    """
    key = sessions.thread_key(event["channel"], event.get("thread_ts") or event["ts"])
    # 長い依頼は最後の投稿まで届いて初めて承認できる。ターン終了を待つ間に届いた依頼も対象外。
    with thread_locks[key]:
        shown = []
        for request in threadstate.get(key).get("approval_messages", []):
            last_ts = request["ts"][-1]
            if Decimal(last_ts) >= Decimal(event["ts"]):
                continue
            if ids is None or (last_ts == message_ts and request["ids"] == ids):
                shown.extend(request["ids"])
        if not shown:
            return
        if approve and (ids is None or not message_ts):
            post_reply(client, event["channel"], event.get("thread_ts") or event["ts"], "コマンドを確認し、承認ボタンを押してください。")
            return
        clear_approval_messages(client, event["channel"], key, shown)
        items = approvals.approve(key, shown, button=True) if approve else approvals.withdraw(key, shown)
    if not items:
        return
    if not approve:
        prompt = render("rejected")
        handle_request(client, event, prompt, model, effort)
        return
    waited = int((time.time() - min(item["at"] for item in items)) // 60)
    commands = "\n".join(f"```\n{item['command']}\n```" for item in items)
    prompt = render("approved", now=time.strftime("%H:%M"), waited=waited, commands=commands)
    handle_request(client, event, prompt, model, effort, approved_scopes={item.get("scope") for item in items})


def approval_buttons(ids):
    """承認の依頼に付けるボタン。押したメッセージの分だけに答えられるよう、value に承認 ID を入れる。

    スマホで触っただけでコマンドが走らないよう、承認には確認を挟む。却下は何も実行しないので挟まない。
    """
    value = ",".join(ids)
    confirm = {
        "title": {"type": "plain_text", "text": "承認する？"},
        "text": {"type": "plain_text", "text": "このコマンドを実行するよ"},
        "confirm": {"type": "plain_text", "text": "実行する"},
        "deny": {"type": "plain_text", "text": "戻る"},
    }
    return [{
        "type": "actions",
        "elements": [
            {"type": "button", "action_id": APPROVE_ACTION, "text": {"type": "plain_text", "text": "承認"}, "style": "primary", "value": value, "confirm": confirm},
            {"type": "button", "action_id": REJECT_ACTION, "text": {"type": "plain_text", "text": "却下"}, "value": value},
        ],
    }]


def post_approval_requests(client, channel, thread_ts, key):
    """ガードが承認待ちに積んだ操作を、ボタンを付けてスレッドに出す。ターンの終わりに呼ぶ。

    エージェントが取り下げた操作（agent-approval）は出さない。前に出した依頼を取り下げていたら、そのメッセージを消し、
    同じメッセージで待っていた残りは、新しいものと一緒に出し直す。
    理由はエージェント向けの説明が続くので、1 文目からカッコ書きを除いて見せる。コマンドは、承認すると走るものなので削らない。
    """
    # Slack への投稿が全部成功したときだけ、メッセージとその承認 ID を一緒に記録する。
    pending = {item["id"]: item for item in approvals.pending(key)}
    requests = threadstate.get(key).get("approval_messages", [])
    withdrawn = {i for request in requests for i in request["ids"] if i not in pending}
    shown = {i for request in requests if not withdrawn.intersection(request["ids"]) for i in request["ids"]}
    if withdrawn:
        clear_approval_messages(client, channel, key, withdrawn)
    items = [item for i, item in pending.items() if i not in shown]
    if not items:
        return
    lines = [
        f"🔐 承認待ち：{re.sub(r'（[^）]*）', '', item['reason'].split('。')[0])}\n```\n{item['command']}\n```"
        for item in items
    ]
    ids = [item["id"] for item in items]
    posted = post_chunks(client, channel, thread_ts, "\n".join(lines), approval_buttons(ids))
    threadstate.update(key, approval_messages=threadstate.get(key).get("approval_messages", []) + [{"ts": posted, "ids": ids}])


def clear_approval_messages(client, channel, key, ids=None):
    """答えが出たか、取り下げた承認の依頼のメッセージを消す。スマホで読むときに邪魔になるため。ids を渡すと、その承認 ID のメッセージだけ。

    CLI はこのメッセージを読んでいない（コマンドはガードの返事と【承認】の依頼で受け取る）ので、消しても文脈は変わらない。
    何を承認したかは guard.log に残る。
    """
    requests = threadstate.get(key).get("approval_messages", [])
    answered = [request for request in requests if ids is None or set(request["ids"]) & set(ids)]
    for request in answered:
        for ts in request["ts"]:
            try:
                client.chat_delete(channel=channel, ts=ts)
            except Exception as e:
                log.warning("could not delete the approval request %s: %s", ts, e)
    threadstate.update(key, approval_messages=[request for request in requests if request not in answered])


def upload_outbox(client, channel, thread_ts, outbox, *, limit=MAX_UPLOADS):
    """Slack で成功を確認できた添付だけを送信済みにする。成否不明の自動再送は避ける。"""
    files = workspace.unsent(outbox)
    notices = []
    for path in files[:limit]:
        sent = False
        try:
            size = path.stat().st_size
            if size > MAX_ATTACHMENT_BYTES:
                notices.append(f"{path.name} は容量の上限を超えたため添付しませんでした。")
            else:
                response = client.files_upload_v2(channel=channel, thread_ts=thread_ts, file=str(path), filename=path.name, title=path.name)
                sent = response.get("ok") is True
                if not sent:
                    notices.append(f"{path.name} の添付を確認できませんでした。")
        except Exception:
            log.exception("failed to upload %s", path)
            notices.append(f"{path.name} の添付を確認できませんでした。")
        try:
            workspace.archive(path, sent=sent)
        except (OSError, ValueError):
            log.exception("failed to archive %s", path)
            notices.append(f"{path.name} の送信状態を記録できませんでした。")
    if len(files) > limit:
        notices.append(f"添付は 1 回 {MAX_UPLOADS} 件までなので、残り {len(files) - limit} 件は次の返信で送ります。")
    if notices:
        post_reply(client, channel, thread_ts, "\n".join(notices))


def thread_brief(client, channel, thread_ts, key):
    """スレッドの題と URL を、システムプロンプトに足す文にする。

    システムプロンプトが変わると Claude のキャッシュが切れるので、一度取ったら取り直さない。
    """
    brief = threadstate.get(key).get("brief")
    if not brief or brief.get("user") not in ALLOWED_USER_IDS:
        try:
            root = client.conversations_replies(channel=channel, ts=thread_ts, limit=1)["messages"][0]
        except Exception:
            log.warning("could not read the first message of %s:%s", channel, thread_ts)
            return render("thread", title="分からない", url="分からない", thread_ts=thread_ts)
        # ほかの人が立てたスレッドの本文は、システムプロンプトに入れない
        text = root.get("text", "") if root.get("user") in ALLOWED_USER_IDS else ""
        _, text = pick_effort(re.sub(r"<@[A-Z0-9]+>", "", text).strip())
        brief = {"title": (text.splitlines() or [""])[0][:100], "url": permalink(client, channel, thread_ts), "user": root.get("user")}
        threadstate.update(key, brief=brief)
    return render("thread", title=brief["title"] or "分からない", url=brief["url"] or "分からない", thread_ts=thread_ts)


def run_turn(client, channel, thread_ts, prompt, resume, model, profile, on_event, env, continues):
    """選択した CLI を動かす。時間切れになったら、同じセッションで continues 回まで続きをさせる。"""
    spec = MODELS[model]
    if profile.request_dir:
        profile = replace(profile, prompt=profile.prompt + "\n\n" + render("research_report"))
    runner = run_codex if spec["provider"] == "codex" else run_claude
    session = {"id": resume}

    def track(event):
        session["id"] = event.get("session_id") or session["id"]
        on_event(event)

    minutes = TIMEOUT_SEC // 60
    for attempt in range(continues + 1):
        try:
            return runner(prompt, session["id"], spec["id"], profile, track, env)
        except subprocess.TimeoutExpired:
            log.warning("%s timed out after %d s (attempt %d) in %s:%s", model, TIMEOUT_SEC, attempt + 1, channel, thread_ts)
            if attempt < continues:
                post_reply(client, channel, thread_ts, TIMEOUT_NOTICE.format(minutes=minutes))
                prompt = render("timeout", minutes=minutes)
    return TIMEOUT_GIVE_UP.format(minutes=minutes, times=continues + 1), session["id"], True


def handle_request(client, event, prompt, model, effort=None, feedback_mode=False, resumed=False, saved_scope=None, saved_files=(), approved_scopes=None):
    """1 件の依頼を処理する：CLI 実行（ステータス更新）→ スレッドに返信。

    返信のあとに、ガードが止めた操作の承認の案内と、outbox のファイルを出す。
    作業場を git で同期するチャンネルでは、実行の前に pull し、終わったらローカルで commit する。
    feedback_mode では Bot の修正案を作らせ、返答のあとに差分と確認の案内を貼る。
    それ以外は、受けてから返信するまでを記録し、bot が途中で止まったら次の起動で続きをさせる（resume_thread）。
    resumed はその続きの実行で、また止まっても、もう続けない。
    """
    channel = event["channel"]
    ts = event["ts"]
    thread_ts = event.get("thread_ts") or ts
    key = sessions.thread_key(channel, thread_ts)

    profile = profiles.for_channel(client, channel)
    # CLI の履歴には以前許可されていた人の投稿や添付もある。利用者の範囲が変わったら再開しない。
    members = hashlib.sha256(json.dumps(sorted(ALLOWED_USER_IDS)).encode()).hexdigest()
    scope = [str(profile.work_dir.resolve()), profile.name, profile.guard, members]
    if saved_scope is not None and scope != saved_scope:
        post_reply(client, channel, thread_ts, "作業場または権限設定が変わったため、前の依頼を再開しませんでした。")
        return
    selected = threadstate.get(key)
    default = model_updates.default_for(channel, profile)
    model = model or selected.get("model") or default
    if "model" not in selected and not feedback_mode:
        threadstate.update(key, model=model)
    approval_scope = json.dumps([*scope, model])
    if approved_scopes is not None and approved_scopes != {approval_scope}:
        post_reply(client, channel, thread_ts, "実行先かモデルが変わったため、承認した操作を再開しませんでした。")
        return
    effort = effort or selected.get("effort")
    provider = MODELS[model]["provider"]
    if effort:
        profile = replace(profile, effort=effort)
    request = prompt
    files = [Path(path) for path in saved_files]
    if saved := attachments.download(event):
        files.extend(path for path, _ in saved)
        prompt = "\n\n".join([prompt or "（本文なし。添付ファイルを確認して）", attachments.describe(saved)])
    if not feedback_mode and not resumed and event.get("thread_ts"):
        # CLI を替えた直後は保存済みの依頼と回答を使い、Slack の過去の全文を重ねて渡さない。
        new_session = not sessions.get(key, provider, scope) and "context" not in selected
        if found := attachments.earlier(client, channel, thread_ts, ts, new_session):
            files.extend(path for _, saved in found for path, _ in saved)
            prompt += "\n\n" + attachments.describe_earlier(found)
    outbox = None
    target = controls.scope(profile)
    if feedback_mode:
        profile = feedback.profile(profile)
    else:
        profile = controls.improved(profile, channel)
        outbox = workspace.outbox_dir(profile.work_dir, thread_ts)
        profile = profiles.allow_edit(profile, outbox)
        profile = replace(profile, prompt=profile.prompt + "\n\n" + render("outbox", dir=outbox))
        if profile.guard:
            profile = replace(profile, prompt=profile.prompt + "\n\n" + thread_brief(client, channel, thread_ts, key))
    env = {"AGENT_THREAD": key, "AGENT_SCOPE": approval_scope}
    if provider == "claude":
        profile = replace(profile, prompt=profile.prompt + "\n\n" + (config.PROFILES_DIR / "claude.md").read_text())
        env.update(PLAN_ENV)
    commit_message = "Update research workspace"
    turn = nullcontext()
    if not feedback_mode:
        # 順番待ちのあいだも記録する。CLI に届く前に止まっても続けられるよう、依頼の文も残す
        turn = threadstate.turn(
            key, ts, user=event.get("user"), prompt=prompt, model=model, effort=profile.effort,
            resumed=resumed, scope=scope, files=[str(path) for path in files],
        )
    # 同じスレッドの依頼は 1 件ずつ順に処理する（同じセッションを同時に再開しないため）
    with turn, thread_locks[key], workspace.synced(profile, commit_message) as sync_errors, tempfile.TemporaryDirectory() as directory:
        prepared = None
        report_context = None
        run = threadstate.get(key).get("experiment") if not feedback_mode else None
        if not feedback_mode and not approved_scopes and event.get("user") in ALLOWED_USER_IDS:
            prepared = controls.prepare(directory, event["user"], channel, thread_ts,
                                        experiments=profile.name == "research" and profile.guard,
                                        paper=experiments.can_publish(run, event["user"], channel, target))
            hint = (config.PROFILES_DIR / "interactive.md").read_text()
            if prepared[0]["experiments"]:
                hint += "\n" + render("experiment")
                if prepared[0]["paper"]:
                    hint += "\n" + render("paper_figure")
            if prepared[0]["improvements"]:
                hint += "\n" + render("improvement")
                if prepared[0]["experiments"]:
                    hint += "\n" + render("default_model")
            profile = replace(profile, request_dir=Path(directory), prompt=profile.prompt + "\n\n" + hint)
            report_context = prepared[0]
        elif not feedback_mode and approved_scopes and event.get("user") in ALLOWED_USER_IDS:
            report_context = request_tools.report_only(Path(directory))
            profile = replace(profile, request_dir=Path(directory))
        if not feedback_mode:
            history, prior = threadstate.handoff(key, scope, provider, ALLOWED_USER_IDS)
            # 復旧用に保存した依頼は引き継ぎを含まない。起動前に中断した場合もここで付ける。
            prompt += history
            if run and run["scope"] == target and run["owner"] in ALLOWED_USER_IDS:
                status = f"終了コード {run['code']}" if run.get("code") is not None else "終了は未確認"
                prompt += (f"\n\n【実験ノート {key}】{run['title']}　{status}\n{run['command']}"
                           "\n測定値は作業場の EXPERIMENTS.sqlite3 で確認できる。")
                if prepared and prepared[0]["paper"]:
                    plot = run["figure"]
                    prompt += f"\n終了時の図（資料）　{plot['kind']}　指標名と単位 {json.dumps(plot['labels'], ensure_ascii=False)}"
                elif run.get("artifact") and run["owner"] == event.get("user"):
                    prompt += f"\n実験が生成した図（資料）　{run['artifact']['name']}.png　出所は同じ実験の出力ログを参照。"
            if prior and history:
                prompt += "\n前の添付ファイル\n" + "\n".join(prior)
            files_for_cli = [*map(Path, prior), *files]
        else:
            files_for_cli = files
        profile = replace(profile, attachments=tuple(dict.fromkeys(files_for_cli)))
        status = StatusReporter(client, channel, thread_ts, MODELS[model]["label"], profile.effort)
        status.start()
        plan = PlanReporter(client, channel, thread_ts, None if feedback_mode else key, on_post=status.refresh)
        plan.start()

        resume = feedback.session() if feedback_mode else sessions.get(key, provider, scope)
        usage = Usage(key, model, profile.effort, resume, feedback_mode)

        def on_event(event):
            usage.on_event(event)
            status.on_event(event)
            plan.on_event(event)
            # bot が途中で止まっても同じセッションで続けられるよう、分かったらすぐに残す
            if not feedback_mode and (session := event.get("session_id")) and session != sessions.get(key, provider, scope):
                sessions.save(key, session, provider, scope)

        try:
            continues = 0 if feedback_mode else TIMEOUT_CONTINUES
            result, session_id, is_error = run_turn(client, channel, thread_ts, prompt, resume, model, profile, on_event, env, continues)
            if provider == "claude" and is_error and resume and "No conversation found" in result:
                # 作業場を変えたチャンネルでは、前の作業場で始めたセッションを再開できないので、新しく始める
                log.warning("session %s not found in %s; starting a new one", resume, profile.work_dir)
                result, session_id, is_error = run_turn(client, channel, thread_ts, prompt, None, model, profile, on_event, env, continues)
        except Exception as e:
            log.error("%s execution failed (%s)", model, type(e).__name__)
            result, session_id, is_error = f"実行エラー（{MODELS[model]['label']}）。CLI と作業場の設定を確認してください。", None, True
        footer = usage.finish(is_error)
        if session_id:
            if feedback_mode:
                feedback.set_session(session_id)
            else:
                sessions.save(key, session_id, provider, scope)

        status.stop()
        try:
            # 返信より先に、待っていることを段取りに添える（実行のあいだに積まれた承認から分かる）
            plan.finish(not feedback_mode and bool(approvals.pending(key)))
        except Exception:
            log.exception("failed to finish the plan")
        try:
            report = None
            if report_context and not is_error:
                report = request_tools.read_report(Path(directory), report_context)
            if report:
                try:
                    valid = (event.get("user") in ALLOWED_USER_IDS
                             and controls.current_profile(client, channel, target) is not None)
                except Exception:
                    log.exception("could not verify report destination")
                    valid = False
                if not valid:
                    for path in workspace.unsent(outbox):
                        workspace.archive(path, sent=False)
                    post_reply(client, channel, thread_ts, "送信先と権限を確認できず、回答と添付を保留しました。")
                    return
                # この後に中断したら、添付の成否が分からないので自動で再実行しない。
                threadstate.end_turn(key, ts)
                result = workspace.report_reply(client, channel, thread_ts, outbox, report)
            post_reply(client, channel, thread_ts, result, footer=footer)
            if feedback_mode:
                post_proposal(client, channel, thread_ts, is_error)
            else:
                # 配信後に添付が失敗しても、完了済みの CLI を再実行しない。
                threadstate.end_turn(key, ts)
                if not is_error and event.get("user") in ALLOWED_USER_IDS:
                    threadstate.remember(key, scope, provider, event["user"], request, result, files)
                post_approval_requests(client, channel, thread_ts, key)
                upload_outbox(client, channel, thread_ts, outbox, limit=MAX_UPLOADS - int(bool(report)))
                if not is_error and prepared and event["user"] in ALLOWED_USER_IDS:
                    notice = controls.submit(client, key, event["user"], model, profile.effort, target, directory, prepared)
                    if notice:
                        post_reply(client, channel, thread_ts, notice)
        except Exception:
            log.exception("failed to post reply")
            status.clear()
    if sync_errors:
        post_reply(client, channel, thread_ts, "\n".join(sync_errors))


def resume_thread(key, turns):
    """bot が止まって終わらなかったターン（threadstate.turn の記録）を、スレッドに知らせてから順に続けさせる。

    続けるのは 1 回だけ。続きの実行がまた止まったら、知らせるだけにする。承認はガードが今までどおり止める。
    """
    channel, thread_ts = key.split(":", 1)
    client = app.client
    turns = {ts: turn for ts, turn in turns.items() if turn.get("user") in ALLOWED_USER_IDS}
    if not turns:
        return
    fresh = {ts: turn for ts, turn in turns.items() if not turn.get("resumed")}
    log.info("resuming %d of %d unfinished turns in %s", len(fresh), len(turns), key)
    lines = ([RESTART_GIVE_UP] if len(fresh) < len(turns) else []) + ([RESTART_NOTICE] if fresh else [])
    try:
        post_reply(client, channel, thread_ts, "\n".join(lines))
    except Exception:
        log.exception("failed to post the restart notice to %s", key)
    if not fresh:
        # 続けないので、進行中のままの段取りを「返事を待ってる」に戻す
        refresh_plan(key)
    for ts, turn in fresh.items():
        event = {"channel": channel, "ts": ts, "thread_ts": thread_ts, "user": turn.get("user")}
        prompt = render("restart", now=time.strftime("%m/%d %H:%M"), prompt=turn["prompt"])
        try:
            handle_request(
                client, event, prompt, turn["model"], turn.get("effort"), resumed=True,
                saved_scope=turn.get("scope"), saved_files=turn.get("files", ()),
            )
        except Exception:
            log.exception("failed to resume the turn %s in %s", ts, key)


def refresh_plan(key):
    """ターンの外で、段取りに添えた「待っていること」を書き換える。ターンの途中なら、終わるときに書き直すので何もしない。"""
    lock = thread_locks[key]
    if not lock.acquire(blocking=False):
        return
    try:
        channel, thread_ts = key.split(":", 1)
        PlanReporter(app.client, channel, thread_ts, key).refresh(bool(approvals.pending(key)))
    except Exception:
        log.exception("failed to refresh the plan of %s", key)
    finally:
        lock.release()


def answer_approval_button(client, body, approve):
    """承認・却下のボタンを押した人と対象の投稿を確認する。

    許可していない人のボタンは無視する。CLI を動かすあいだ Slack を待たせないよう、別スレッドで進める。
    """
    user = body["user"]["id"]
    if user not in ALLOWED_USER_IDS:
        log.info("ignored an approval button from %s", user)
        return
    action, message = body["actions"][0], body["message"]
    event = {
        "channel": body["channel"]["id"],
        "ts": action["action_ts"],
        "thread_ts": message.get("thread_ts") or message["ts"],
        "user": user,
    }
    args = (client, event, None, None, approve, action["value"].split(","), message["ts"])
    threading.Thread(target=finish_approval, args=args, daemon=True).start()


@app.action(ratings.ACTION)
def on_rating(ack, body, context):
    ack()
    ratings.record(body, context.bot_id, ALLOWED_USER_IDS)


@app.action(APPROVE_ACTION)
def on_approve_button(ack, body, client):
    ack()
    answer_approval_button(client, body, True)


@app.action(REJECT_ACTION)
def on_reject_button(ack, body, client):
    ack()
    answer_approval_button(client, body, False)


@app.action(re.compile(r"^experiment_(start|dismiss)$"))
def on_experiment(ack, body, client):
    ack()
    experiments.respond(client, body)


@app.action(re.compile(r"^model_(apply|dismiss)$"))
def on_default_model(ack, body, client):
    ack()
    model_updates.respond(client, body)


@app.action(re.compile(r"^improvement_(source|all|code|reject|undo)$"))
def on_improvement(ack, body, client):
    ack()
    user = body["user"]["id"]
    if body["actions"][0]["action_id"] == "improvement_code" and user not in ALLOWED_USER_IDS:
        return
    if request := controls.improvements().respond(client, body):
        ts = body["message"]["ts"]
        event = {"channel": body["channel"]["id"], "thread_ts": ts, "ts": ts, "user": user}
        request_feedback(client, event, request)


@app.action(re.compile(r"^schedule_(confirm|dismiss)$"))
def on_schedule(ack, body, client):
    ack()
    owner = body["user"]["id"]
    message = body["message"]
    if owner not in ALLOWED_USER_IDS or not message.get("thread_ts"):
        return
    key = sessions.thread_key(body["channel"]["id"], message["thread_ts"])
    with thread_locks[key]:
        controls.respond(client, key, owner, message["ts"], body["actions"][0])


@app.event("app_mention")
def on_mention(event, client, context=None):
    """モデル名だけの投稿は設定変更として扱い、CLI は起動しない。"""
    if not accept(event):
        return
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    key = sessions.thread_key(channel, thread_ts)
    text = event.get("text", "").strip()
    mention = f"<@{context.bot_user_id}>" if context else r"<@[A-Z0-9]+>"
    prefix = re.match(mention, text)
    if prefix:
        model, prompt = pick_model(text[prefix.end():].strip())
    else:
        model, prompt = None, re.sub(mention, "", text).strip()
    effort, prompt = pick_effort(prompt, after_model=bool(model)) if prefix else (None, prompt)
    if model or effort:
        # 承認待ちの間に別の CLI へ切り替えて、同じ承認を使わせない。
        with thread_locks[key]:
            if approvals.pending(key) or (feedback.pending() or {}).get("thread") == key:
                post_reply(client, channel, thread_ts, "先にこのスレッドの承認待ちか修正案に回答してください。")
                return
            choices = {"model": model, "effort": effort}
            threadstate.update(key, **{k: v for k, v in choices.items() if v})
    if not prompt and not event.get("files"):
        if model or effort:
            sessions.register(key)
            selected = threadstate.get(key)
            defaults = profiles.for_channel(client, channel)
            label = MODELS[selected.get("model") or model_updates.default_for(channel, defaults)]["label"]
            text = f"このスレッドでは {label} ({selected.get('effort', defaults.effort)}) を使います。"
        else:
            text = "何をしましょう？"
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
        return
    sessions.register(key)
    route(client, event, prompt, model, effort)


@app.event("message")
def on_thread_message(event, client, context):
    """一度メンションされたスレッドでは、メンションなしの返信にも同じモデルで応じる。"""
    thread_ts = event.get("thread_ts")
    if not thread_ts or event.get("subtype") not in THREAD_MESSAGE_SUBTYPES or event.get("bot_id"):
        return
    # メンション付きの返信は app_mention 側で処理する（モデルやエフォートの指定もそちらで判定する）
    if f"<@{context.bot_user_id}>" in event.get("text", ""):
        return
    if not sessions.is_registered(sessions.thread_key(event["channel"], thread_ts)):
        return
    if not accept(event):
        return
    prompt = event.get("text", "").strip()
    if prompt or event.get("files"):
        route(client, event, prompt, None)


def main():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    log.info("starting: work_dir=%s allowed_users=%s", WORK_DIR, sorted(ALLOWED_USER_IDS))
    # 新しいターンが動き出す前に、前の bot の後始末をする（新しいターンの CLI と記録を巻き込まないため）
    stop_leftovers()
    model_updates.restore()
    unfinished = threadstate.take_unfinished_turns()
    scheduler.start(app.client, run_turn, post_reply, upload_outbox)
    for key, turns in unfinished.items():
        threading.Thread(target=resume_thread, args=(key, turns), daemon=True, name=f"resume-{key}").start()
    SocketModeHandler(app, SLACK_APP_TOKEN).start()
