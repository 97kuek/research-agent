# research-agent 技術仕様

## システムの境界

research-agent は Linux サーバーで動く Slack 用の研究アシスタント。Slack のスレッドを会話の単位、チャンネルに割り当てたディレクトリ（作業場）を研究ファイルの単位として扱う。

```mermaid
flowchart LR
    user["利用者"] <-->|"依頼・承認・結果"| slack["Slack"]
    slack <-->|"イベント・返信"| assistant["research-agent"]
    assistant <-->|"指示・実行結果"| cli["Claude Code / Codex Exec"]
    cli <-->|"資料・成果物"| workspace["チャンネルの作業場"]
```

Slack からのイベントは Socket Mode で受信する。アシスタントは実行する CLI と権限を選び、必要な投稿・添付を渡す。モデルの呼び出しとツールの実行は各 CLI が担う。

## 依頼から返信まで

1. **受付** — 許可された利用者のメンション、または会話中のスレッドへの返信で始まる。依頼に 👀 を付け、同じスレッドの依頼は順番に処理する。
2. **実行** — チャンネルの設定に従って作業場で CLI を起動する。添付や必要な会話履歴を加え、進捗と承認待ちの操作をスレッドに表示する。
3. **返信** — 本文と、スレッド専用の `outbox/<親投稿のts>/` にある成果物を投稿する。送信したファイルは `sent/` に移し、成功した依頼に ✅ を付ける。返信の末尾には所要時間、モデル、推論の強さ（effort）、取得できたトークン使用量が表示される。

**長時間の実験**はバックグラウンドで動く。アシスタントが終了コードを記録し、元のスレッドで結果と図を報告する。作業役がまとめた材料を、ツールを使わない報告役の Opus が文章にする。利用者が実験を停止した場合は、停止を記録して終了する。

## モデルと会話の引き継ぎ

| 利用場面 | 選択と引き継ぎ |
|---|---|
| 新しい依頼 | 既定は Claude の Opus、GPT を指定すると Codex の Sol。どちらも effort は `high`。チャンネル設定で変更できる。 |
| 同じスレッドで追加質問 | Claude と Codex は個別のセッションを持つ。実行先を切り替えた場合は、その実行先が前回応答した後の会話を補う。作業場は両者で共有する。 |
| モデルの更新 | Claude の系列名は CLI が解決する。Codex は起動時と以後1時間ごとに利用可能なモデルを調べ、`family` が同じ新しい版を次の依頼から使う。取得できないときは直近の一覧、初回は設定の基準 ID を使う。 |
| 版の固定 | Claude は版付き ID を指定する。Codex は対象項目の `family` を外して ID を指定する。[モデル設定](config/models.toml) |

### プロンプトの編集場所

| 変えたい内容 | ファイル |
|---|---|
| 全チャンネル共通の役割と口調 | [assistant.md](prompts/assistant.md) |
| 研究チャンネル固有の進め方 | [research/instructions.md](profiles/research/instructions.md) |
| 進捗・添付・スレッドの引き継ぎ | [workflow.toml](prompts/workflow.toml) |
| 実験の開始・結果確認・報告役への依頼 | [experiments.toml](prompts/experiments.toml) |
| 操作を保留・承認・却下したときの指示 | [approvals.toml](prompts/approvals.toml) |

共通の指示とプロファイルの指示を先に置き、好み・出力先・今回の依頼など、変化する情報を後ろに置く。これにより固定部分をプロンプトキャッシュで再利用しやすくする。ツール定義を含む最終的なリクエストは各 CLI が組み立てる。

## 設定と権限

| 管理者が決めること | 設定場所 |
|---|---|
| Slack の接続情報・利用者の member ID | サーバーの `config/.env`。[設定例](config/.env.example) |
| チャンネルごとの作業場・プロファイル・既定モデル | `config/channels.toml`。別の場所は `AGENT_CHANNELS_FILE` で指定する。[チャンネル設定例](config/channels.example.toml) |
| 運用固有の口調・方針 | `AGENT_INSTRUCTIONS_FILE` に共通指示ファイルのパスを指定する。従来の `AGENT_PERSONA_FILE` と `profiles/persona.local.md` も利用できる。 |

- **新しいチャンネル**には専用の作業場と読み取り用の権限を割り当てる。編集や実験実行が必要な場合は、管理者が研究用プロファイルとリポジトリ外の作業場を指定する。
- **操作の承認**はガードの規則に一致した Bash コマンドが対象。利用者は操作の全文を確認し、1件ずつボタンで承認・却下する。表示済みの承認待ちが1件なら、スレッドの返信でも答えられる。
- **承認の効力**は同じスレッド・同じコマンドの1回分で、未使用でも1時間で失効する。ガードは信頼できる利用者の操作ミスを防ぐためのもの。Slack の認証情報はモデル CLI の環境から除く。

## Linux での常駐

1台の Linux で、assistant と実験を同じ一般ユーザーで動かす。Claude Code、Codex、bubblewrap はホストで使い、研究ごとの依存関係は各作業場で管理する。実験の停止には同じホストの `/proc` を使う。

[ユーザーユニット](deploy/research-agent.service) は `~/research-agent` に配置した場合の例。別の場所で使う場合は、コピー先の `WorkingDirectory` と `ExecStart` を実際の絶対パスに合わせる。既存の作業場は移動しない。既に tmux で運用している場合は、実験終了後に古いセッションを止めてから切り替える。

```sh
uv sync --locked --python 3.12
install -Dm644 deploy/research-agent.service ~/.config/systemd/user/research-agent.service
systemctl --user daemon-reload
systemctl --user enable --now research-agent.service
systemctl --user status research-agent.service
tail -n 50 runtime/assistant.log
```

ログアウト中とサーバー起動時にも動かすには、研究室の運用に従い `loginctl show-user "$USER" -p Linger` を確認する。必要なら管理者に `loginctl enable-linger "$USER"` を依頼する。ユーザーサービスが使えない場合は `tmux new-session -d -s research-agent ./run.sh` でも起動できる。

| 操作 | 影響 |
|---|---|
| `systemctl --user reload research-agent` | `run.sh` が Python だけを終了し、10秒後に起動する。処理中のターンは中断される。実験ラッパーでバックグラウンド起動した実験は継続できる。 |
| `systemctl --user restart research-agent` | サービス配下の実験も停止する。`run.sh` の更新時は実験の終了を待って実行する。ユニット変更時は先にコピーと `daemon-reload` をやり直す。 |
| `journalctl --user -u research-agent -n 50` | 起動に失敗してファイルログが作られない場合に確認する。 |

`run.sh` は `flock` で同じ作業ツリーの二重起動を防ぎ、同期済みの `.venv/bin/research-agent` を実行する。CLI は実行ユーザーの `~/.local/bin`、`~/.volta/bin` とサービスの PATH から探す。ログは起動時に10 MiB以上なら圧縮し、3世代まで保存する。移行前の `runtime/bot.log` はそのまま残る。

## データの保存と復旧

| 場所・状況 | 保存するもの・復旧時の動作 |
|---|---|
| サーバーの `runtime/` | セッション、未完了の依頼、承認、実験の監視状態、添付、ログ。好みはチャンネルと作業場の組み合わせごとに保存する。 |
| チャンネルの作業場 | 研究資料、成果物、実験台帳 `EXPERIMENTS.md`。作業場のパスを変えると既存 CLI セッションの再開に影響する。 |
| ターンの途中で再起動 | 元のスレッドに知らせて1回だけ再開する。中断したコマンドは再実行され得る。起動時には直近24時間の Slack 履歴から未応答の依頼も確認する。 |
| Slack の接続障害 | 接続エラーが5分間に6回続くとプロセスが終了し、`run.sh` が10秒後に起動し直す。接続と実行のログは `runtime/assistant.log` で確認できる。 |

履歴の復旧対象は直近7日間に作られた親投稿と、そのスレッドの直近24時間の依頼。チャンネル・履歴・返信はページをまたいで取得する。返信を新しい順に調べ、assistant 自身の直近の返信で探索を終える。重複受信はチャンネルと投稿時刻で24時間抑止する。

Slack Web API の 429 には `Retry-After` が10秒以内なら1回だけ再試行する。待ち時間が欠けている場合や数値でない場合は1秒とする。認証付きの添付取得は `https://files.slack.com/` に限定し、転送先には認証ヘッダーを渡さない。

実験の報告は、本文とフッターを `runtime/experiments.json` に保存してから投稿する。本文の投稿成功後に通知済みとし、保存した本文を消す。失敗時は次の監視で保存済みの本文から再送する。作成途中で再起動した場合は監視側だけで報告を再開する。台帳は実験ごとの識別子で二重追記を防ぐ。Slack への投稿とローカル保存は別の操作なので、送信途中の切断や投稿直後の強制終了では投稿が重複し得る。

パッケージの配置や依存関係を更新したら、本番の作業ツリーで **`uv sync --locked` を実行してから再起動**する。チャンネル設定と Markdown の指示本文は依頼ごとに読み込む。プロンプトの TOML を変更した場合は再起動する。

## コードの構成

実装は `src/` にある。依存は外側から内側へ向かう。

| 層 | 責務 |
|---|---|
| `domain/` | モデル選択、承認の有効条件、セッションの引き継ぎなどの規則を決める。 |
| `application/` | 依頼と実験報告を進める順序、外部に依頼する操作を定義する。 |
| `slack/`・`cli/` | Slack の投稿・添付と、Claude Code・Codex の起動・進捗・フックをそれぞれ扱う。 |
| `storage/`・`settings/` | 状態をファイルに保存し、プロファイルと設定を読み込む。 |
| `entrypoints/` | Slack イベントを受け取り、各層の実装を組み合わせる。 |

Claude と Codex の実行結果は `ModelResult` で受け取り、セッションが消失したときだけ `SessionNotFound` を受けて新規セッションで1回試す。両 CLI の Bash フックは同じガードを使い、承認の消費または承認待ちへの登録を1回のファイルロックで行う。

たとえば承認期限の変更は `domain/`、承認ボタンの表示変更は `slack/` が担当する。依存の向きは[アーキテクチャテスト](tests/test_architecture.py)で検査する。
