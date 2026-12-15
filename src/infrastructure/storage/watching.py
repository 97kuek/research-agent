"""利用者に頼まれたスレッドで、メンションのない返信への反応を止める。

止めるかどうかは、通常の依頼を処理するモデルが意図から判断し、返答の最後の行に UNWATCH_DIRECTIVE を書いて assistant に伝える。
再開したセッションは始めたときのシステムプロンプトを使い続けるので、判断の指示（HINT）は毎回の依頼の本文に添える。
assistant は UNWATCH_DIRECTIVE の行を除いて返信する。残りが空なら、返信せずにリアクションだけを付ける。
状態は threads.json に置くので、assistant を再起動しても続く。
- unwatched_at: 止めるよう頼んだ投稿の ts。それより後の返信は、判断を待つあいだに届いたものも処理しない
- mentioned_at: 最後にメンションされた投稿の ts。unwatched_at より後なら、その投稿から監視を再開している
- unread_from: 止めていたあいだの投稿を、どこから渡すか。渡した依頼が成功するまで残す
止める前に受けた依頼、承認のボタン、実験の完了通知には影響しない。
"""

from ...domain import watching
from . import threadstate


def paused(key: str, ts: str) -> bool:
    return watching.paused(threadstate.get(key), ts)


def mention(key: str, ts: str) -> None:
    """メンションを受けたら記録する。止める判断より先に届いたメンションでも、順番どおりに再開できる。"""
    threadstate.change(key, lambda state: {"mentioned_at": ts} if watching.after(ts, state.get("mentioned_at")) else {})


def pause(key: str, ts: str) -> None:
    """投稿 ts で頼まれたとおりに止める。すでに止めているあいだの依頼では、位置を動かさない。"""
    def stop(state):
        if watching.paused(state, ts) or not watching.after(ts, state.get("unwatched_at")):
            return {}
        return {"unwatched_at": ts, "unread_from": state.get("unread_from") or ts}

    threadstate.change(key, stop)


def mark_read(key: str) -> None:
    threadstate.update(key, unread_from=None)
