# システム設計と担当コード

[ドキュメント一覧](README.md) · [要件定義書](requirements.md) · [DB 設計書](database.md)

**モデルが何を提案するかを決め、Bot が誰の依頼をどこまで実行できるか確かめる。** Claude Code と Codex で、Slack の受付、実験の起動、承認と配信の処理を共有する。

## 起動と診断

| 処理 | 担当 |
| --- | --- |
| CLI の入口 | [startup.py](../src/startup.py) が作業場所とファイル権限を設定。`--check` は設定、ログイン、任意機能を調べて終了 |
| 常駐 | 親がログと異常終了からの再起動を担当。子が [bot.py](../src/bot.py) で Slack に接続し、排他ロックを取得してから前回の処理を復旧 |
| 障害 | 一時的な切断は受信側で復旧。認証エラーや保存先の問題は運用者に修正を依頼して停止 |

## 依頼から返信まで

| 順番 | 責務 | 実装 |
| --- | --- | --- |
| 1. 受け付ける | イベントの重複、利用者、メンション、スレッドの返信設定を確認する。同じスレッドの依頼を順に処理する。 | [bot.py](../src/bot.py) の `on_mention`、`on_thread_message`、`route` |
| 2. 作業場を決める | チャンネルの参加・共有状況と設定から作業場を選ぶ。招待時の作成と既存フォルダの照合を担当する。 | [onboarding.py](../src/onboarding.py)・[registry.py](../src/registry.py)・[profiles.py](../src/profiles.py) |
| 3. 入力を整える | 設定、直近の合意、添付、ツールとスキルを用意する。履歴に参照できる親投稿があれば、スレッドの題にも使い、同じ本文を二重に渡さない。 | [turn.py](../src/turn.py) の `Turn`・[attachments.py](../src/attachments.py)・[prompts.py](../src/prompts.py)・[skills.py](../src/skills.py) |
| 4. モデルを呼ぶ | 共通の `run_turn` から選んだ CLI を起動し、進捗、実行時間、利用量を記録する。 | [cli.py](../src/cli.py)・[claude.py](../src/claude.py)・[codex.py](../src/codex.py)・[status.py](../src/status.py)・[usage.py](../src/usage.py) |
| 5. 結果を渡す | 通常の回答、操作の確認、管理者への提案を分け、送信先を再確認する。 | [replies.py](../src/replies.py)・[controls.py](../src/controls.py)・[slack_blocks.py](../src/slack_blocks.py)・[slack_delivery.py](../src/slack_delivery.py) |

### 二つの CLI の違い

| 処理 | Claude Code | Codex |
| --- | --- | --- |
| 呼び出し | `claude -p` | `codex exec --json` |
| 研究用のシェル操作 | Bash 実行前のフックが [guard.py](../src/guard.py) に問い合わせる | 直接のシェルを無効にし、[guarded_shell.py](../src/guarded_shell.py) から同じ検査を呼ぶ。1回120秒、出力32 KiBまで |
| モデルの確認 | 初期イベントに含まれるモデル ID | 呼び出し時に指定したモデル ID |

両方とも研究用コマンドは Bot と同じ Linux ユーザーでホスト上で動く。実行前の検査はスクリプト内部まで保証しない。作図コード専用の隔離環境は[論文図の運用](operations.md#実験の図を論文に使う)を参照。

[`.agents/`](../.agents/README.md) に指示、権限、補助コマンド、スキルをまとめる。研究内容は各チャンネルの作業場に置く。Bot の開発文書を自動で読ませないよう、Claude Code は `claudeMdExcludes`、Codex は [作業場をルートとする設定](https://learn.chatgpt.com/docs/config-file/config-advanced#project-root-detection) を使う。

## Python を使い続ける理由

Slack との通信は [Bolt for Python の Socket Mode](https://docs.slack.dev/tools/bolt-python/concepts/socket-mode/) を使う。Bot は主に通信と子プロセスの応答を待つ。モデルの推論は外部の CLI に、実験と図の描画は別プロセスに任せる。この分担では [Python のスレッド](https://docs.python.org/3.12/library/threading.html)で複数の依頼を待てる。

[架空の会話で測った結果](validation.md#bot-の処理時間)から、当面は Python のまま運用する。[JavaScript 版の Bolt](https://docs.slack.dev/tools/bolt-js/concepts/socket-mode/) でも Slack を受け付けられるが、現状は描画や実験に Python を使う。受付を TypeScript に移すと、導入先で二つの実行環境を管理する手間が増える。今回、他言語への移植や実測比較は行っていない。

履歴が増えると、返信のたびに全スレッドの記録を書き直す負担が大きかった。現在は Python 標準の SQLite で[対象のスレッドだけを更新する](database.md#スレッドと管理設定)。

同時利用でボタンの応答が遅れる場合は、通信待ち、DB の書き込み待ち、CPU 時間を分けて測る。起動時間や使用メモリが運用を制限する場合は、依頼ごとに起動するツール部分だけを Go などで試し、性能・導入手順と権限・再開テストの結果を比較する。

## どこを変更するか

**カードの操作**　[bot.py](../src/bot.py) の `on_thread_card` が実験・定期実行・Notion のボタンを受け付け、同じスレッドの操作を順に処理する。[controls.py](../src/controls.py) の `matching_card` が依頼者、投稿 ID、提案の版を照合する。コマンドの承認・却下は `on_approval` で掲示したコマンドの ID を照合する。

| 変更したいこと | モデルが使うツール | Bot の担当 |
| --- | --- | --- |
| 回答の文章・研究手順 | `read_research_guide` | [共通指示とスキル](../.agents/README.md)を選び、必要な手順だけを渡す。[スライド](../.agents/skills/slides/SKILL.md)もこの仕組みで雛形と点検手順を案内 |
| Slack の参照と返信の停止 | `search_slack`、`read_thread`、`set_thread_watch` | [slack_reader.py](../src/slack_reader.py) が閲覧範囲を絞り、[threadstate.py](../src/threadstate.py) が設定を保存 |
| 個人の記録と研究室の共有事項 | `manage_memory`、`read_memory` | [memory.py](../src/memory.py) が閲覧範囲と版を検査。[memory_ui.py](../src/memory_ui.py) が変更と管理者の承認、[memory_store.py](../src/memory_store.py) が保存、[memory_review.py](../src/memory_review.py) が個人の記録の整理を担当 |
| 判断待ちの確認 | `read_pending_actions` | [pending_actions.py](../src/pending_actions.py) が本人の判断待ちを集める。元の投稿先は [slack_reader.py](../src/slack_reader.py) の `permalink` で確認する |
| 回答の実行情報 | `read_reply_usage` | [reply_records.py](../src/reply_records.py) が確認済みの投稿を管理。[usage_report.py](../src/usage_report.py) がスレッドの回答別明細、週報、全体集計で同じ実行ログを読む |
| 実験の提案・起動 | `propose_experiment` | [experiments.py](../src/experiments.py) がカード・進行・配信を管理。[experiment_run.py](../src/experiment_run.py) が起動と記録を担当。[experiment_command.py](../src/experiment_command.py) と [gpu.py](../src/gpu.py) が条件を照合し、[experiment_runner.py](../src/experiment_runner.py) が実行 |
| 研究資料と測定値 | `read_research_note`、`read_metrics` | [experiment_report.py](../src/experiment_report.py) が終了時の分析を準備。[research_memory.py](../src/research_memory.py) が終了分析で省略した研究フォルダの `AGENTS.md` の原文を返す。[experiment_records.py](../src/experiment_records.py) が実験ノートと元ログを照合する |
| 論文図 | `render_figure`、`view_figure`、`attach_figure`、`prepare_paper_figure` | [作図スキル](../.agents/skills/scientific-figures/SKILL.md) に沿ってモデルが表現と仕上げ方を決める。[figures.py](../src/figures.py) と [figure_candidates.py](../src/figure_candidates.py) が描画と選択した画像の再検査を担当 |
| 先行研究の調査 | `read_paper_history` | [slack_reader.py](../src/slack_reader.py) が依頼スレッドまたは同じ研究チャンネルの Bot 投稿から文献 ID を抽出。手動・定期・実験終了時に[先行研究スキル](../.agents/skills/literature-review/SKILL.md)で既出の版や研究との違いを判断する |
| 定期実行・週報 | `list_tasks`、`schedule_task`、`manage_task`、`read_usage_report` | [jobs.py](../src/jobs.py) が予定と各回を保存し、`weekly_settings(timezone)` で初回と再登録の設定を統一。[weekly_report.py](../src/weekly_report.py) が手動・定期で集計を共有。[scheduler.py](../src/scheduler.py) が本文の各投稿と添付の直前に配信先と共有事項の版を再確認 |
| Notion | `manage_notion`、`find_notion_targets`、`notion_schema`、`search_notion`、`read_notion`、`add_notion_page`、`propose_notion_change` | [setup_notion.py](../src/setup_notion.py) が初期設定、[notion_auth.py](../src/notion_auth.py) が接続と権限、[notion.py](../src/notion.py) が操作、[notion_api.py](../src/notion_api.py) が通信を担当 |
| 研究ごとの棚卸し | 測定値を省略した場合の `read_metrics` | [research_review.py](../src/research_review.py) が対象を選び、[research_memory.py](../src/research_memory.py) が `AGENTS.md` の未評価欄を更新。教訓は [review_card.py](../src/review_card.py) で本人が承認した後に更新 |
| 共通の改善・コード修正 | `propose_improvement` | [improvements.py](../src/improvements.py) が承認と適用範囲、[feedback.py](../src/feedback.py) が別の作業コピーと差分の照合を担当 |
| 既定モデルの変更 | `propose_default_model` | [model_catalog.py](../src/model_catalog.py) が候補を探し、[model_updates.py](../src/model_updates.py) が利用確認と管理者の選択を扱う |

[request_tools.py](../src/request_tools.py) は、今回使えるツールの定義を両 CLI への案内と Bot 側の引数検査で共用する。提案の保存先と読み取り時の照合には同じ対応表 `FILES` を使う。定期実行は毎回新しいセッションで始まり、通常の会話の添付や実行許可を引き継がない。終了分析の `read_thread` はその実験が対象になる。

**Notion** は両 CLI が Bot の共通 MCP を通じて使う。対話では `notion_search` が有効なら本人に共有された保存先を検索でき、未接続なら接続確認と設定案内だけを使える。定期実行では `notion` に登録時に承認した保存先を1件だけ渡す。Bot は操作のたびに、依頼者、チャンネル、現在の接続キーと[保存先の権限](database.md#notion-の接続先)を一度に照合し、書き込む直前に再確認する。

[skills.py](../src/skills.py) は依頼ごとにスキルを探す。たとえば[実験の準備](../.agents/skills/experiment-setup/SKILL.md)は実験を提案できるときに案内する。読める資料の一覧は `read_research_guide` の引数検査と読み取りで共用する。

## メモリーの参照と配信

1. **依頼者を確かめる**　Slack のワークスペース ID とユーザー ID で本人を識別する。本人への回答には、共通とチャンネル限定の `style` を渡す。今回の依頼、チャンネル限定の希望、本人の明言、推測の順で優先する。
2. **必要な記録を読む**　`read_memory` は現在のチャンネルで承認された共有事項を返す。対話中に `scope=personal` を選ぶと、ここで有効な本人の記録を背景情報も含めて読める。いずれも12件ずつ返す。定期配信と実験報告でツールが返すのは共有事項だけ。実験報告には、開始した本人の `style` も入力に添える。
3. **会話から記録する**　今後も役立つ情報をモデルが選び、`manage_memory` で見出しと用途、本人の発言か推測かを添えて保存する。更新に使った投稿を添付の再取得、Slack 検索、研究の棚卸しから外す。研究室での共有は管理者が承認する。
4. **送信する**　ワークスペース、本人と Bot の参加、外部共有の有無、作業場と権限、参照した項目の ID・版・期限を照合する。配信待ちに共有が解除されたら旧回答の送信を止め、実験や外部操作を繰り返さない。

**毎晩の整理**　研究の棚卸しとは別のセッションを本人と適用範囲ごとに開く。モデルには更新のあった範囲の本文と判断に必要な項目情報を渡し、残す項目と外す項目の番号を受け取る。コードが本人の発言、用途、期限、権限、版を照合してから反映する。[見直す範囲](operations.md#毎晩の棚卸し)

[memory_protection.py](../src/memory_protection.py) は起動時に bubblewrap を検査する。Claude Code、Codex の研究用ツール、実験コマンド、添付の PDF 変換には bubblewrap を使う。Codex 本体ではファイルのアクセス制限で保存先と旧版の鍵の読み書きを禁止する。ネットワークや研究フォルダは引き続き利用できる。[起動条件と保護の範囲](memory-design.md#起動時の確認) · [Markdown への移行](database.md#メモリー)

Codex の MCP サーバー（`research`、`requests`）を隔離するときは、専用の親プロセスから bubblewrap を起動する。Codex の起動用スレッドが終了しても接続を保ち、Codex 本体の終了を Linux の `pidfd_open` で検知してツールを止める。標準入出力は Codex とツールが直接やり取りする。

## 会話と記録の引き継ぎ

[`threadstate.py`](../src/threadstate.py) が会話と実行の状態を扱い、[`thread_store.py`](../src/thread_store.py) が `runtime/threads.sqlite3` に保存する。起動時は同じ保存先での二重起動を防ぎ、[旧 JSON の移行と整合性の確認](operations.md#スレッドの移行と復旧)を済ませてから中断した依頼を復旧する。

- **同じスレッド**　[sessions.py](../src/sessions.py) が CLI ごとにセッションを保存する。同じ CLI のモデル変更なら、設定の一致を確認して再開する。利用者の範囲、作業場、外部共有、権限、本人の Notion 接続などが変われば履歴の利用範囲を見直す。
- **会話と添付の取得**　通常は確認済みの位置から差分を取得する。別の依頼と重なったときや、保存済みの添付が欠けたときは以前の範囲も確認する。履歴の取得を後回しにした依頼には `deferred_history` を記録し、再起動後も元の依頼時点までの参照可能な投稿と添付を取得する。
- **メモリーを使う回**　返信の好みを使った会話は本人、ワークスペース、作業場、設定の ID と版が一致する場合に再開する。共有事項や本人の設定をツールで読んだ回は、取り消しに備え、CLI の再開用 ID と次の会話への要約を残さない。本人の設定や共有申請を扱った回も CLI のセッションを切り離す。すでに届いた投稿や各 CLI の履歴は別に残る。
- **CLI の切り替え**　直近6件のやり取りを保持し、再開した CLI には前回の回答後のやり取りを補う。1往復につき依頼の先頭1,000文字、回答の先頭3,000文字まで。入力添付の参照は直近20件。本人にだけ表示した相談は本人と研究を照合して渡す。
- **順番が前後したとき**　Slack から遅れて届いた依頼への回答は、先に答えた質問の後に残す。回答の配信だけが遅れたときは元の順序を保つ。どちらも最新の依頼者と添付の確認位置を維持する。
- **回答中の追記**　通常の回答は、CLI が戻った時点で同じ人の続きの投稿を確認する。添付の取得を待ち、投稿順に同じセッションへ渡す。前の下書きは保留し、最後の回答と添付だけを送る。操作の承認、設定の変更、別の人の投稿は個別に扱う。実行中の CLI への割り込みや、実行済みの操作の取り消しは行わない。
- **初回の相談**　初回の指示は会話が始まるときだけ渡す。決めていない条件があれば、モデルを切り替えても直前の質問から相談を続けられる。
- **操作の却下**　承認待ちから取り下げ、同じ作業場と権限の会話に却下した操作を記録する。CLI を呼ぶのは次の依頼が届いてから。
- **別の実験**　研究フォルダの `AGENTS.md` で問いと方針、合意した教訓を確認する。必要に応じて[実験ノートの測定値や Slack の議論](research-memory.md#過去の判断をたどる)を調べる。
- **自動返信の停止**　スレッドごとの `watch_pauses` に停止と再開の時刻を記録する。停止中の区間は終了時刻を空にする。夜間の棚卸しと実験の終了分析では、Slack から受け取った投稿を[対象期間と照合](operations.md#毎晩の棚卸し)してからモデルに渡す。古い形式で再開時刻しか分からないときは、再開前の人同士の発言を除く。

## SQLite 以外の保存先

以下はサーバーの `runtime/` からの相対パス。会話やファイルを含むため、Git や公開資料に含めない。SQLite の列と状態は[DB 設計書](database.md)で管理する。

| 保存先 | 内容と照合先 |
| --- | --- |
| `memory/<team>/users/<owner>/MEMORY.md` | [本人の発言と会話からの推測](database.md#メモリー)。ワークスペースと本人ごとに分けた平文 |
| `memory/<team>/workspace/MEMORY.md` | 研究室の共有事項と承認待ちの案。適用範囲と承認状態は [SQLite の索引](database.md#メモリー)で照合 |
| `research-folders.json` | 自動作成した研究フォルダとチャンネル ID の対応。手動設定は [チャンネル設定](research-memory.md#既存フォルダを使うときとチャンネル名を変えるとき) を参照 |
| `threads.json.bak` | [SQLite への移行](operations.md#スレッドの移行と復旧)時に退避した旧版の原本。移行後の記録は `threads.sqlite3` に蓄積 |
| `sessions.json` | スレッドごとの登録状態と、CLI ごとのセッション ID・再開できる範囲 |
| `approvals.json` | [approvals.py](../src/approvals.py) が管理する保留中のコマンドと一度限りの許可。実行先と権限を照合してから保留を許可に切り替える。再起動時は実行許可を失効させる |
| `attachments/` | 受信資料をチャンネルと投稿ごとに保存。送信用の添付は各作業場の `outbox/` に依頼ごとに分ける。[workspace.py](../src/workspace.py) が送信済みと保留を区別 |
| `experiments/<実行ID>/` | `runner.lock`、`output.log`、`returncode` と出力ファイル。[実験ノート](database.md#実験ノート)の `run_id` と照合 |
| `feedback/` | 管理先ごとの `state-<チャンネルID>.json` と `worktree-<チャンネルID>/` に修正案と作業コピーを保存。旧版で確認中の案は元の管理先に限り `state.json` と `worktree/` で続行。保存済みのブランチは `repository.git/` に残す |
| `usage.jsonl` | モデル実行の種類・時間・トークン・失敗区分。回答 ID で [Slack の返信記録](database.md#返信と実行記録) と照合 |
| `bot.log`、`guard.log` | 接続・復旧などの運用記録、承認が必要なコマンドの記録 |

## 実行と配信の境界

監視では[未処理の行](database.md#スレッドと管理設定)から実験やカードの状態と再送時刻を確認する。承認や配信では最新の記録と権限を確認する。実験の終了は終了記録、モデルの応答は実行記録、Slack への到着は投稿の受領記録で確かめる。人の評価は別に扱う。

1. **実行中に停止**　起動時に未完了の会話を確認する。通常の会話は一度だけ再開を試みる。承認済み操作の途中なら状況を知らせる。実験は既存の出力フォルダを照合する。
2. **回答の作成後に停止**　通常の返信と実験報告は `threads.sqlite3` の対象スレッド、定期配信は[予定の実行履歴](database.md#定期実行と週報)から本文を取り出す。
3. **投稿の結果が不明**　Bot 自身が送った投稿と照合用の ID を調べる。確認済みの部分を除いて配信を続ける。承認カードや送信途中の添付は自動再送の対象外。[トラブル時の手順](operations.md#ボタンを押しても反応がないとき)
4. **操作後にカードの表示だけが失敗**　定期実行と Notion は操作結果を、モデル変更は選択内容と操作した管理者を `threads.sqlite3` に保存する。同じボタンが押されたら権限を確かめ、元のカードの表示だけを更新する。

## モデルの利用量

[usage.py](../src/usage.py) は実行ごとに試行回数、時間切れ、失敗区分、入力・出力・キャッシュを記録する。実行時間には再試行を含め、待ち行列と最終回答の配信にかかった時間は除く。[集計の見方](operations.md#実行と評価を振り返る)

- Claude Code は最終イベントの `usage` を使い、キャッシュ作成分は入力、読み取り分はキャッシュに数える。[計測の仕様](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#tracking-cache-performance)
- Codex は [turn.completed](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L116-L126) の累積値から、同じセッションの前回値を引く。入力からキャッシュ読み取り分を除き、推論分は出力に含める。再開時の基準値や必要な内訳が欠けていれば、合計を未取得として扱う。
