# research-agent

## 概要

Slack のスレッドから、自分の Linux サーバー上の Claude Code または Codex に研究を依頼できます。実験を始めたスレッドに結果と図が届き、そのまま考察を続けられます。

**CPU だけで試せる例**。「平年とうるう年で月初が週末になる割合を比較して」と依頼し、図が届いたら「差は何ポイント？」と続けます。下図は同梱スクリプトの実際の出力です。[再現手順](examples/calendar/README.md)

![平年は1039/3636か月、うるう年は333/1164か月。いずれも約28.6%](examples/calendar/result.svg)

## 呼び出し方

チャンネルで `@research-agent この図を説明して` と依頼します。ファイルを添付でき、同じスレッドではメンションを省けます。`@research-agent gpt 結果を比較して` で Codex に切り替わります。モデルの別名は [モデル設定](config/models.toml)、実験の監視や再起動時の挙動は [技術仕様書](SPEC.md) にあります。

## 権限

依頼を受け付けるのは登録した Slack member ID からです。新しいチャンネルには専用の作業場を用意し、読み取り用設定で始めます。実験実行・編集を許すときは、管理者が対象チャンネルに研究用プロファイルと作業場を指定してください。[設定例](config/channels.example.toml)

投稿本文、必要な履歴・添付の内容は選んだモデルの処理対象になります。ダウンロードした添付・ログ・承認状態はサーバーの `runtime/`、成果物は作業場の `outbox/` に残ります。研究用の Bash ガードは信頼できる利用者の操作ミスを防ぐための仕組みです。承認は表示された操作ごとに行います。

## 初回セットアップ

1. リポジトリを clone し、以後のコマンドはそのルートで実行します。Linux に uv、tmux、利用するモデルの CLI を用意します。確認環境は Python 3.12、Claude Code 2.1.346、Codex CLI 0.174.0。既定の Claude を使う場合は実行ユーザーで Claude Code にログインします。Codex は bubblewrap と `CODEX_HOME="$PWD/runtime/codex" codex login` が必要です。Office 添付の変換には LibreOffice を使います。
2. [Slack のアプリ管理画面](https://api.slack.com/apps) で [manifest](config/slack-manifest.yaml) からアプリを作成してインストールします。Socket Mode 用に `connections:write` 付きの App-Level Token も発行します。
3. `(umask 077; cp -n config/.env.example config/.env)` で設定を作り、Bot Token、App-Level Token、利用者の Slack member ID を記入します。チャンネル設定は招待時に生成されます。
4. `uv sync --locked` のあと `tmux new-session -d -s research-agent ./run.sh` で起動します。Slack で `/invite @research-agent`、続けて `@research-agent 一言で挨拶して` と送り、スレッドに返答が届けば接続成功です。Codex だけを使う場合は利用可能なモデル ID をモデル設定に指定し、最初の依頼の先頭に `gpt` を付けます。
5. 無反応なら `runtime/bot.log` で Socket Mode の接続、チャンネルへの招待、許可した member ID を確認します。受付の 👀 のあとで実行エラーになる場合は CLI のログインと選択モデルを確認してください。

バグ報告は GitHub Issues へ。修正の検証手順は [開発に参加する](CONTRIBUTING.md) にあります。機密情報を含む報告は [セキュリティ報告手順](SECURITY.md) を参照してください。元プロジェクトは [research-agent-for-slack](https://github.com/joichiro-12/research-agent-for-slack) です。
