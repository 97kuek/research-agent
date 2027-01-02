# データベース設計

**実験の測定値は各研究フォルダに、Bot の処理状況は `runtime/` に保存する。** メモリーの本文は Markdown、版と適用範囲は SQLite で管理する。

| 調べたいこと | ファイル | 照合に使う情報 |
| --- | --- | --- |
| [実験の条件と測定値](#実験ノート) | 研究フォルダの `EXPERIMENTS.sqlite3` | 親投稿、ログ行番号 |
| [会話・実験の進み具合](#スレッドと管理設定) | `runtime/threads.sqlite3` | スレッド、処理待ちの有無 |
| [届いた回答と利用量](#返信と実行記録) | `runtime/ratings.sqlite3` | 投稿時刻、回答 ID |
| [予定と配信履歴](#定期実行と週報) | `runtime/jobs.sqlite3` | 予定 ID、版、配信予定時刻 |
| [適用中の指示と承認者](#改善案と承認履歴) | `runtime/improvements.sqlite3` | 提案 ID、管理先の投稿 |
| [個人の記録と共有事項](#メモリー) | `runtime/memory/index.sqlite3` | ワークスペース、本人、項目の版 |
| [Notion の権限](#notion-の接続先) | `runtime/notion/bindings.sqlite3` | 本人、チャンネル、保存先 |

- Slack の投稿時刻は **文字列** のまま照合する。実験・予定の時刻は Unix 秒の実数、改善案は整数。
- 列名の `?` は空欄（`NULL`）になり得る列。実験と定期実行の `run_id` はそれぞれの DB 内で使う。
- [SQLite 以外の保存先](architecture.md#sqlite-以外の保存先) · [復旧手順](operations.md#終了報告が届かないとき)

## 実験ノート

**親投稿 → 実験 → 測定値 → 元ログ** の順でたどる。

1. `チャンネルID:親投稿のts` を `experiments.thread_key` で検索する。成功例の比較には `status = 'succeeded'` を使う。失敗時も途中の値が残る。
2. 同じ `thread_key` で `metrics` を引く。各行に名前 `name`、数値 `value`、単位 `unit`、原文 `raw_line` がある。
3. `runtime/experiments/<run_id>/output.log` の `line_no` 行目で `METRIC` の原文を確認する。

[測定値を調べる SQL](research-memory.md#実験ノートの使い方) · [記録と照合](../src/experiment_records.py) · [起動と復旧](../src/experiments.py)

| テーブルと用途 | 列 |
| --- | --- |
| `experiments` の識別 | 主キー `thread_key`、一意の `run_id`、`permalink`?、`title` |
| 実行条件 | `command`、`script_sha256`、`gpu_index`（負なら CPU）、`gpu_uuid`? |
| 終了記録 | `started_at`、`ended_at`?、`status`、`exit_code`? |
| ログの照合 | `output_log`、`returncode_path`、`output_sha256`?、`invalid_metrics`?（読めなかった測定行数） |
| `metrics` の識別 | 主キーは外部キー `thread_key` と `line_no` の組 |

- **開始**　起動前に `running` を仮記録。取消時は `not_started`、同じカードで再確認できる場合は仮記録を削除する。
- **終了**　終了コードが0なら `succeeded`、ほかは `failed`、不明なら `unknown`。測定値と一緒に確定する。
- **復旧**　実験ノートと出力フォルダを元の場所に一緒に戻す。Bot はパス・ハッシュ・測定行・ファイル識別子 `RAEX`・テーブル定義を照合する。独自の列や索引は別 DB に置く。

### 測定値の照合と保存形式

比較・作図・夜間集計には、正常終了し、元ログと全行を照合できた値を使う。親投稿とログの行番号から出典をたどれる。

- 過去の測定値を続けて読むときは、依頼ごとに初回に全行を照合する。次のページからも閲覧権限、終了記録、ノートとログの内容を確認し、同じ内容なら必要な行だけを解析する。
- ノートが16 MiBを超える場合や SQLite の読み取り内容を一括で取得できない環境では、対象の実験を毎回全行照合する。夜間の保存直前にも全行を照合する。

| 状態 | 扱い |
| --- | --- |
| ログが欠落 | 保存値の照会時は欠落を伝え、復元後に再照合 |
| ログと値が違う、読み取りエラー、終了が未確定 | 相違点や未確認の範囲を示し、比較を保留 |
| 途中停止 | 途中の値は原因調査に使用 |

<details>
<summary>SQLite とログからの再集計を比べた結果</summary>

架空の100実験に各1,000行を記録。全案で正答率1万行が一致した。追加容量は共通のログ4,734,950バイトを除いたファイルの合計。

| 保存方法 | 追加のバイト数 | 1万行の取得 | 確定時の測定行の原文 |
| --- | ---: | ---: | --- |
| 現行の SQLite | 14,581,760 | 9.03 ms | 残る |
| **測定表のみ WITHOUT ROWID** | **11,182,080** | **7.43 ms** | **残る** |
| 原文の列を省く | 9,732,096 | 8.06 ms | ログに依存 |
| 上の二つを併用 | 5,775,360 | 6.81 ms | ログに依存 |
| 実験ごとの条件を JSON に保存し、ログから読み直す | 42,300 | 256.36 ms | ログに依存 |

- [WITHOUT ROWID](https://sqlite.org/withoutrowid.html) は `thread_key` と `line_no` を行の識別に使い、主キーの索引との重複を減らす。
- JSON 案ではログを失うと値も失う。途中停止の復旧や重複防止も別途必要になる。[起動処理](../src/experiment_runner.py)が出力フォルダを新規作成するため、起動前の記録には別の保存先が要る。
- SQLite 3.53.1、4,096バイトページ。10行に1行が `accuracy`（%）、残りは `loss`（単位1）。親投稿・行番号順で取得し、予備実行後5回の中央値を示した。JSON 案だけログ解析とハッシュ照合の時間を含む。

測定表だけを `WITHOUT ROWID` にすると約23%小さくなった。現在は元の形式を使う。試作では一時 DB の往復変換後に2表の全列が一致し、両形式で12件のテストが通った。稼働中の切り替えと障害復旧は未検証。

移行する場合は新旧の版と定義を識別し、実験と配信が終わってから作業場をロックする。ノート・ログ・実行状態を一緒に保全し、一時 DB の全列・整合性・元ログとの一致を確認してから切り替える。復旧時も新規記録を含む全件を検査する。

</details>

## スレッドと管理設定

[`threads`](../src/thread_store.py) は主キー `key`（文字列）ごとに、`data`（JSON 文字列）と `pending`（監視対象なら1、ほかは0）を保存する。DB の版は `PRAGMA user_version = 2`。

同じ DB の `sessions` もスレッドの `key` が主キー。行があれば自動返信の登録済み。`data` に各 CLI の再開 ID と作業場・権限を保存する。旧版の空の登録はそのまま残し、権限を確認できる履歴だけを再開する。

| `key` | `data` の内容 |
| --- | --- |
| `チャンネルID:親投稿のts` | 会話、回答待ちの研究方針の相談、返信設定、承認カード、未完了の依頼、配信待ち、実験の進捗 |
| `チャンネルID:setup`、`_onboarding` | 研究フォルダの準備、管理先、初回案内 |
| `_channel_models` | 既定モデルと変更案。承認時に変更前のモデル ID まで照合。確認中だけ依頼元と通知文も保持 |
| `_weekly_inviters` | 予定 DB の障害中に招待者と作業場を退避。復旧時に `weekly` へ移す |
| `_research_review:チャンネルID` | 棚卸しの対象期間、相談中の内容、研究の教訓の変更履歴 |
| `_nightly_rules:管理チャンネルID` | 自動で追加した共通の指針と変更履歴 |
| `_memory_review:対象のハッシュ` | 本人・適用範囲ごとに確認した項目 ID と版のハッシュ |

- **監視**　`pending_threads` は処理中の依頼、配信待ち、有効な開始カード、追跡中の実験が対象。GPU の予約確認はこの中の起動中・実行中だけを調べる。完了した実験も `experiments` から参照できる。
- **更新**　常駐中は1接続を順に使い、別プロセスは別接続を使う。[`threadstate.edit`](../src/threadstate.py) が読み出し前に `BEGIN IMMEDIATE` で書き込み権を取り、内容と監視の要否を一緒に更新する。
- **起動**　取消済みカードなどで残った監視フラグを解除する。中断した依頼の取り出しと削除は一括で確定する。[旧 JSON からの移行と復旧](operations.md#スレッドの移行と復旧)

## 返信と実行記録

**Slack の投稿から利用量を引く**　`replies` の主キーは `channel` と `message_ts`。親投稿を `thread_ts`? で、`usage.jsonl` の実行を `reply_id`? でたどる。

- 分割回答は最後の投稿、カードだけなら最初のカードを登録する。カード修正時は最新版に更新し、本文も届いた場合は本文を優先する。
- `usage.jsonl` の `task` に実行の種類を保存する。従来の真偽値のログも集計できる。
- `guide_reads` は、再試行を含めて `read_research_guide` が扱った資料の一覧。`skill`、相対名 `file`、原本の版 `version`（SHA-256 の先頭16桁）、成否 `success` を残す。失敗時の版と、確認できなかった名前は `null`。本文や検索語は含めない。
- `prompt_versions` は使った固定指示の版（SHA-256 の先頭16桁）。Markdown はファイル単位、`turns.toml` は値を差し込む前の項目単位。`approved` は適用順に並べた承認済みの変更 ID から、`nightly` は自動の指針から作る。
- `sources` は今回の実験資料（`experiment_notes`）、過去の実験の検索・参照（`experiment_history`）、共有事項（`shared_memory`）、本人の記録（`personal_memory`）、返信の好み（`reply_style`）のうち使った種類。検索結果が0件でも検索は記録する。研究の棚卸しは `review` と対象の `channel` で探せる。本文は記録せず、導入前の参照状況は不明とする。
- `read_reply_usage` で同じスレッドの返信ごとに確認できる。空の一覧は今回の取得記録が0件、項目がない旧記録は不明。直接開いたファイルや以前に取得した内容の再利用は集計の対象外。
- `read_experiment_timings` は同じ依頼者・研究の直近6件の測定時間を返す。分析成功と投稿を照合できた場合は、開始から `replies.message_ts` までの合計秒数とモデル・エフォートも返す。提案時の見積もりと案内文は開始カードに保存する。
- 旧版の `ratings` は保存のみ。回答 ID が欠けた行は空欄のまま扱い、登録失敗時も届いた返信の再送を防ぐ。

[投稿の登録](../src/reply_records.py) · [利用量の集計](../src/usage_report.py)

## 定期実行と週報

**予定は `jobs` に1件、各回は `runs` に1行。** 現行の設定で動いた回は `jobs.id = runs.job_id` と `revision` の一致で判別する。予定を変更すると版が進み、削除しても履歴は残る。登録者・対象・版を照合し、実行条件と Notion 設定が同じなら版と配信待ちの回を保つ。

<details>
<summary>SQL で有効な予定と、現行の設定で動いた直近の回を調べる</summary>

`jobs.sqlite3` を読み取り専用で開く。初回を待つ予定は `due_utc` と `status` が空欄になる。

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

| テーブルと用途 | 列 |
| --- | --- |
| `jobs` の識別 | 主キー `id`、`revision`、`active`、`owner`、`scope`（作業場と権限） |
| 配信先・内容 | `channel`、`thread`（空文字なら週報の親投稿）、`task`、`notion` |
| 時刻 | `cron`、`timezone`、`next_at`（次回配信）、`lead_minutes`（何分前に準備するか） |
| モデル | `model`?、`effort`?。空欄なら実行時のチャンネルの既定。棚卸しは固定 ID `rating-review` で分析時に選ぶ |
| `runs` の識別 | 主キー `run_id`。`job_id`、`revision`、`due_at`（配信予定）の組も一意。索引 `latest_run(job_id, started_at)` で直近の実行を取得 |
| 実行・配信 | `started_at`、`ready_at`?、`status`、`result`?（本文や再試行時刻の JSON） |

### 実行状態

部分一意索引 `one_pending_run` は、版をまたいでも次の4状態の回を予定ごとに1件に絞る。

| `runs.status` | 復旧時の動き |
| --- | --- |
| `waiting` | モデルを呼ぶ前の一時障害。再確認時刻まで待ち、次の配信時刻を過ぎたら古い回を `skipped` にする。 |
| `running` | 実行枠を確保済み。再起動時は二重書き込みを防ぐためその回を `interrupted` で終える。 |
| `ready` | 本文を保存済み。予定時刻以降に配信する。 |
| `sending` | 現行の回で `result.receipt` が JSON の `null`（未送信）か文字列（Slack と照合）なら `ready` に戻す。ほかは `interrupted`。 |

終わった回は `result` を消去する。送信結果が不明な `unconfirmed` だけは照合用に残す。

- 配信済み `sent`、実行失敗 `failed`、権限変更 `access_changed`、取消 `cancelled`。
- 棚卸しの完了は `reviewed`。見送った棚卸しや活動のない週の標準週報は `skipped`。

### 週報の登録と削除

- `weekly` はチャンネルごとに招待者と作業場（`owner`、`scope`）、初回登録の有無（`registered`）、削除時の版（`deleted_revision`）を保存する。
- 各研究は最初の招待者と作業場を照合して手動の集計を開く。管理先では削除済みの版を再登録時に照合する。
- 旧 `weekly_defaults`、`deleted_weekly` は起動時に統合する。本人の記録がない旧版の週報も自動で復活させない。
- 起動時に組み込みの週報を管理先の1件にまとめる。旧版の配信待ち本文は取り消し、各研究の招待者、過去の実行履歴、手動で登録した予定を保つ。
- 管理者交代時は週報と登録者の記録を同時に更新する。変更前の確認カードと配信待ちの本文は無効にする。
- 管理先の配信時刻、停止・削除は引き継ぐ。全体の集計はモデルや外部連携を使わず、数値とモデル名を直接投稿する。

[予定・履歴](../src/jobs.py) · [実行と配信](../src/scheduler.py) · [週報](../src/weekly_report.py) · [承認](../src/controls.py)

## 改善案と承認履歴

`improvements` は提案ごとに1行。ボタン操作時は主キー `id` と、一意な `admin`・`message_ts` の組を照合する。

| 用途 | 主キー以外の列 |
| --- | --- |
| 提案 | `admin`、`source`、`requester`?、`reason`、`instruction`、`message_ts`?、`created`? |
| 審査・取消 | `state`、`reviewer`?、`reviewed`?、`undone_by`?、`undone`? |
| 変更元 | `target_id`?、`target_scope`?、`previous`? |

- **指示**　`pending` から提案元だけの `source`、全体の `all`、却下 `reject`、重複 `duplicate` に移る。
- **変更・削除**　新しい行の `target_id` から旧文と範囲を照合する。承認後、旧行を `superseded` にし、削除なら新行を `deleted` にする。`undo` で元の指示を戻す。対象を失った案は `stale`。
- **コード**　`proposed` は確認待ち、`code` は差分作成を依頼済み。準備に失敗したら `proposed` に戻す。反映は Git で確認する。
- **本番更新**　`runtime/feedback/state*.json` に承認先、差分、承認者と CI が通ったコミットを記録。マージ後は `runtime/feedback/deployment.json` で版と通知先を次の Bot に渡し、元のカードの更新後に消す。
- **投稿**　送信前に行を予約し、成功時に `message_ts` を記録。次の提案時に未確定のまま5分を過ぎた予約を削除する。
- **重複の確認**　夜間は同じ研究・管理先の投稿済み `pending` と `proposed` の直近12件から種類・操作・内容・理由をモデルに渡す。再依頼時と夜間に、削除を確認できた未承認カードだけを `stale` にする。

[登録・状態変更](../src/improvements.py) · [コード修正](../src/feedback.py)

## メモリー

[個人・研究室の Markdown](memory-design.md#保存先と直接編集) に本文を、`runtime/memory/index.sqlite3` に管理情報を置く。[保存処理](../src/memory_markdown.py)

| テーブル | 主キー | ほかの列 |
| --- | --- | --- |
| `documents` | `team`、`owner`（研究室は空文字） | `items` に順序付きの項目情報、`previous`? と `staged`? に更新前後のハッシュ |
| `nightly_history` | `team`、`owner`（共有は空文字） | `events` に自動更新の履歴と取り消しに必要な旧文・対象・版を保存 |
| `exclusions` | `team`、`channel` | `posts` に再検索から除く投稿 ID の配列。旧版のチャンネル不明分は `*` |

- **項目**　ID・版・見出し・本文のハッシュ・範囲・出典・更新時刻・期限を保存。期限は Unix 秒の整数、0 は無期限。
- **個人**　`use` は話し方 `style` と背景 `context`、`basis` は明言 `stated` と推測 `inferred`。`targets` は空なら本人に共通、限定時はチャンネル ID と作業場・権限の対応。
- **共有**　依頼元・承認者・共有先と権限を記録。`pending` に申請者 `requested_by` と変更元の ID・版を持つ。承認まで旧文が有効で、管理者の変更後も所有者は同じ。共有先だけを減らすと即時に版が進み、旧申請は失効する。
- **配信待ち**　参照した項目 ID と版を通常・実験報告では `threads.data`、定期実行では `runs.result` に残す。投稿済みのメッセージは別に管理する。
- **中断**　ロック中に変更分を `.MEMORY.next` に書き、索引を確定して本文を置換。次の読み出し前にハッシュを照合して未反映分を切り替える。手動編集時は次の読み出しで版が進む。

### 移行と復旧

[初回起動時の移行](../src/memory_migration.py) では、呼び名と返信の好みを本人が明言した `style` として範囲を保って引き継ぐ。移行先の項目と除外 ID を照合してから原本を退避する。

| 移行元 | 必要なもの | 退避先 |
| --- | --- | --- |
| 単一の `MEMORY.md` | 文中の管理情報を含む原本 | `MEMORY.md.bak` |
| 旧 `memory.sqlite3` | 元の鍵（`~/.local/share/research-agent/memory-keys/`） | `memory.sqlite3.bak` |

サーバー移行時は元のサーバーで旧 DB を移行し、Bot を止める。`runtime/memory/` を本文・索引・退避分ごと同じ時点でコピーする。所有者は Bot の Linux ユーザー、ディレクトリは `0700`、ファイルは `0600`。退避分は移行時点の記録。

## Notion の接続先

| テーブル | 主キー | ほかの列 |
| --- | --- | --- |
| `accounts` | `owner` | `fingerprint`、`version` |
| `bindings` | `owner`、`channel`、`source_id` | 一意の `key`、`name`、`writable`、`kind`（`database` または `page`） |
| `used_targets` | `key` | 対話で閲覧・追加・更新した保存先 |
| `read_only` | `owner`、`channel`、`source_id` | 閲覧のみに制限した保存先 |

- **接続**　トークンは設定から読む。変更を `fingerprint` で検出し、同じ接続かを `version` で確認する。
- **検索**　候補は毎回 Notion から取得。本人とチャンネルに対応する `used_targets` のキーがあれば `used_before: true`。利用と検索を区別できる記録から印を付ける。
- **定期実行**　`jobs.notion` は未連携なら空文字、連携時は `read:<key>` または `add:<key>`。本人・チャンネル・権限を照合する。
- **トークン変更・削除**　`accounts` の旧行を消すと、外部キーで本人の全チャンネルの `bindings` と `used_targets` も消える。閲覧制限だけは `read_only` に移し、次の検索で復元する。旧キーの予定は接続先を再設定する。
- **復旧**　ディレクトリ `0700`、ファイル `0600` を保つ。

[接続先と権限](../src/notion_auth.py) · [操作の照合](../src/notion.py)
