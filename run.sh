#!/usr/bin/env bash
# assistant を常駐させる（tmux などの中で実行）。落ちたら 10 秒後に再起動する。
# Slack との接続が戻らないときは、assistant が自分で終わってここで起動し直す（watchdog.py）。
cd "$(dirname "$0")"
# assistant と claude が作るファイルは本人だけが読めるようにする（共用サーバーでほかのユーザーに見せないため）
umask 077
export PATH="$HOME/.local/bin:$PATH"
mkdir -p runtime

LOG=runtime/assistant.log
LOG_MAX_BYTES=$((10 * 1024 * 1024))
LOG_KEEP=3

# 起動のたびに、ログが大きければ assistant.log.1.gz … assistant.log.$LOG_KEEP.gz に回す
rotate_log() {
  [ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -ge "$LOG_MAX_BYTES" ] || return 0
  rm -f "$LOG.$LOG_KEEP.gz"
  for ((i = LOG_KEEP - 1; i >= 1; i--)); do
    [ -f "$LOG.$i.gz" ] && mv "$LOG.$i.gz" "$LOG.$((i + 1)).gz"
  done
  mv "$LOG" "$LOG.1" && gzip "$LOG.1"
}

while true; do
  rotate_log
  uv run research-agent 2>&1 | tee -a "$LOG"
  echo "$(date '+%F %T') assistant exited, restarting in 10s" | tee -a "$LOG"
  sleep 10
done
