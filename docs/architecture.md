# システム設計と担当コード

**モデルが調査・実験・伝え方を選び、Bot が権限と承認内容を照合して実行・配信する。** Claude Code と Codex は受付、承認、実験、配信を共有する。

[変更箇所](#どこを変更するか) · [会話の引き継ぎ](#会話と記録の引き継ぎ) · [配信と復旧](#実行と配信の境界) · [要件](requirements.md) · [DB](database.md)

## どこを変更するか

文章や研究手順の改善は [共通指示とスキル](../.agents/README.md) から始める。依頼に応じて [実験の準備](../.agents/skills/experiment-setup/SKILL.md) や [スライド作成](../.agents/skills/slides/SKILL.md) の手順を案内する。

### 会話と承認

| 変更したいこと | 担当コード | モデルが使うツール |
| --- | --- | --- |
| 手順・参考資料 | [skills.py](../src/skills.py) が最初に名前と概要を伝え、選ばれたスキルの資料だけを読み取り時に照合 | `read_research_guide` |
| Slack 履歴・返信の停止 | [slack_reader.py](../src/slack_reader.py) で閲覧範囲を絞り、[threadstate.py](../src/threadstate.py) で停止期間を保存 | `search_slack`、`read_thread`、`set_thread_watch` |
| 本人の判断待ち | [pending_actions.py](../src/pending_actions.py) で抽出し、`slack_reader.permalink` で投稿先を確認 | `read_pending_actions` |
| 返信ごとの利用量 | [reply_records.py](../src/reply_records.py) の投稿と実行ログを [usage_report.py](../src/usage_report.py) で集計 | `read_reply_usage` |
| [個人・研究室の記録](#メモリーの参照と配信) | [memory.py](../src/memory.py) で閲覧範囲と版を照合。[memory_ui.py](../src/memory_ui.py) で変更・承認 | `read_memory`、`manage_memory` |
| 既定モデル | [model_catalog.py](../src/model_catalog.py) で候補を探し、[model_updates.py](../src/model_updates.py) で利用確認・承認 | `propose_default_model` |

- **ツール**　[request_tools.py](../src/request_tools.py) で両 CLI の案内と引数検査に同じ定義を使う。提案の保存と照合は `FILES` を参照する。
- **ボタン**　[bot.py](../src/bot.py) の `on_thread_card` が実験・予定・Notion の操作をスレッド内で順に処理。[controls.py](../src/controls.py) の `matching_card` が依頼者・投稿 ID・提案の版を照合する。コマンドの承認・却下は `on_approval` がコマンド ID を照合する。

### 調査と実験

| 変更したいこと | 担当コード | ツール・操作 |
| --- | --- | --- |
| 既出の文献 | [slack_reader.py](../src/slack_reader.py) で同じスレッドか研究内の Bot 投稿から ID を取得。[先行研究スキル](../.agents/skills/literature-review/SKILL.md) で版を照合 | `read_paper_history` |
| 開始カード・監視・配信 | [experiments.py](../src/experiments.py) で進行管理。[experiment_run.py](../src/experiment_run.py) で起動・記録し、モデルの見積もりを開始時刻に足す | `read_experiment_timings`、`propose_experiment` |
| 実験の実行条件 | [experiment_command.py](../src/experiment_command.py) と [gpu.py](../src/gpu.py) で検査し、[experiment_runner.py](../src/experiment_runner.py) で実行 | 本人の開始操作 |
| 終了時の分析 | [experiment_report.py](../src/experiment_report.py) が同じ研究の記録に絞り、[experiment_records.py](../src/experiment_records.py) が測定値と元ログを照合。[研究評価スキル](../.agents/skills/research-evaluation/SKILL.md) で比較条件と主張を確認 | `read_research_note`、[実験と議論の参照](research-memory.md#過去の判断をたどる) |
| 論文図 | [作図スキル](../.agents/skills/scientific-figures/SKILL.md) で表現を選び、[figures.py](../src/figures.py) で描画 | `render_figure`、`view_figure` |
| 図の送信 | [figure_candidates.py](../src/figure_candidates.py) で選択画像を再検査。原稿用 PDF は `experiments.publish_figure` で送信 | `attach_figure`、`prepare_paper_figure` |

### 定期実行・改善・Notion

| 変更したいこと | 担当コード | モデルが使うツール |
| --- | --- | --- |
| 予定 | [jobs.py](../src/jobs.py) で登録・履歴を管理。予定一覧の時刻と適用モデルは照会時に計算。[scheduler.py](../src/scheduler.py) で本文・添付の送信ごとに配信先と共有事項の版を照合 | `list_tasks`、`schedule_task`、`manage_task` |
| 週報 | [weekly_report.py](../src/weekly_report.py) で実験・利用回数・改善件数を集計。管理先には合計だけを配信。研究ごとの詳細は依頼時にその研究内でモデルに渡す | `read_usage_report` |
| 研究の棚卸し | [research_review.py](../src/research_review.py) で更新分を選び、終了報告と共通の [experiment_history.py](../src/experiment_history.py) で過去の実験を照合。[research_memory.py](../src/research_memory.py) で未評価欄を更新。[自動更新と取り消し](../src/nightly_changes.py) を記録し、[方針の相談](../src/review_card.py) を次の会話で表示 | `search_experiments`、`read_metrics`、共有事項があるときだけ `read_memory`。対話では `nightly_changes` |
| 共通の改善 | [improvements.py](../src/improvements.py) で承認と適用先を管理。[feedback.py](../src/feedback.py) で別の作業コピーと差分を照合 | `propose_improvement` |
| コードの自動反映 | [隔離テスト](../src/proposal_tests.py) → 差分の承認 → [GitHub のテストとマージ](../src/github_merge.py) → [本番の切り替え](../src/deployment.py) | 管理チャンネルの承認ボタン |
| Notion 接続・検索 | [setup_notion.py](../src/setup_notion.py) で初期設定、[notion_auth.py](../src/notion_auth.py) で接続と権限を確認 | `manage_notion`、`find_notion_targets`（保存先・列）、`search_notion` |
| Notion 読み書き | [notion.py](../src/notion.py) で操作を確かめ、[notion_api.py](../src/notion_api.py) で通信 | `read_notion`、`add_notion_page`、`propose_notion_change` |

Notion は両 CLI が共通の MCP を使う。対話で `notion_search` が有効なら本人の共有先を検索できる。未接続なら接続確認と設定を案内する。定期実行の `notion` には承認済みの1件を渡す。各操作時と書き込み直前に本人・チャンネル・接続キー・[保存先の権限](database.md#notion-の接続先)を照合する。

## 起動と診断

- [startup.py](../src/startup.py) が作業場所とファイル権限を設定する。`--check` は設定・ログイン・任意機能を診断して終了する。
- 常駐時は親がログと異常終了からの再起動、子の [bot.py](../src/bot.py) が Slack 接続と復旧を担う。復旧前に排他ロックを取り、[スレッド DB を確認する](operations.md#スレッドの移行と復旧)。
- 一時的な切断は受信側で復旧する。認証や保存先に問題があれば停止し、運用者に修正を求める。

## 依頼から返信まで

| 順番 | 入口と処理 |
| --- | --- |
| 1. 受付 | `bot.py` の `on_mention`、`on_thread_message`、`route` で重複・本人・メンション・返信設定を確認。スレッドごとに順番を保つ。 |
| 2. 作業場 | [onboarding.py](../src/onboarding.py) が招待時に [研究フォルダ](../src/registry.py) を決定。初回案内と週報で同じ設定を使い、送信前に [参加状況と作業場](../src/profiles.py) を再確認。 |
| 3. 入力 | [turn.py](../src/turn.py) の `Turn` が設定・合意・[添付](../src/attachments.py)・[指示](../src/prompts.py)・ツールを用意。参照可能な親投稿を題にも使い、本文は一度だけ渡す。 |
| 4. モデル | `bot.run_turn` が [cli.py](../src/cli.py) 経由で CLI を起動し、[進捗](../src/status.py) と [実行記録](../src/usage.py) を残す。 |
| 5. 返信 | [replies.py](../src/replies.py) と [controls.py](../src/controls.py) で回答・操作確認・管理者への提案を分ける。[slack_blocks.py](../src/slack_blocks.py) で本文を組み、[approval_cards.py](../src/approval_cards.py) で差分とコマンドの確認を表示。[slack_delivery.py](../src/slack_delivery.py) で投稿と受領を確認。 |

- [turn.serve_tools](../src/turn.py) は依頼者、参照先、使える操作を確かめてからツールを実行する。
- [isolated.run_once](../src/isolated.py) は初回案内、夜間の棚卸し、定期実行、実験報告を新しい会話で1回実行する。案内と棚卸しでは一時フォルダを使う。
- [メンションで選んだモデル](features.md#会話とモデル)が必要なスキルを読む。定期実行では予定の設定、実験報告では報告時のスレッド設定を使う。

スキルの参考資料は `read_research_guide` の `section` で節を選べる。`references/` の第2見出しが一つに絞れれば、冒頭・節一覧・該当節とその小見出しを渡す。省略時や曖昧な場合は全文を渡す。スキル本体と `assets/` の検査手順は常に全文を渡す。

### 二つの CLI の違い

| 処理 | [Claude Code](../src/claude.py) | [Codex](../src/codex.py) |
| --- | --- | --- |
| 起動 | `claude -p` | `codex exec --json` |
| シェル | Bash 実行前に [guard.py](../src/guard.py) を呼ぶ | 直接のシェルを止め、[guarded_shell.py](../src/guarded_shell.py) から同じ検査を呼ぶ。1回120秒・出力32 KiBまで |
| モデル ID | 初期イベントの値 | 呼び出し時の指定値 |
| 研究フォルダ内の指示 | `claudeMdExcludes` で Bot の開発文書を除外 | [作業場をルートに設定](https://learn.chatgpt.com/docs/config-file/config-advanced#project-root-detection) |

両方とも研究用コマンドは Bot と同じ Linux ユーザーでホスト上で動く。検査対象は実行前のコマンドで、スクリプト内部は対象外。[作図コードの隔離](operations.md#実験の図を論文に使う)

## 会話と記録の引き継ぎ

[sessions.py](../src/sessions.py) が CLI ごとの再開情報、[threadstate.py](../src/threadstate.py) と [thread_store.py](../src/thread_store.py) が [スレッドごとの状態](database.md#スレッドと管理設定) を扱う。

| 場面 | 引き継ぐもの |
| --- | --- |
| 同じ CLI | モデル変更時も利用者・作業場・外部共有・権限・Notion 接続などが一致すれば再開する。初回指示は会話の開始時だけ渡す。 |
| CLI の切り替え | 直近6往復を保持し、前回の回答後の差分を補う。1往復につき依頼の先頭1,000文字、回答の先頭3,000文字、添付参照は直近20件。研究方針の相談は返事と一緒に引き継ぐ。 |
| 履歴と添付 | 確認済みの位置から差分を取得。依頼の重複や添付の欠落時は前の範囲も確認。`deferred_history` は復旧時も元の依頼時点まで取得する印。 |
| 回答中の追記 | CLI が戻ったときに本人の追記と添付を投稿順に渡し、最後の回答と添付だけを送る。承認・設定変更・他の人の投稿は別に扱い、実行中の処理は続ける。 |
| 順序のずれ | 遅着した依頼は先に答えた質問の後に残す。配信だけが遅れた場合は元の順序を保つ。最新の依頼者と添付の確認位置を維持する。 |
| 操作の却下 | 保留から外し、同じ作業場・権限の会話に却下を記録。次の依頼で CLI を呼ぶ。 |
| 返信の停止 | `watch_pauses` に停止期間を記録し、停止中は終了時刻を空にする。夜間と終了分析ではその間の雑談を除く。旧記録に再開時刻しかなければ再開前の雑談を除く。 |
| 別の実験 | 研究の `AGENTS.md` から問い・方針・教訓を引き継ぎ、必要なら [実験ノートと会話](research-memory.md#過去の判断をたどる) に戻る。 |
| 定期実行 | 毎回新しいセッションで、今回に必要な権限と資料だけを渡す。 |

## メモリーの参照と配信

1. **入力**　ワークスペース ID とユーザー ID で本人を識別し、共通・チャンネル限定の `style` を渡す。今回の依頼、チャンネル限定の希望、本人の明言、推測の順に優先する。
2. **参照**　`read_memory` は現在の共有事項を12件ずつ返す。対話の `scope=personal` ではここで使える本人の背景も読める。定期実行と実験報告のツールは共有事項だけ。実験報告には開始者の `style` を渡す。
3. **更新**　[保存処理](../src/memory_store.py) は見出し・用途・明言か推測かを記録。個人設定の照会や変更は元の投稿と Bot の返答を研究の棚卸しから外す。
4. **送信**　本人・Bot の参加、ワークスペース、外部共有、作業場・権限、項目 ID・版・期限を照合。中断から復旧した添付や実験の図も送信直前に確かめる。
5. **再開**　好みを使った回は本人・ワークスペース・作業場・設定 ID と版の一致が条件。ツールでメモリーを読んだ回は再開 ID と引き継ぎ要約を残さない。設定変更・共有申請時もセッションを切り離す。投稿済みの内容と CLI 側の履歴は残る。

[夜間の整理](../src/memory_review.py) は本人・適用範囲ごとに研究の棚卸しと別のセッションで行う。参照権が失効した研究を除き、モデルが更新のあった範囲から残す項目と外す項目を番号で返し、コードが出典・用途・期限・権限・版を照合する。

[memory_protection.py](../src/memory_protection.py) が起動時に bubblewrap を検査。Claude Code、Codex の研究用ツール、実験、添付の PDF 変換から保存先と旧版の鍵を隠す。Codex 本体にはファイルのアクセス制限を使う。研究フォルダとネットワークは使える。[起動条件](memory-design.md#起動時の確認) · [移行](database.md#メモリー)

Codex の MCP サーバー（`research`、`requests`）は専用の親から bubblewrap を起動する。起動用スレッドの終了後も標準入出力で直接通信し、Linux の `pidfd_open` で Codex 本体の終了を検知してツールを止める。

## 実行と配信の境界

| 中断したところ | 復旧時の動き |
| --- | --- |
| 実行中 | [未処理の行](database.md#スレッドと管理設定)を確認。通常の会話は作業場と権限が依頼時に一致すれば1回だけ再開を試みる。承認済みの操作は中断状況を通知する。実験は既存の出力フォルダを照合する。 |
| 同じイベントの再受信 | 受付中は直近4,096件を保持。再起動後も処理中・配信待ちと、各スレッドの直近20件および1日分の配信を照合。 |
| 確認カードの送信前 | 操作を再実行しないよう、処理中の記録から配信記録へ移す。 |
| 回答の作成後 | 通常・実験報告は `threads.sqlite3`、定期配信は [実行履歴](database.md#定期実行と週報) の本文を使う。 |
| 投稿の結果が不明 | カードを伴う回答も、本文の照合 ID を Slack の投稿と突き合わせる。未送信と確認できた本文だけを再送し、承認カードや送信途中の添付は再送しない。 |
| カードの更新失敗 | 定期実行・Notion の結果とモデル変更の選択・管理者を保存。同じボタンの再操作では権限を確認し、表示だけを更新する。 |

本文と添付の送信は [slack_delivery.py](../src/slack_delivery.py) にまとめ、通常返信と実験報告は別々に再送を管理する。実験の開始時は、元カードの更新と報告見込みの返信を別々に確認する。予告の再送は未送信が確実な場合に限る。[ボタンと配信の復旧手順](operations.md#ボタンを押しても反応がないとき)

## モデルの利用量

[usage.py](../src/usage.py) は試行回数・時間切れ・失敗区分・時間・トークン数を記録する。時間は再試行を含み、順番待ちと回答の配信を除く。[集計の見方](operations.md#実行と評価を振り返る)

- Claude Code は最終イベントの [`usage`](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#tracking-cache-performance) を使い、キャッシュ作成分を入力、読み取り分をキャッシュに数える。
- Codex は [`turn.completed`](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L116-L126) の累積値から前回値を引く。入力からキャッシュ読み取り分を除き、推論分を出力に含める。再開時の基準値や内訳に欠落があれば合計は未取得とする。
- 返信末尾に担当モデル、エフォート、所要時間、合計トークン数を表示する。旧版の利用明細と週報では、同じ回答に使った各モデルを引き続き集計する。

## SQLite 以外の保存先

`runtime/` からの相対パス。会話・添付を含むため Git の対象外とする。

| 保存先 | 内容 |
| --- | --- |
| `memory/<team>/users/<owner>/MEMORY.md` | 本人の発言・推測を平文で保存 |
| `memory/<team>/workspace/MEMORY.md` | 研究室の共有事項と申請。[索引](database.md#メモリー) で範囲と版を確認 |
| `research-folders.json` | 自動作成した研究フォルダとチャンネル ID の対応。[手動設定](research-memory.md#既存フォルダを使うときとチャンネル名を変えるとき) |
| `threads.json.bak` | [SQLite 移行](operations.md#スレッドの移行と復旧) 前の原本 |
| `approvals.json` | [コマンドの保留と一度限りの許可](../src/approvals.py)。許可時に実行先と権限を照合し、再起動で失効 |
| `attachments/` | 受信資料をチャンネル・投稿別に保存。送信分は作業場の `outbox/` に依頼別に置き、[workspace.py](../src/workspace.py) が配信を確認 |
| `experiments/<実行ID>/` | `runner.lock`、`output.log`、`returncode`、出力ファイル。[実験ノート](database.md#実験ノート) の `run_id` と照合 |
| `feedback/` | 管理先ごとに `state-<チャンネルID>.json` と `worktree-<チャンネルID>/`。旧案は元の管理先で `state.json` と `worktree/` を使う。保存ブランチは `repository.git/` |
| `usage.jsonl` | 実行の種類・時間・トークン数・失敗区分、取得したスキル資料の版と成否。回答 ID で [Slack 投稿](database.md#返信と実行記録) と照合 |
| `bot.log`、`guard.log` | 接続・復旧、承認対象のコマンド |

## Python を使い続ける理由

Slack の [Socket Mode](https://docs.slack.dev/tools/bolt-python/concepts/socket-mode/) と CLI の応答待ちは [スレッド](https://docs.python.org/3.12/library/threading.html) で並行処理し、推論・実験・作図は別プロセスで実行する。実験と同じ Python にそろえると導入先で管理する実行環境も一つで済む。[処理時間の実測](validation.md#bot-の処理時間)

ボタンが遅いときは通信待ち、DB の書き込み待ち、CPU 時間を分けて測る。起動時間やメモリが制約なら、依頼ごとに起動するツール単位で性能・導入手順・権限・再開動作を比較する。
