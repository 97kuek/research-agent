#!/usr/bin/env bash
# assistant を常駐させる（systemd --user または tmux）。落ちたら 10 秒後に再起動する。
# Slack との接続が戻らないときは、assistant が自分で終わってここで起動し直す（watchdog.py）。
cd "$(dirname "$0")" || exit 1
# assistant と claude が作るファイルは本人だけが読めるようにする（共用サーバーでほかのユーザーに見せないため）
umask 077
export PATH="$HOME/.local/bin:$HOME/.volta/bin:$PATH"
mkdir -p runtime || exit 1
exec 9>runtime/assistant.lock || exit 1
if ! flock -n 9; then
  echo "assistant.lock を取得できません。二重起動と flock の有無を確認してください。" >&2
  exit 75
fi
if [[ ! -x .venv/bin/research-agent ]]; then
  echo "uv sync --locked を実行してください。" >&2
  exit 78
fi

[[ ! -L runtime/logs ]] && mkdir -p runtime/logs || exit 1
for old in runtime/assistant.log runtime/assistant.log.[123].gz; do
  [ -f "$old" ] || continue
  if [[ -L "$old" || -e "runtime/logs/${old##*/}" || -L "runtime/logs/${old##*/}" ]]; then
    echo "ログが新旧両方にあります $old" >&2
    exit 1
  fi
  mv "$old" runtime/logs/ || exit 1
done
LOG=runtime/logs/assistant.log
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

# サービス全体を止めると実験も終了する。reload では Python だけを入れ替える。
assistant_pid=
reload_assistant() {
  if [[ -n "$assistant_pid" ]]; then
    kill -TERM "$assistant_pid" 2>/dev/null || true
  fi
}
trap reload_assistant HUP

while true; do
  rotate_log
  # 子孫の実験にはロックを継承させない。ログ出力側の終了も待たない。
  .venv/bin/research-agent 9>&- > >(tee -a "$LOG" 9>&-) 2>&1 &
  assistant_pid=$!
  wait "$assistant_pid"
  status=$?
  # HUP で wait が中断された場合も、終了を確認してから次を起動する。
  if [[ "$status" -eq 129 ]]; then
    wait "$assistant_pid" 2>/dev/null
  fi
  assistant_pid=
  echo "$(date '+%F %T') assistant exited, restarting in 10s" | tee -a "$LOG"
  sleep 10
done
