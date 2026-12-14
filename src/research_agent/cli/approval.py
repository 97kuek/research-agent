"""承認の取り下げをコマンドラインから受け付ける。"""

import argparse
import os
import sys

from ..storage.approvals import withdraw_requests


def main() -> None:
    """agent-approval: 承認の依頼を取り下げる。承認できるのは Slack の利用者だけ。"""
    parser = argparse.ArgumentParser(prog="agent-approval", description="ガードが止めたコマンドの承認の依頼を取り下げる")
    parser.add_argument("--withdraw", nargs="+", required=True, metavar="ID", help="取り下げる承認 ID（ガードの返事にある）")
    args = parser.parse_args()
    thread = os.environ.get("AGENT_THREAD")
    if not thread:
        sys.exit("agent-approval は assistant から動かした Claude の中でだけ使える（AGENT_THREAD がない）")
    withdrawn = withdraw_requests(thread, args.withdraw)
    if withdrawn:
        print(f"取り下げた: {' '.join(withdrawn)}。承認の案内はスレッドに出さない（出していたら、このターンの終わりに消す）")
    if missing := [i for i in args.withdraw if i not in withdrawn]:
        sys.exit(f"このスレッドの承認待ちにない: {' '.join(missing)}")


if __name__ == "__main__":
    main()
