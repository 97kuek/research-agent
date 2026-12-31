# データベース設計

[ドキュメント一覧](README.md) · [SQLite 以外の保存先](architecture.md#sqlite-以外の保存先)

実験ノートは研究フォルダごとに置く。Bot 全体で使う記録は `runtime/` に分けて保存する。メモリーの本文は Markdown で管理し、適用範囲や承認などの管理情報に SQLite を使う。

| 調べたいこと | 保存先 | テーブル・形式 |
|---|---|---|
| どの条件で何を測ったか | 各研究フォルダの `EXPERIMENTS.sqlite3` | `experiments`、`metrics` |
| どこまで会話・実行・配信が進んだか、どの設定を引き継ぐか | `runtime/threads.sqlite3` | [`threads`](#スレッドと管理設定) |
| 予定のどの回が実行・配信されたか | `runtime/jobs.sqlite3` | `jobs`、`runs`、`weekly_defaults`、`deleted_weekly` |
| どの指示が有効で、誰が承認したか | `runtime/improvements.sqlite3` | `improvements` |
| どの実行の回答が届いたか | `runtime/ratings.sqlite3` | `replies` |
| 個人の記録と研究室の共有事項を誰がどこで使えるか | `runtime/memory/index.sqlite3` | [`documents`、`exclusions`](#メモリー) |
| 誰がどのチャンネルでどの保存先を使えるか | `runtime/notion/bindings.sqlite3` | `accounts`、`bindings`、`used_targets`、`read_only` |

Slack の投稿時刻は識別子として文字列のまま扱う。実験と予定の時刻は Unix 秒の実数、改善案の時刻は Unix 秒の整数で保存する。主キー以外で `NULL` を許す列に `?` を付けた。各ファイルの `run_id` は独立しており、実験と定期実行を結合するキーには使えない。

## スレッドと管理設定

[`threads` テーブル](../src/thread_store.py)はキーごとに1行を持つ。主キー `key` は文字列、`data` は JSON オブジェクトを格納した文字列、`pending` は監視や復旧の対象を示す整数（0 または 1）。DB の版は `PRAGMA user_version = 1`。

| キー | 主な内容 |
| --- | --- |
| `チャンネルID:親投稿のts` | 会話の引き継ぎ、返信設定、承認カード、未完了の依頼、配信待ち、実験の進み具合 |
| `チャンネルID:setup`、`_onboarding` | 研究フォルダの準備状況、招待時に決めた管理先と案内の記録 |
| `_channel_models`、`_weekly_inviters` | チャンネル別の既定モデル、変更案、確認待ちの間だけ保持する依頼元と通知文、週報の登録者と作業場の照合情報 |
| `_research_review:チャンネルID` | 棚卸しで確認した範囲と相談中の内容 |
| `_memory_review:対象のハッシュ` | 本人と適用範囲ごとに前回確認した項目 ID と版のハッシュ。個人の本文は含まない |

常駐中は一つの接続を順番に使い、別プロセスでは接続を分ける。[`threadstate.edit`](../src/threadstate.py) は読み出し前に `BEGIN IMMEDIATE` で書き込み権を確保し、対象の行と監視の要否を一緒に更新する。起動時は中断した依頼の取り出しと削除を一度に確定する。[旧 JSON の移行と復旧](operations.md#スレッドの移行と復旧)

二つの部分索引で読み出す範囲を分ける。`pending_threads` は処理中の依頼、配信待ち、実験カード、監視が必要な実験のある行（`pending = 1`）が対象。`experiments` は `data` に実験記録を持つ行が対象で、週報や実験ノートとの照合に使う配信済みの実験も含む。

## 実験ノート

**Slack の親投稿から実験を特定し、測定値から元ログの行まで戻れる。** 1スレッドに1実験、1実験に複数の測定値を記録する。考察や次の実験案は Slack に残す。

| テーブル | 主キー | ほかの列 |
|---|---|---|
| `experiments` | `thread_key` | `run_id`、`permalink`?、`title`、`command`、`script_sha256`、`gpu_index`、`gpu_uuid`?、`started_at`、`ended_at`?、`status`、`exit_code`?、`output_log`、`returncode_path`、`output_sha256`?、`invalid_metrics`? |
| `metrics` | `thread_key`、`line_no` | `name`、`value`、`unit`、`raw_line` |

- `thread_key` はチャンネル ID と親投稿の時刻を `:` で結んだ値。`metrics.thread_key` は `experiments.thread_key` を参照する外部キー。`run_id` は一意で、実験の出力フォルダ名と一致する。
- `gpu_index` が負なら CPU 実験。GPU を使った場合は機器を識別する `gpu_uuid` も記録する。
- 起動前に `running` を仮記録する。起動を取り消すと `not_started` に変わる。同じカードから再確認できる場合は仮記録を削除する。
- 終了コードが 0 なら `succeeded`、それ以外なら `failed`、取得できなければ `unknown`。失敗した実験にも途中の測定値が入るため、比較時は `status` を確認する。
- `value` は数値、`line_no` は出力ログの行番号。`METRIC` 行の原文を `raw_line` に、読み取れなかった件数を `invalid_metrics` に残す。終了記録と測定値はまとめて確定する。

復旧時には実験ノートと `runtime/experiments/<run_id>/` を一緒に戻す。ログのパス、ハッシュ、測定行を再照合するため、保存場所も保つ。Bot はファイル識別子 `RAEX` とテーブル定義の SQL を検査する。独自の列や索引を追加すると照合に失敗する。

[記録と照合](../src/experiment_records.py) · [起動と復旧](../src/experiments.py) · [測定値を調べる SQL](research-memory.md#実験ノートの使い方)

[実験ノートの再設計案](experiment-notebook-design.md)に、記録の重複と保存方法を比較した結果をまとめた。現行の保存形式は上記のとおり。

## 定期実行と週報

**予定は `jobs` に1件、実行履歴は `runs` に1回ごとに残る。** 現行の予定に対応する回は `jobs.id = runs.job_id` と `revision` の一致で判別する。予定を変更すると版が進み、削除しても履歴は残る。登録者、対象、版を照合し、実行条件と Notion の設定が同じなら、版も配信待ちの回も維持する。この関係はコードで照合する。

| テーブル | 主キー | ほかの列 |
|---|---|---|
| `jobs` | `id` | `revision`、`active`、`owner`、`channel`、`thread`、`task`、`cron`、`timezone`、`lead_minutes`、`model`?、`effort`?、`scope`、`next_at`、`notion` |
| `runs` | `run_id` | `job_id`、`revision`、`due_at`、`started_at`、`ready_at`?、`status`、`result`? |
| `weekly_defaults` | `channel` | 初回登録済みのチャンネルだけを記録 |
| `deleted_weekly` | `channel` | `owner`、`scope`、`revision` |

`jobs.model` と `jobs.effort` の `NULL` は、それぞれ実行時のチャンネルの既定を使う指定。確認カードには現在の値と、どの項目が既定に従うかを表示する。旧版で自動登録したままの週報は、配信中の回がなければ初期化時に両方を `NULL` に戻す。編集した予定は明示指定と区別できないため保存値を保つ。

`next_at` は次の配信予定、`due_at` は各回の配信予定。準備は `lead_minutes` 分前から始める。`scope` で作業場と権限の一致を確かめる。通常の配信先は `thread`。週報は空文字で新しい親投稿を指定する。夜間の棚卸しは固定 ID `rating-review` で、分析時にモデルを選ぶ。

同じ `job_id`、`revision`、`due_at` の組は一意。部分一意索引 `one_pending_run` は、次の4状態にある回を版をまたいで予定ごとに最大1件に制限する。

| `runs.status` | 意味と復旧方法 |
|---|---|
| `running` | 実行の枠を確保した。再起動時は外部への二重書き込みを防ぐため、この回を `interrupted` として終了する。次回以降の予定は残る。 |
| `waiting` | モデルを呼ぶ前の一時障害。再確認時刻まで待つ。次の配信時刻も過ぎたら古い回を `skipped` にし、直近の回を優先する。 |
| `ready` | 配信待ち。`result` に本文や再試行時刻を JSON で保存し、予定時刻以降に配信する。 |
| `sending` | 送信中。再起動時、現行の回で `result.receipt` が JSON の `null` なら未送信、文字列なら Slack の履歴と照合する。どちらも `ready` に戻し、それ以外は `interrupted` にする。 |

通常の配信は `sent`、実行失敗は `failed`、権限変更は `access_changed`、予定変更などによる取り消しは `cancelled`。棚卸しには `reviewed` や `skipped` もある。活動がなく配信を休んだ標準週報も `skipped` で記録する。終了時に `result` を消去する。送信結果が不明な `unconfirmed` のときだけ照合用に保持する。

標準週報の `jobs.task` には集計範囲を短く記録する。手動でも定期でも、実行時に[共通の書式](../.agents/profiles/turns.toml)を読み込む。旧版で保存した長い依頼文は、全文のハッシュが旧標準2版のどちらかと一致するときだけ短い標準文として読み取る。個別に編集した依頼は全文を使う。

週報を削除しても `weekly_defaults` は残り、自動登録を防ぐ。`deleted_weekly` で本人と作業場を照合して手動集計を許し、再登録の承認時に版も照合してこの行を削除する。旧版で削除済みの週報には本人を確認する記録がない。

<details>
<summary>確認例　有効な予定と、現在の設定で最後に実行を受け付けた回を調べる</summary>

`jobs.sqlite3` を読み取り専用で開いて実行する。まだ一度も動いていない予定や、変更後の初回を待っている予定も一覧に残る。その場合は右側の実行情報が空欄になる。

```sql
SELECT j.id, j.revision, datetime(j.next_at, 'unixepoch') AS next_utc,
       datetime(r.due_at, 'unixepoch') AS due_utc, r.status
FROM jobs AS j
LEFT JOIN runs AS r ON r.run_id = (
    SELECT run_id FROM runs
    WHERE job_id = j.id AND revision = j.revision
    ORDER BY due_at DESC LIMIT 1
)
WHERE j.active = 1
ORDER BY j.next_at, j.id;
```

</details>

[予定と実行履歴](../src/jobs.py) · [実行と配信](../src/scheduler.py) · [週報](../src/weekly_report.py) · [承認時の照合](../src/controls.py)

## 改善案と承認履歴

`improvements` は1提案につき1行。主キーは `id`。管理チャンネル `admin` と投稿時刻 `message_ts` の組は一意で、ボタンを押したときは提案 ID も照合する。

| 用途 | 主キー以外の列 |
|---|---|
| 提案と送信先 | `admin`、`source`、`requester`?、`reason`、`instruction`、`message_ts`?、`created`? |
| 審査と取り消し | `state`、`reviewer`?、`reviewed`?、`undone_by`?、`undone`? |
| 変更元の指示 | `target_id`?、`target_scope`?、`previous`? |

- 返信への指示は `pending` で始まる。承認後は提案元だけに適用する `source`、または全体に適用する `all` が有効。却下は `reject`、重複は `duplicate`。
- 変更と削除は別の行を作る。`target_id` で旧行の `id` をたどり、適用範囲と旧文を照合する。承認時に旧行を `superseded`、削除案なら新しい行を `deleted` にする。取り消すと新しい行が `undo` になり、変更元があれば元の指示に戻る。対象を失った未承認案は `stale` になる。
- コード修正は `proposed` から `code` になると差分作成を依頼済み。作業場の準備に失敗すると `proposed` に戻す。コードの反映状況は Git で確認する。

夜間に管理者への提案が可能な場合、同じ研究・管理先の `pending` と `proposed` から、投稿済みの直近12件を比較する。同じ案の再依頼時と夜間の照合時には、Slack で削除が確認できた未承認のカードを `stale` にする。照会中に承認された案と、削除を確認できない案は維持する。モデルには提案の種類、操作、内容、理由だけを渡す。

送信前に行を予約し、Slack 投稿を確認して `message_ts` を埋める。次の提案時に、未確定のまま5分を超えた予約を削除する。承認済みの指示や取り消し履歴は保持する。

[提案の登録と状態変更](../src/improvements.py) · [コード修正](../src/feedback.py)

## 返信と実行記録

| テーブル | 主キー | ほかの列 |
|---|---|---|
| `replies` | `channel`、`message_ts` | `thread_ts`?、`reply_id`? |

回答の最後の投稿を `replies` に登録する。確認カードだけを投稿した場合は、最初のカードに対応付ける。カードを修正すると対応を最新版に替え、本文も届いた場合は本文を優先する。`reply_id` は実行ログの同名の ID に対応する。旧記録に欠ける ID は空欄のままにする。登録失敗時も、すでに届いた返信を再送しない。

実験の報告見込みには、`threads` の測定終了時刻と `replies.message_ts` の差を使う。`usage.jsonl` と `reply_id` で照合し、分析に成功して投稿先が一意に分かる報告だけを対象にする。開始時の予告はモデルを呼ばず、利用回数にも加えない。

既存の記録をそのまま使えるよう、ファイル名は `ratings.sqlite3` を維持する。作成・参照するのは `replies` だけ。旧版の `ratings` は集計対象から外し、保存内容を維持する。

[返信の登録と照合](../src/reply_records.py) · [利用状況の集計](../src/usage_report.py)

## メモリー

[`runtime/memory/` の保存処理](../src/memory_markdown.py)は、本文を個人別と研究室用の [Markdown](memory-design.md#保存先と直接編集) に分ける。管理情報は同じ保護範囲にある `index.sqlite3` に保存する。

| テーブル | 主キー | ほかの列 |
| --- | --- | --- |
| `documents` | `team`、`owner` | `items` に並び順どおりの項目情報、`previous`? と `staged`? に更新前後のファイルのハッシュ。研究室用は `owner` が空文字 |
| `exclusions` | `team`、`channel` | `posts` に再検索から除く投稿 ID の配列。旧版でチャンネルを特定できないときは `channel` が `*` |

- **個人の記録**　項目ごとに ID、版、見出し、本文のハッシュ、適用範囲、出典、更新時刻、期限を持つ。`use` は毎回の返答に使う `style` と必要時に読む `context`、`basis` は本人の発言 `stated` と推測 `inferred` を区別する。`targets` が空なら同じワークスペース内で本人に共通。限定するときはチャンネル ID と作業場・権限の対応を持つ。期限は Unix 秒の整数で、0 は無期限。
- **共有事項**　依頼元、承認者、共有先のチャンネル ID と作業場・権限の対応も記録する。確認待ちの `pending` には申請者を示す `requested_by` と、変更する場合は元の ID と版を記録する。管理者が変更しても元の所有者は維持する。承認までは元の内容が有効。共有先だけを減らすと直ちに版が進み、変更前の申請は失効する。
- **配信待ち**　参照した項目の ID と版を通常の返信や実験報告では `threads.data` に、定期実行では `runs.result` に記録する。配信用の回答本文や投稿済みの Slack メッセージはメモリーと別に扱う。

**書き込みの中断**　保存先をロックし、変更のある本文を `.MEMORY.next` に書き、索引を確定してから本文を置き換える。途中で停止したら読み出し前にハッシュを照合し、未反映のファイルだけを切り替える。手作業で本文を変更した場合は、次の読み出し時に版を進める。

**旧版からの移行**　初回起動時に[旧版を読み取り](../src/memory_migration.py)、呼び名と返信の好みを本人が伝えた `style` として引き継ぐ。適用範囲を保ち、移行先を読み直して項目と除外 ID を照合してから原本を退避する。

| `runtime/memory/` 内の移行元 | 退避先 | 必要なもの |
| --- | --- | --- |
| 単一の `MEMORY.md` | `MEMORY.md.bak` | 元の Markdown と文中の管理情報 |
| 暗号化した `memory.sqlite3` | `memory.sqlite3.bak` | 元の鍵（`~/.local/share/research-agent/memory-keys/`）。新規導入時は鍵を作らない |

**サーバー移行と復旧**　Bot を止め、`runtime/memory/` を索引、本文、退避ファイルごと同じ時点の状態でコピーする。ディレクトリは `0700`、ファイルは `0600` で、所有者は Bot の Linux ユーザーにする。旧版の退避ファイルに移行後の更新は含まれない。暗号化 DB が現役なら、元のサーバーで形式を移行してからコピーする。

## Notion の接続先

| テーブル | 主キー | ほかの列 |
|---|---|---|
| `accounts` | `owner` | `fingerprint`、`version` |
| `bindings` | `owner`、`channel`、`source_id` | `key`、`name`、`writable`、`kind` |
| `used_targets` | `key` | 対話でページを閲覧・追加・更新した保存先。対応する `bindings` の削除時に一緒に消える |
| `read_only` | `owner`、`channel`、`source_id` | 以前から閲覧のみに制限した接続先を記録 |

接続の変更は `fingerprint` で検出し、`version` で同じ接続か確認する。トークン本体は設定から読む。`bindings.key` は一意で、`kind` は `database` または `page`。予定の `jobs.notion` は連携なしなら空文字、連携する場合は `read:<key>` または `add:<key>`。Bot が本人、チャンネル、操作権限も照合する。

検索候補は毎回 Notion から取得する。本人とチャンネルに対応するキーが `used_targets` にあれば、候補に `used_before: true` を付ける。導入前の記録では検索と利用を区別できないため、導入後の利用分から印を付ける。

トークン変更・削除時は `accounts` の旧行を削除し、外部キー `bindings.owner` の `ON DELETE CASCADE` で本人の全チャンネルの接続先を消す。閲覧制限だけは `read_only` に移し、次の検索で復元する。旧キーを使う予定は接続先を再設定する。復旧時はディレクトリを `0700`、ファイルを `0600` に保つ。

[接続先と権限](../src/notion_auth.py) · [操作の照合](../src/notion.py)
