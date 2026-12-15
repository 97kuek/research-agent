# research-agent-for-slack

Slack のメンションを Claude Code または Codex Exec に渡し、結果をスレッドに返す assistant。Python 3.12 + slack-bolt（Socket Mode）を uv で動かす。

## Architecture

```
research-agent-for-slack/
├── src/
│   ├── domain/          # モデル・承認・予定・セッションなどの規則
│   ├── application/     # 依頼、定期実行、実験通知の進め方と入出力の契約
│   └── infrastructure/  # 入出力の実装と組み立て
│       ├── entrypoints/ # 起動と Slack イベントの受付
│       ├── slack/       # Slack の会話・表示・添付
│       ├── cli/         # Claude Code と Codex Exec の起動
│       ├── storage/     # 状態と作業場のファイル
│       └── settings/    # 環境とエージェント設定
├── SPEC.md              # 技術仕様書
├── .agents/
│   ├── models.toml      # モデルの別名・CLI・ID
│   ├── access/          # 共通とプロファイルごとの権限、承認規則
│   ├── hooks/           # Claude Code と Codex の共通 PreToolUse
│   ├── prompts/         # 共通指示・研究の進め方と役割ごとの TOML
│   └── skills/          # 研究の手順と図解テンプレート
├── config/              # チャンネルと作業場の対応、定期実行、Slack の接続設定
├── bin/                 # エージェントが実験の実行と承認の取り下げに使うコマンド
├── deploy/              # Linux 用の systemd ユーザーユニット
├── eval/                # 実モデルの比較用の模擬課題と採点（通常のテストはモデルを呼ばない）
├── tests/               # unittest
├── run.sh               # assistant を常駐させる
└── runtime/             # 状態・ログ・作業場（git 管理外）
```

依存は外側から内側に向ける。`domain/` は標準ライブラリと同じ層、`application/` はそれに加えて `domain/` を import できる。これらの層から Slack SDK、CLI、環境設定、ファイル保存の実装を import しない。境界を越える入出力の契約は使う側が定義し、起動時・依頼時の組み立ては `infrastructure/entrypoints/` で行う。Slack と CLI は相互に import しない。設定と保存の実装から入口や通信先を import しない。全パッケージの依存方向を `tests/test_architecture.py` で検査する。

| 層 | ディレクトリ | 主な責務 |
|---|---|---|
| ドメイン | `domain/` | モデルの選択、承認の消費・期限、ガードの照合、セッションの引き継ぎ、監視再開の判定 |
| ユースケース | `application/` | `turn.py` が依頼を直列化して実行・配送を進め、`experiments.py` が記録と通知の順序を決める。`schedule.py` が期限の来たジョブの実行権を確保する |
| 外部とのやりとり | `infrastructure/slack/`・`infrastructure/cli/` | Slack のイベント表示・会話の取得、Claude と Codex の起動・フック・モデル一覧の取得 |
| 永続化と設定 | `infrastructure/storage/`・`infrastructure/settings/` | スレッド・承認・台帳のファイル操作、チャンネル・モデルの設定、プロンプト |
| 入口と組み立て | `infrastructure/entrypoints/` | `assistant.py` がイベントを受け、`dispatch.py` と `notifications.py` が外部の実装をユースケースに渡す |

## Commands

- `uv run python -m unittest discover -s tests`: テストを実行する
- `uvx ruff@0.17.7 check src tests eval .agents/hooks`: lint（設定は `pyproject.toml`）。`--fix` は再エクスポートの import を消すことがあるので、直したあとにテストを通す
- `uvx ty@1.4.0 check src --error-on-warning` で型を検査し、`uv audit --locked --python-platform linux` で依存関係を監査する
- `systemctl --user reload research-agent` で実験を継続しながら Python を入れ替える。サービス全体の停止・再起動は実験も停止させるので、実験終了後に行う
- tmux 運用では `tmux kill-session -t research-agent; tmux new-session -d -s research-agent ./run.sh`: assistant を再起動する（`src/` だけを変えたなら、assistant の Python プロセスを止めれば `run.sh` が起動し直す）
- `tail -n 50 runtime/logs/assistant.log`: ログを見る（ガードは `runtime/logs/guard.log`）。10 MB を超えると、起動のたびに `assistant.log.1.gz` … `assistant.log.3.gz` に回す

## Critical Rules

- `config/.env` の値は読まない・表示しない
- **README は短く保つ**: 概要 / 呼び出し方 / 権限 / 初回セットアップの 4 節だけ。機能を足しても README には書かず、全体の仕組みと運用はルートの `SPEC.md` に、個々のモジュールの仕組みはその docstring に書く
- Slack assistant の共通指示は `.agents/prompts/assistant.md`、研究の共通原則は `.agents/prompts/executor.toml` の `[research]` にある `instructions` に書く。この開発指示は通常の Slack 依頼には読み込ませない
- assistant がコードからモデルに渡す文（機能の案内・依頼・ガードの返事）は `.agents/prompts/` の用途別 TOML に集める。利用者に見せる Slack の文は、それを出すモジュールに置く
- `.agents/prompts/*.toml`・`.agents/hooks/`・`config/jobs.toml`・`src/`・`run.sh`・`pyproject.toml`・`uv.lock`・`config/.env` を変えたら再起動する。パッケージの配置や依存関係を変えたときは、本番の作業ツリーで先に `uv sync --locked` を実行する。`.agents/prompts/` の Markdown とほかの `config/` は依頼ごとに読み直すので不要
- `run.sh` は動いている bash が少しずつ読むので、その場で書き換えない。別のファイルに書いて `mv` で置き換え、実験が終わってから systemd のサービスまたは tmux のセッションごと起動し直す
- Slack との接続のエラーが 5 分で 6 回続いたら、assistant は自分で終わって `run.sh` に起動し直させる（`watchdog.py`）。プロセスが生きたまま依頼を受け取れなくなるのを防ぐ
- 再起動すると実行中のターンは止まる。次の起動でスレッドに知らせて 1 回だけ続けさせる（`assistant.resume_thread`）が、途中のコマンドはやり直しになる
- 作業場（`work_dir`）を動かすと `--resume` が切れる。動かすなら `~/.claude/projects/` の古いパスのディレクトリを新しいパス名でコピーする
- ガードのあるプロファイルの `work_dir` は、このリポジトリの外に置く（リポジトリの中は Edit できない）
- サーバーは Linux だけを対象にする。研究の作業役は両 CLI とも同じ一般ユーザーでサーバー上で動かす。権限を限定する場合、Codex のサンドボックスは bwrap で、deny の中の deny や deny の中の read を扱えないので、`codex.py` の権限は `_for_bwrap` を通して渡す
- 研究の文脈（テーマの CLAUDE.md やノート）はこのリポジトリに入れず、各チャンネルの作業場のリポジトリに置く
- Slack で教わった好みはチャンネルと作業場の組み合わせごとに保存する。全チャンネルに適用する口調は `.agents/prompts/assistant.md` に書く

## 実装規約

- 自分たちのアプリは `assistant`、会話は `thread`、1 回の依頼は `turn` と呼ぶ。Slack 固有のフィールド・環境変数・既存ログ名は維持する
- CLI の結果は `ModelResult` に揃える。保存済みセッションがない場合は各 CLI が `SessionNotFound` に変換し、再試行は `application/turn.py` が決める

- パッケージは責務、関数は作用が分かる短い名前にする。入口の `dispatch` は依頼を組み立て、`application.turn` はターンを進める。CLI の出力形式や Slack のイベント形式に固有の名前は各アダプターに置く。

- コメント・docstring・README は日本語。ブランチ・コミット・プルリクエストの規約は [CONTRIBUTING.md](CONTRIBUTING.md) に従う
- 関数名は、何をするかが呼び出し側で読める動詞にする（`handle`・`process` のような何でも入る名前は使わない）。同じ役割の関数は、モジュールをまたいで同じ名前にする（例: モデルが実行した assistant のコマンドに答える `answer`）
- コメントは、コードから読めない理由（Slack や CLI の制約、順番の理由）だけを書く。名前の言い換えは書かない
- 長い関数は、流れの段階ごとに名前の付いた関数に分ける（例: `application/turn.py` は文脈を整えてから `_run_model`、`_deliver` の順に進める）
- Slack のリアクションは依頼の投稿に付ける。受付は `eyes`、処理が成功したら `white_check_mark`。進捗は Slack 標準のセッション状態とプランを使う。承認待ちは 🔐 と操作別ボタンで示し、失敗は文で伝える
