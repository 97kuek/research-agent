# Research Agent の開発

[AGENTS.md](AGENTS.md) にプロダクトの目標と両 CLI 共通の開発方針をまとめている。変更前に読むこと。README は概要・呼び出し方・権限・初回セットアップの4節に絞る。コメント、docstring、利用者向けの説明は日本語で書く。

## コードの構成

- `src/bot.py` が Slack Bolt の入口。依頼、進捗、承認、返信、復旧は両 CLI で共有する。Slack に出す印は段取りの ⬜ ⏳ ✅ と承認待ちの 🔐 に限る。
- `src/cli.py` が子プロセスを管理し、`src/claude.py` が `claude -p`、`src/codex.py` が `codex exec --json` の引数とイベントを扱う。モデル名と実際に渡す ID は `src/config.py` の `MODELS` を参照する。
- `src/guard.py` が研究用のコマンドを判定する。Claude Code は Bash の PreToolUse、Codex は直接のシェルを無効にし `src/guarded_shell.py` のローカル MCP ツールを経由する。Codex の研究用コマンドは1回120秒、返す出力は32 KiB まで。
- [`.agents/`](.agents/README.md) に指示、権限、補助コマンド、スキルをまとめる。研究内容は各チャンネルの作業場に置く。Bot の開発文書を自動で読ませないよう、Claude Code は `claudeMdExcludes`、Codex は [作業場をルートとする設定](https://learn.chatgpt.com/docs/config-file/config-advanced#project-root-detection) を使う。
- `src/request_tools.py` が対話中のモデルに改善案と定期実行のツールを提供する。`src/controls.py` が依頼者と送信先を照合し、改善案は `src/improvements.py` で管理者、予定は元のスレッドで依頼者が確定する。[設定と操作例](docs/operations.md)
- `src/jobs.py` が予定と実行状況を保存し、`src/scheduler.py` が実行と配信を担当する。定期実行は毎回新しいセッションで共通の `run_turn` を使う。対話の添付、承認、予定変更用のツールは引き継がない。
- `config/.env` の値は読まない・表示しない。`runtime/` のログや会話は Git に入れない。テストは架空のデータを使う。

## セッションと計測

- 同じスレッドでも Claude Code と Codex のセッション ID は別々に保存する。同じ CLI 内のモデル変更ではセッションを再開する。作業場、プロファイル名、ガード有無、許可利用者の組み合わせが変わると以前のセッションを使わない。
- CLI を切り替えたときだけ、直前の CLI が続けて担当した最大6往復を補う。1往復につき依頼の先頭1,000文字、回答の先頭3,000文字まで。入力添付は直近20件の参照を保持する。CLI 内部の推論や全履歴は転送しない。長期的な研究判断は作業場に残す。
- `runtime/usage.jsonl` は CLI の実行時間、モデル、指定エフォート、成否、利用量を記録する。待ち行列や Slack 配信は計測に含めない。成否は CLI の結果であり、研究の正しさや添付の到達は別に確かめる。
- Claude Code は初期イベントのモデルと最終イベントの `usage` を使用。キャッシュ作成分は入力、読み取り分は cache に数える。[Claude のキャッシュ計測](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#tracking-cache-performance)
- Codex は指定したモデル ID を表示する。0.177.4 の模擬応答試験で [turn.completed](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L116-L126) が再開時に累積値を返すことを確認した。同じセッションの前回値との差を使い、入力からキャッシュ読み取りを除く。推論分を出力に二重加算しない。基準値がない場合や内訳の欠落は未取得とする。

## 動作確認と更新

- `uv run python -m unittest discover -s tests` で Slack とモデル API を呼ばずに試す。CLI の更新時は再開、権限、利用量の形式を確認する。
- `src/`、`scripts/`、依存関係、環境変数の変更は再起動で反映する。`.agents/profiles/` とチャンネル設定の内容は依頼ごとに読む。
- 再起動で停止した通常の依頼は、次回起動時に1回だけ続行を試みる。定期実行は保存済みの配信待ちを引き継ぐ。実行中や送信中に停止して結果が不明な回は再試行しない。
