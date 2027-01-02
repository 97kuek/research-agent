"""応答の指示とコードの修正依頼を管理し、管理者が選んだ指示だけを返信に使う。"""

import logging
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from slack_sdk.errors import SlackApiError

from . import prompts, slack_delivery, slack_reader
from .slack_blocks import actions, labeled, plain, posted_ts, proposal_blocks, same_card

log = logging.getLogger(__name__)

# 上限に達したら既存の指示を黙って落とさず、管理者に取り消しを依頼する。
SCOPE_LIMIT = 1200
# 新規案は提案元、編集と削除は変更元の指示 ID で同じ申請を判定する。
_SAME_REQUEST = """state=:state AND target_id IS :target_id AND (source=:source OR :target_id IS NOT NULL)"""
_LABELS = {"source": "提案元だけに適用", "all": "全チャンネルに適用", "reject": "却下", "undo": "適用を取り消す",
           "code": "修正案を作る"}
_CHOICES = {"pending": ("source", "all", "reject"), "proposed": ("code", "reject"),
            "source": ("undo",), "all": ("undo",), "deleted": ("undo",)}
_STATUS = {"pending": "確認待ち", "proposed": "確認待ち", "code": "差分の作成を依頼済み",
           "source": "提案元だけに適用済み", "all": "全チャンネルに適用済み",
           "deleted": "削除済み", "superseded": "変更済み", "stale": "対象の指示が変わったため無効",
           "reject": "却下済み", "undo": "取り消し済み", "duplicate": "同じ指示がすでに適用されています"}
_UNSAFE_TEXT = re.compile(
    r"[<>`$|\\{};=&]|(?i:slack\.com/)"
    r"|(?i:\b(?:sudo|bash|curl|wget|rm|exec|eval|import|python3?|sh)\s)|[a-zA-Z_]\w*\("
)


def plain_instruction(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise ValueError(f"改善案は1行{limit}文字以内の平文で書いてください。")
    if slack_reader.contains_private_text(value) or _UNSAFE_TEXT.search(value):
        raise ValueError("認証情報、リンク、メンション、識別子、コードは改善案に含めないでください。")
    return value.strip()


def validate_improvement(reason, instruction) -> tuple[str, str]:
    """管理者に転送できるのは短い平文の2項目だけ。表示と反映に同じ文字列を使う。"""
    return plain_instruction(reason, 160), plain_instruction(instruction, 240)


def confirmation(instruction):
    return f"改善要望として受け取り、管理チャンネルに送りました。\n\n**改善要望の内容**\n{instruction}"


def _choices(row):
    if row["target_id"] and row["state"] == "pending":
        return row["target_scope"], "reject"
    return _CHOICES.get(row["state"], ())


def _card(proposal, notice=""):
    state = proposal["state"]
    labels = _LABELS
    if state in ("source", "all"):
        title = f"✅ {_STATUS[state]}"
        source = f"\n<#{proposal['source']}>" if state == "source" else ""
        # 書式を使うのは見出しだけ。承認した指示はそのまま表示する。
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}*{source}", "verbatim": True}},
            plain(proposal["instruction"]),
        ]
    else:
        source = f"<#{proposal['source']}>"
        detail = labeled("提案元", source)
        if proposal["target_id"]:
            change = "変更" if proposal["instruction"] else "削除"
            scope = proposal["target_scope"]
            detail = labeled("対象", "全チャンネル" if scope == "all" else f"{source} のみ")
            title = f"指示を{change}しますか？" if state == "pending" else f"指示　{_STATUS[state]}"
            labels = {**labels, scope: f"指示の{change}を承認"}
        elif state == "pending":
            title = "この指示をどこに適用しますか？"
        elif state == "proposed":
            title = "Bot の修正案を作りますか？"
        else:
            title = f"改善案　{_STATUS[state]}"
        blocks = proposal_blocks(title, proposal["instruction"], proposal["reason"], proposal["previous"])
        # 氏名は Slack に解決させる。棚卸しと本人限定の教訓共有には依頼者を付けない。
        if state in ("pending", "proposed") and proposal["requester"]:
            title = "改善要望が届きました"
            heading = f"<@{proposal['requester']}>さんから{title} ↓"
            blocks[0] = {"type": "section", "text": {"type": "mrkdwn", "text": heading, "verbatim": True}}
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": detail, "verbatim": True}]})
    if notice:
        blocks.append(plain(notice))
    if choices := _choices(proposal):
        blocks.append(actions("improvement", proposal["id"], ((key, labels[key]) for key in choices)))
    return {"text": title, "blocks": blocks}


def _posted_card(client, proposal):
    """送信結果が曖昧なときだけ、管理先の直近の親投稿から同一のカードを照合する。"""
    channel = proposal["admin"]
    expected = _card(proposal)
    matches = []
    try:
        bot_id = client.auth_test().get("bot_id")
        if not isinstance(bot_id, str) or not bot_id or not slack_reader.internal_channel(client, channel):
            return
        for message in client.conversations_history(channel=channel, limit=15)["messages"]:
            ts = message.get("ts")
            if (message.get("bot_id") != bot_id or message.get("channel", channel) != channel
                    or message.get("hidden") or (message.get("thread_ts") or ts) != ts
                    or not isinstance(ts, str) or not ts):
                continue
            if same_card(message, **expected):
                matches.append(ts)
    except Exception as exc:
        log.warning("改善案の投稿を照合できませんでした (%s)", type(exc).__name__)
    else:
        if len(matches) == 1:
            return matches[0]


def _review(db, row, choice, reviewer):
    """提案内容と適用範囲は保存済みのカードから確定する。"""
    if choice not in _choices(row):
        return
    target, scope = row["target_id"], row["target_scope"]
    undo = choice == "undo"
    if choice in ("source", "all") or (undo and target):
        # 置き換える行を除き、取り消しで旧版に戻すときも上限と重複を確認する。
        active = db.execute("""SELECT state, instruction FROM improvements
            WHERE admin=? AND (state='all' OR (state='source' AND source=?)) AND id NOT IN (?,?)""",
            (row["admin"], row["source"], row["id"], target or "")).fetchall()
        text = row["previous"] if undo else row["instruction"]
        used = sum(len(r["instruction"]) + 1 for r in active if r["state"] == (scope or choice))
        if any(r["state"] in ("all", scope or choice) and r["instruction"] == text for r in active):
            if undo:
                return "元の指示がすでに適用されています。"
            choice = "duplicate"
        elif text and used + len(text) > SCOPE_LIMIT:
            return "指示の上限に達しました。不要な指示を取り消してから再度お試しください。"
        elif target:
            # 承認した版は書き換えず、旧版と新版の有効状態だけを同じ取引で切り替える。
            switched = db.execute("""UPDATE improvements SET state=? WHERE id=? AND admin=? AND state=?
                AND instruction=? AND (?='all' OR source=?)""",
                (scope if undo else "superseded", target, row["admin"], "superseded" if undo else scope,
                 row["previous"], scope, row["source"]))
            if not switched.rowcount:
                if undo:
                    return "元の指示を確認できません。"
                choice = "stale"
            elif not text:
                choice = "deleted"
    if choice == "undo":
        db.execute("UPDATE improvements SET state='undo', undone_by=?, undone=unixepoch() WHERE id=?",
                   (reviewer, row["id"]))
    else:
        db.execute("UPDATE improvements SET state=?, reviewer=?, reviewed=unixepoch() WHERE id=?",
                   (choice, reviewer, row["id"]))
    if choice == "undo" or (target and choice in ("source", "all", "deleted")):
        replaced = row["id"] if undo else target
        db.execute("UPDATE improvements SET state='stale' WHERE target_id=? AND state='pending'", (replaced,))


class Improvements:
    def __init__(self, path: Path, admin_channel: str, admins: set[str]):
        self.path = path
        self.admin_channel = admin_channel
        self.admins = admins

    @contextmanager
    def _db(self, *, write=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            if not db.execute("PRAGMA user_version").fetchone()[0]:
                if not write:
                    db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS improvements (
                    id TEXT PRIMARY KEY, admin TEXT NOT NULL, source TEXT NOT NULL,
                    reason TEXT NOT NULL, instruction TEXT NOT NULL, message_ts TEXT,
                    state TEXT NOT NULL DEFAULT 'pending', created INTEGER DEFAULT (unixepoch()),
                    reviewer TEXT, reviewed INTEGER, undone_by TEXT, undone INTEGER,
                    UNIQUE(admin, message_ts)
                )""")
                # 保存済みの承認・カード ID を維持したまま初回だけ列を足す。
                columns = {row["name"] for row in db.execute("PRAGMA table_info(improvements)")}
                for column in ("target_id", "target_scope", "previous", "requester"):
                    if column not in columns:
                        db.execute(f"ALTER TABLE improvements ADD COLUMN {column} TEXT")
                db.execute("PRAGMA user_version=1")
            yield db

    def proposal_source(self, client, channel):
        """公開範囲を確認でき、管理先へ改善案を送れるときだけ提案元の最新情報を返す。"""
        def checked(channel_id):
            info = slack_reader.internal_channel(client, channel_id)
            if info and isinstance(info.get("is_private"), bool):
                return info

        admin = checked(self.admin_channel)
        if not admin or channel == self.admin_channel:
            return admin
        source = checked(channel)
        if source and (not source["is_private"] or admin["is_private"]):
            return source

    def propose(self, client, *, channel, thread, owner, reason, instruction, kind) -> str:
        """Slack で直接依頼を受けたときだけ、投稿者を管理者に知らせる。"""
        if not isinstance(owner, str) or not re.fullmatch(r"[UW][A-Z0-9]+", owner):
            return "改善要望の依頼者を確認できませんでした。"
        status, notice = self.submit(client, channel=channel, thread=thread, owner=owner, reason=reason,
                                     instruction=instruction, kind=kind, direct=True)
        return confirmation(instruction.strip()) if status == "sent" else notice

    def _retire_deleted(self, client, rows):
        """proposal_source で共有先を確認した後に呼ぶ。照会中に承認された提案は残す。"""
        deleted = [row for row in rows
                   if slack_reader.card_exists(client, self.admin_channel, row["message_ts"]) is False]
        if deleted:
            with self._db(write=True) as db:
                db.executemany("""UPDATE improvements SET state='stale'
                    WHERE id=:id AND admin=:admin AND state=:state AND message_ts=:message_ts""",
                    [dict(row) for row in deleted])
        return deleted

    def submit(self, client, *, channel, reason, instruction, kind, thread=None, owner=None, before_submit=None,
               target_id=None, action="add", direct=False):
        """対話と夜間の棚卸しで同じ検査・承認を行い、処理結果と対話用の案内を返す。"""
        if (kind not in ("instruction", "code") or action not in ("add", "edit", "delete")
                or (action == "add" and target_id is not None)
                or (action != "add" and (kind != "instruction" or not isinstance(target_id, str) or not target_id))
                or (action == "delete" and instruction != "")):
            return "failed", "改善方法を確認できませんでした。"
        if not self.admin_channel or not re.fullmatch(r"[CG][A-Z0-9]+", self.admin_channel) or not self.admins:
            return "failed", "改善案の送信先または管理者が設定されていません。"
        if not channel or not re.fullmatch(r"[CG][A-Z0-9]+", channel):
            return "failed", "改善案の提案元を確認できませんでした。"
        try:
            if action == "delete":
                reason = plain_instruction(reason, 160)
            else:
                reason, instruction = validate_improvement(reason, instruction)
        except ValueError as exc:
            return "failed", str(exc)
        if any(value and value in text for value in (thread, owner) for text in (reason, instruction)):
            return "failed", "利用者やスレッドの識別子は改善案に含めないでください。"
        try:
            source = self.proposal_source(client, channel)
        except Exception as exc:
            log.warning("改善案の共有範囲を確認できませんでした (%s)", type(exc).__name__)
            return "failed", "公開範囲を確認できず、改善案を送りませんでした。"
        if not source:
            return "access_changed", "チャンネルの公開範囲または参加状況により、改善案を管理先へ共有できません。"
        proposal = dict(id=secrets.token_hex(16), admin=self.admin_channel, source=channel,
                        requester=owner if direct else None,
                        reason=reason, instruction=instruction, state="proposed" if kind == "code" else "pending",
                        target_id=target_id, target_scope=None, previous=None)
        try:
            # Slack の照会は書き込みロックの外で行い、予約時に重複を再確認する。
            if self.path.exists():
                with self._db() as db:
                    matches = db.execute(f"""SELECT id, admin, state, message_ts FROM improvements WHERE admin=:admin
                        AND instruction=:instruction AND message_ts IS NOT NULL
                        AND {_SAME_REQUEST}""", proposal).fetchall()
                if self._retire_deleted(client, matches):
                    # 削除の照会中に提案元が非公開に変わった場合も、再掲前に止める。
                    try:
                        source = self.proposal_source(client, channel)
                    except Exception:
                        return "failed", "公開範囲を確認できず、改善案を送りませんでした。"
                    if not source:
                        return "access_changed", "共有範囲が変わったため、改善案の再掲を止めました。"
            with self._db(write=True) as db:
                # 投稿中に停止した場合、メッセージと照合できない予約は次回の再提案を妨げない。
                db.execute("DELETE FROM improvements WHERE message_ts IS NULL AND created < unixepoch() - 300")
                if target_id:
                    target = db.execute("""SELECT state, instruction FROM improvements
                        WHERE id=:target_id AND admin=:admin AND (state='all' OR (state='source' AND source=:source))""",
                        proposal).fetchone()
                    if not target:
                        return "access_changed", "変更できる指示を確認できませんでした。"
                    proposal.update(target_scope=target["state"], previous=target["instruction"])
                if before_submit and (status := before_submit(source)):
                    return status, ""
                existing = db.execute(f"""SELECT state FROM improvements WHERE admin=:admin AND instruction=:instruction
                    AND (({_SAME_REQUEST})
                         OR (:state='pending' AND (state='all' OR (source=:source AND state='source'))))
                    ORDER BY state""", proposal).fetchone()
                if existing:
                    return "duplicate", ("同じ改善案が確認待ちです。" if existing["state"] == proposal["state"]
                                         else "同じ指示は適用済みです。")
                db.execute("""INSERT INTO improvements
                    (id, admin, source, requester, reason, instruction, state, target_id, target_scope, previous)
                    VALUES (:id, :admin, :source, :requester, :reason, :instruction, :state, :target_id, :target_scope, :previous)""",
                    proposal)
        except (OSError, sqlite3.Error):
            # Slack への送信前の失敗なら、次の棚卸しで再試行できる。
            log.warning("改善案の投稿を予約できませんでした")
            return "failed", "改善案を記録できず、管理者に送りませんでした。"

        # 通信中は SQLite の書き込みロックを解放する。送信先は管理者設定に固定。
        try:
            sender = slack_delivery.without_retries(client)
            posted = sender.chat_postMessage(channel=proposal["admin"], **_card(proposal))
            ts = posted_ts(posted, proposal["admin"])
        except Exception as exc:
            log.warning("改善案の管理者向け投稿を確認できませんでした")
            failed = slack_delivery.not_sent(exc) or (isinstance(exc, SlackApiError) and exc.response.get("error") in {
                "not_in_channel", "channel_not_found", "missing_scope", "is_archived"
            })
            ts = _posted_card(client, proposal) if not failed and slack_delivery.temporary(exc) else None
            if not ts:
                try:
                    with self._db(write=True) as db:
                        db.execute("DELETE FROM improvements WHERE id=?", (proposal["id"],))
                except (OSError, sqlite3.Error):
                    log.warning("改善案の投稿予約を解除できませんでした")
                if failed:
                    return "failed", "改善案を管理者に送れませんでした。"
                return "unconfirmed", "改善案の送信を確認できませんでした。"
        try:
            with self._db(write=True) as db:
                if not db.execute("UPDATE improvements SET message_ts=? WHERE id=?", (ts, proposal["id"])).rowcount:
                    return "unconfirmed", "投稿に時間がかかり、改善案を登録できませんでした。"
        except (OSError, sqlite3.Error):
            log.warning("投稿した改善案の登録を確認できませんでした")
            return "unconfirmed", "管理チャンネルに投稿しましたが、承認ボタンの登録を確認できませんでした。"
        return "sent", ""

    def active(self, channel):
        if not self.admin_channel or not self.admins or not self.path.exists():
            return {}
        with self._db() as db:
            rows = db.execute("""SELECT id, state, instruction FROM improvements
                WHERE admin=? AND (state='all' OR (source=? AND state='source'))
                ORDER BY state, rowid""", (self.admin_channel, channel))
            return {row["id"]: dict(scope=row["state"], instruction=row["instruction"]) for row in rows}

    def pending_cards(self, channel, owner):
        """管理者の確認待ち一覧には、管理先に届いた投稿の位置と種類だけを渡す。"""
        if not channel or channel != self.admin_channel or owner not in self.admins or not self.path.exists():
            return []
        with self._db() as db:
            return db.execute("""SELECT message_ts, state FROM improvements
                WHERE admin=? AND state IN ('pending','proposed') AND message_ts IS NOT NULL""",
                              (channel,)).fetchall()

    def pending_for(self, channel, *, client):
        """同じ研究から管理先に届いた未承認の案だけを、依頼者や投稿情報を除いて渡す。"""
        if not self.admin_channel or not self.admins or not self.path.exists():
            return []
        pending = []
        with self._db() as db:
            rows = db.execute("""SELECT * FROM improvements WHERE admin=? AND source=?
                AND state IN ('pending', 'proposed') AND message_ts IS NOT NULL ORDER BY rowid DESC LIMIT 12""",
                (self.admin_channel, channel)).fetchall()
        deleted = self._retire_deleted(client, rows)
        for row in rows:
            if row in deleted:
                continue
            previous = dict(row).get("previous")
            action = "削除" if not row["instruction"] else "変更" if previous else "追加"
            try:
                reason, change = validate_improvement(row["reason"], row["instruction"] or previous)
            except ValueError:
                continue
            pending.append(dict(種類="コード・スキル" if row["state"] == "proposed" else "指示",
                                操作=action, 内容=change, 理由=reason))
        return pending

    def instructions(self, channel) -> str:
        active = self.active(channel)
        prompts.record_approved(active)
        return "\n".join(dict.fromkeys(row["instruction"] for row in active.values()))

    def applied_count(self, channels, start, end):
        """全体に反映した改善は研究数にかかわらず1件。管理先には本文を渡さない。"""
        if not self.admin_channel or not self.admins or not self.path.exists():
            return 0
        with self._db() as db:
            rows = db.execute("""SELECT state, source FROM improvements WHERE admin=? AND reviewed>=?
                                 AND reviewed<? AND state IN ('all','source')""", (self.admin_channel, start, end))
            return sum(row["state"] == "all" or row["source"] in channels for row in rows)

    def applied_since(self, channel, start, end):
        """この研究に反映中の指示だけを返す。未承認の案・取り消し・差分作成の依頼は含めない。"""
        if not self.admin_channel or not self.admins or not self.path.exists():
            return []
        with self._db() as db:
            return [row["instruction"] for row in db.execute("""
                SELECT instruction FROM improvements WHERE admin=? AND reviewed>=? AND reviewed<?
                AND (state='all' OR (state='source' AND source=?)) ORDER BY reviewed, rowid
            """, (self.admin_channel, start, end, channel))]

    def respond(self, client, body, *, prepare_code=None) -> str | None:
        reviewer = body.get("user", {}).get("id")
        channel = body.get("channel", {}).get("id")
        timestamp = body.get("message", {}).get("ts")
        actions = body.get("actions", [])
        if not channel or channel != self.admin_channel or reviewer not in self.admins or not timestamp:
            return
        if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
            return
        action = actions[0]
        choice = next((name for name in _LABELS if action.get("action_id") == f"improvement_{name}"), None)
        if not choice or (choice == "code" and not prepare_code) or not isinstance(action.get("value"), str):
            return
        if not slack_reader.internal_channel(client, channel):
            return
        with self._db(write=True) as db:
            row = db.execute("SELECT * FROM improvements WHERE id=? AND admin=? AND message_ts=?",
                             (action.get("value"), channel, timestamp)).fetchone()
            if row is not None:
                notice = _review(db, row, choice, reviewer)
                current = db.execute("SELECT * FROM improvements WHERE id=?", (row["id"],)).fetchone()
        if row is None:
            client.chat_postEphemeral(channel=channel, user=reviewer,
                                      text="この改善案の登録を確認できません。改めて提案を依頼してください。")
            return

        # 反映後に Slack の更新だけ失敗しても、再クリックで現在の状態を表示できる。
        if current["state"] == "superseded":
            # 新版を取り消した場合、旧版のカードが再び使えるようにボタンを残す。
            slack_delivery.post_reply(client, channel, timestamp, "この指示は変更済みです。最新のカードから取り消してください。")
            return
        create = row["state"] == "proposed" and current["state"] == "code"
        # Git の準備中は書き込みロックを持たない。編集を始められなければ元のボタンを残す。
        if create and (failure := prepare_code()):
            with self._db(write=True) as db:
                db.execute("""UPDATE improvements SET state='proposed', reviewer=NULL, reviewed=NULL
                              WHERE id=? AND state='code'""", (row["id"],))
            slack_delivery.post_reply(client, channel, timestamp, failure)
            return
        try:
            client.chat_update(channel=channel, ts=timestamp, **_card(current, notice))
        except Exception:
            if not create:
                raise
            log.warning("修正依頼を受け付けましたが、提案の表示を更新できませんでした。")
        if create:
            return f"{row['instruction']}\n理由\n{row['reason']}"
