# Research Agent の開発

[設計思想](AGENTS.md)は Claude Code と Codex で共通。`CLAUDE.md` は `AGENTS.md` を参照する。

## 動作環境

- Linux、Python 3.12 以降、Git、uv、tmux を使う。[初回セットアップ](README.md#初回セットアップ)の `uv sync --locked` で Python の依存関係をそろえる。
- Claude Code は 2.1.295 以降。Codex CLI の動作確認版は 0.177.4。どちらか一方でも使える。
- [実験終了後の作図](docs/operations.md#実験の図を論文に使う)には bubblewrap、Office 添付の PDF 変換には LibreOffice が必要。

## 変更するときの約束

- `config/.env` の値は読まない・表示しない。非公開の会話や研究記録、`runtime/` のログをテスト、デモ、Git に持ち込まない。外部への投稿や共有には利用者の明示的な許可が必要。
- Python コードは `src/` 直下に置く。CLI の処理から Slack の処理を呼ばない。変更は論理単位でコミットし、メッセージは英語の命令形で書く。
- コメント、docstring、利用者向けの説明は日本語で書く。[README](README.md) は概要、呼び出し方、権限、初回セットアップの4節に絞る。
- [Slack の設定](config/slack-manifest.yaml)を変えたら、README 末尾の `[slack-app]` の `manifest_json=` 以降を次の出力に置き換える。招待のテストで両方の設定を照合する。

```bash
uv run python -c 'import json, yaml, urllib.parse as u; print(u.quote(json.dumps(yaml.safe_load(open("config/slack-manifest.yaml")), ensure_ascii=False, separators=(",", ":")), safe=""))'
```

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

- 同じスレッドでも Claude Code と Codex のセッション ID は別々に保存する。同じ CLI 内のモデル変更ではセッションを再開する。作業場、外部との共有状態、プロファイル名、ガード有無、許可利用者の組み合わせが変わると以前のセッションを使わない。
- CLI をまたいで直近6往復を保持する。再開した CLI には前回の応答後のやり取りだけを補う。新規セッションと、Claude Code がセッションを見つけられず再試行する場合は、保持した範囲を引き継ぐ。1往復につき依頼の先頭1,000文字、回答の先頭3,000文字まで。入力添付は直近20件の参照を保持する。CLI 内部の推論や全履歴は転送しない。長期的な研究判断は作業場に残す。
- 棚卸しの相談は Slack の一時メッセージで届く。送信が確認できた質問と時刻をスレッドごとに記録し、本人がその後に投稿したときだけ渡す。CLI を切り替える際は、その質問を通常の会話と分けて本人と研究を照合する。質問を渡した CLI セッションは本人だけが再開できる。
- `runtime/usage.jsonl` は対話、改善、定期実行、実験分析、モデル確認の処理ごとに1行記録する。実行時間は再試行を含み、待ち行列と最終回答の配信を除く。試行数、時間切れの回数、失敗区分を残す。途中の試行で計測が欠けた場合、全体のトークンは未取得にする。[実行と評価の集計](docs/operations.md#実行と評価を振り返る)
- Claude Code は初期イベントのモデルと最終イベントの `usage` を使用。キャッシュ作成分は入力、読み取り分は cache に数える。[Claude のキャッシュ計測](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#tracking-cache-performance)
- Slack では既知のモデル名と版を短く表示し、実行ログにはモデル ID と入力・出力・キャッシュの内訳を残す。Codex のモデル ID は呼び出し時の指定値を使う。0.177.4 の模擬応答試験で [turn.completed](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L116-L126) が再開時に累積値を返すことを確認した。同じセッションの前回値との差を使い、入力からキャッシュ読み取りを除く。推論分を出力に二重加算しない。基準値がない場合や内訳の欠落は未取得とする。

## 動作確認と更新

- 本番の再起動は進行中の依頼や実験を中断し得る。稼働状況を確かめてから更新する。実行中の `scripts/run.sh` を変更する際は別ファイルを用意して `mv` で置き換える。
- 普段は変更した機能だけを試す。例えば招待から最初の会話までは `uv run python -m unittest discover -s tests -k test_onboarding -k test_invite_events`、定期実行は `-k test_jobs -k test_scheduler -k test_notion_schedule` で絞れる。
- 反映前は `uv run python -m unittest discover -s tests --durations 5` で全件を確認する。Slack とモデル API は呼ばない。ローカルソケットが使えない環境では連携の一部がスキップされる。CLI の更新時は再開、権限、利用量の形式も確認する。
- 同じ操作で入力だけが異なる場合は `subTest` で失敗した条件を示す。実際のファイル生成や通信はその動作を確かめるテストに絞り、権限、二重実行、中断後の復旧はそれぞれ失敗を再現できる形で残す。
- `src/`、`scripts/`、依存関係、環境変数の変更は再起動で反映する。`.agents/profiles/` とチャンネル設定の内容は依頼ごとに読む。
- 再起動で停止した通常の依頼は、次回起動時に1回だけ続行を試みる。承認した操作の途中なら実行許可を失効させ、再実行せずに知らせる。定期実行は保存済みの配信待ちを引き継ぐ。実行中や送信中に停止して結果が不明な回は再試行しない。

## 機能ごとのテスト

**消すとどんな失敗を見逃すか**で残すテストを決める。同じ不具合を複数の場所で再現していたら、利用者の操作から結果まで追えるものを優先する。権限の取り違え、二重実行、記録の消失は、発生するタイミングが異なれば別々に確かめる。

`18f5c91` からの整理結果。複数の機能にまたがるテストは、主な対象ごとにファイル単位で一度だけ数えた。件数は今後の上限にしない。

| 機能 | 整理前 | 整理後 | 残した確認 | 減らした確認 |
| --- | ---: | ---: | --- | --- |
| 招待・研究フォルダ | 39 | 22 | 二重招待、既存フォルダの保護、共有先の変更 | 廃止した自動 Git 同期、案内の文言、再試行の組み合わせ |
| モデル・会話の引き継ぎ | 49 | 27 | 両 CLI の再開、利用者と権限の分離、同時保存 | 起動引数や進捗表示の重複 |
| Slack 履歴・添付 | 49 | 23 | 別チャンネルの参照防止、中断後の再取得、未送信ファイルの分離 | 取得順や長さの細かな違い |
| 会話・コマンド承認 | 76 | 38 | 本人のボタン、操作変更時の再承認、未承認の実行防止 | 同じ扱いになるシェル構文の列挙 |
| 操作カード・モデル用ツール | 65 | 27 | 宛先、入力の検査、カードの更新、両 CLI からの操作 | 指示文の字面、複数箇所での同じ入力エラー |
| 実験・GPU・実験ノート・図 | 121 | 61 | 起動直前の変更、GPU 使用中、記録の照合、結果の配信、PNG・PDF の生成 | 見込み時刻の表示例、作図ガイドの文面、同じ図の再生成 |
| 定期実行 | 34 | 22 | 設定の維持、同時実行、通信復旧後の配信、重複防止 | 一覧の書式、実行と配信で重なる条件 |
| Notion | 76 | 36 | 本人の接続、保存先、重複作成の防止、共有解除 | 旧選択画面、列の型ごとの変換例 |
| 評価・改善・コード修正 | 61 | 34 | 投票の取り消し、研究の分離、未送信時の復旧、差分と承認の対応 | カードの細部、同じ拒否条件の繰り返し |
| モデル更新・利用量 | 47 | 20 | 実際に使える版、適用先、古い承認、トークンの集計 | 表示名や桁数、旧記録の組み合わせ |
| 再起動・再接続 | 22 | 8 | 一度だけ続行、待機中の依頼、権限の失効、子プロセスの停止 | 空の状態の処理、内部の呼び出し順 |
| **合計** | **639** | **318** | | |

自動テストは Slack、Notion、モデルの応答と GPU の状態を模擬する。実際の権限や表示、図の読みやすさは人が確認する。表の右端にある入力例で不具合が起きたら、その事例を再現してから直す。

## 設計を見直すとき

[常駐型エージェントの利用者レビュー](docs/always-on-research.md#利用者レビューから学ぶ)で、何が楽になり、どこで手戻りが起きたかを調べる。自分たちの利用者が困った場面を架空の事例で再現し、[返信例と評価方法](docs/always-on-research.md#研究のスレッドで試す返答)を使って比較する。

[FreeHand](https://github.com/microsoft/FreeHand) と [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents) を設計の参考にしている。処理を増やす前に、既存の CLI、[スキル](.agents/skills/README.md)、ツールで解けるかを試す。モデルの更新時には、以前の弱点を補う指示や処理を外して同じ課題を試す。
