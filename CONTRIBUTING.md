# Research Agent の開発

[設計思想](AGENTS.md)は Claude Code と Codex で共通。`CLAUDE.md` は `AGENTS.md` を参照する。

## 変更するときの約束

- `config/.env` の値は読まない・表示しない。非公開の会話や研究記録、`runtime/` のログをテスト、デモ、Git に持ち込まない。外部への投稿や共有には利用者の明示的な許可が必要。
- Python コードは `src/` 直下に置く。CLI の処理から Slack の処理を呼ばない。変更は論理単位でコミットし、メッセージは英語の命令形で書く。
- コメント、docstring、利用者向けの説明は日本語で書く。[README](README.md) は概要、呼び出し方、権限、初回セットアップの4節に絞る。

## コードの構成

- `src/bot.py` が Slack Bolt の入口。依頼、進捗、承認、返信、復旧は両 CLI で共有する。実験用の親投稿は `▶︎実験名` の1行に統一する。
- `src/cli.py` が子プロセスを管理し、`src/claude.py` が `claude -p`、`src/codex.py` が `codex exec --json` の引数とイベントを扱う。モデル名と実際に渡す ID は `src/config.py` の `MODELS` を参照する。
- `src/guard.py` が研究用のコマンドを判定する。Claude Code は Bash の PreToolUse、Codex は直接のシェルを無効にし `src/guarded_shell.py` のローカル MCP ツールを経由する。両方とも研究用のコマンドはホスト上で動く。Codex の対話中のコマンドは1回120秒、返す出力は32 KiB まで。
- [`.agents/`](.agents/README.md) に指示、権限、補助コマンド、スキルをまとめる。研究内容は各チャンネルの作業場に置く。Bot の開発文書を自動で読ませないよう、Claude Code は `claudeMdExcludes`、Codex は [作業場をルートとする設定](https://learn.chatgpt.com/docs/config-file/config-advanced#project-root-detection) を使う。
- `src/request_tools.py` が対話中のモデルに実験、定期実行、既定モデル、改善案のツールを提供する。`src/controls.py` が依頼者と送信先を照合し、改善案は `src/improvements.py` で管理者、予定は元のスレッドで依頼者が確定する。[設定と操作例](docs/operations.md)
- `src/jobs.py` が予定と実行状況を保存し、`src/scheduler.py` が実行と配信を担当する。定期実行は毎回新しいセッションで共通の `run_turn` を使う。対話の添付、承認、予定変更用のツールは引き継がない。
- `src/experiments.py` が開始、終了の確認と報告を担当する。起動前に `experiment_command.py` と `gpu.py` で確認し、`experiment_runner.py` がログと終了状態を保存する。実験ノートへの書き込みは `experiment_records.py` にまとめる。
- `src/feedback.py` が Bot の修正案を独立した Git リポジトリで管理する。既定モデルの更新は `src/model_catalog.py` と `src/model_updates.py` で確認し、管理者が対象チャンネルを確認した後に保存する。

## 研究の記録

会話は Slack のスレッドごとに引き継ぐ。複数のスレッドにまたがる判断は、チャンネルの作業場に残す。

| 記録先 | 残す内容 |
| --- | --- |
| [`EXPERIMENTS.sqlite3`](docs/research-memory.md) | 実験ごとの親投稿、実行条件、測定値とログの出所。既存の `EXPERIMENTS.md` はそのまま残す |
| `RESEARCH.md` | 現在の問い、方針とその理由 |
| 作業場の `AGENTS.md` | 本人が今後も適用すると決めた原則 |

## セッションと計測

- 同じスレッドでも Claude Code と Codex のセッション ID は別々に保存する。同じ CLI 内のモデル変更ではセッションを再開する。作業場、プロファイル名、ガード有無、許可利用者の組み合わせが変わると以前のセッションを使わない。
- CLI を切り替えたときだけ、直前の CLI が続けて担当した最大6往復を補う。1往復につき依頼の先頭1,000文字、回答の先頭3,000文字まで。入力添付は直近20件の参照を保持する。CLI 内部の推論や全履歴は転送しない。長期的な研究判断は作業場に残す。
- `runtime/usage.jsonl` は対話、改善、定期実行、実験分析、モデル確認の処理ごとに1行記録する。実行時間は再試行を含み、待ち行列と最終回答の配信を除く。試行数、時間切れの回数、失敗区分を残す。途中の試行で計測が欠けた場合、全体のトークンは未取得にする。[実行と評価の集計](docs/operations.md#実行と評価を振り返る)
- Claude Code は初期イベントのモデルと最終イベントの `usage` を使用。キャッシュ作成分は入力、読み取り分は cache に数える。[Claude のキャッシュ計測](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#tracking-cache-performance)
- Slack では既知のモデル名と版を短く表示し、実行ログにはモデル ID と入力・出力・キャッシュの内訳を残す。Codex のモデル ID は呼び出し時の指定値を使う。0.177.4 の模擬応答試験で [turn.completed](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L116-L126) が再開時に累積値を返すことを確認した。同じセッションの前回値との差を使い、入力からキャッシュ読み取りを除く。推論分を出力に二重加算しない。基準値がない場合や内訳の欠落は未取得とする。

## 動作確認と更新

- 本番の再起動は進行中の依頼や実験を中断し得る。稼働状況を確かめてから更新する。実行中の `scripts/run.sh` を変更する際は別ファイルを用意して `mv` で置き換える。
- 普段は変更した機能だけを試す。例えば招待から最初の会話までは `uv run python -m unittest discover -s tests -k test_onboarding -k test_invite_events`、定期実行は `-k test_jobs -k test_scheduler -k test_notion_schedule` で絞れる。
- 反映前は `uv run python -m unittest discover -s tests --durations 5` で全件を確認する。Slack とモデル API は呼ばない。ローカルソケットが使えない環境では連携の一部がスキップされる。CLI の更新時は再開、権限、利用量の形式も確認する。
- 同じ操作で入力だけが異なる場合は `subTest` で失敗した条件を示す。実際のファイル生成や通信はその動作を確かめるテストに絞り、権限、二重実行、中断後の復旧はそれぞれ失敗を再現できる形で残す。
- `src/`、`scripts/`、依存関係、環境変数の変更は再起動で反映する。`.agents/profiles/` とチャンネル設定の内容は依頼ごとに読む。
- 再起動で停止した通常の依頼は、次回起動時に1回だけ続行を試みる。定期実行は保存済みの配信待ちを引き継ぐ。実行中や送信中に停止して結果が不明な回は再試行しない。

## 設計を見直すとき

[常駐型エージェントの利用者レビュー](docs/always-on-research.md#利用者レビューから学ぶ)で、何が楽になり、どこで手戻りが起きたかを調べる。自分たちの利用者が困った場面を架空の事例で再現し、[返信例と評価方法](docs/always-on-research.md#研究のスレッドで試す返答)を使って比較する。

[FreeHand](https://github.com/microsoft/FreeHand) と [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents) を設計の参考にしている。処理を増やす前に、既存の CLI、[スキル](.agents/skills/README.md)、ツールで解けるかを試す。モデルの更新時には、以前の弱点を補う指示や処理を外して同じ課題を試す。
