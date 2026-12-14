# research-agent

## 概要

Slack のスレッドから、自分の Linux サーバー上の Claude Code や Codex に研究を依頼できます。実験が終わると同じスレッドに結果と図が届き、そのまま追加の質問ができます。

以下は「平年とうるう年で、月初が週末になる割合を比べて」という研究例です。

![月初が週末になる割合は、平年で28.58%、うるう年で28.61%](examples/calendar/result.svg)

## 呼び出し方

- **依頼する** — チャンネルで `@research-agent この図を説明して` と投稿します。資料を添付できます。
- **続ける** — 同じスレッドなら「差は何ポイント？」のように返信できます。
- **モデルを選ぶ** — 既定は Claude。Codex に頼むときは `@research-agent gpt 結果を比較して` と指定します。

<details>
<summary>サンプルの図を再現する</summary>

1. 管理者がリポジトリ外に作業場を用意し、[比較スクリプト](examples/calendar/compare.py) をコピーします。そのチャンネルに研究用プロファイルと作業場を設定します。
2. Slack で「@research-agent 作業場の compare.py で平年とうるう年を比較して。引数にこのスレッドの outbox 内の calendar.svg を渡して、図を返して」と依頼します。
3. 図が届いたら「何か月ずつ比較した？」と返信します。対象は平年3,636か月、うるう年1,164か月です。

ローカルでは `python3 examples/calendar/compare.py /tmp/calendar.svg` で同じ図を生成できます。

</details>

## 権限

登録された Slack member ID からの依頼を受け付けます。新しいチャンネルは専用の作業場と読み取り権限で始まります。編集や実験実行を許可する場合は、管理者が対象チャンネルに研究用プロファイルを指定します。[設定例](config/channels.example.toml)

依頼本文・必要な履歴・添付は選んだモデルに渡ります。承認が必要な操作は、実行前にスレッドでコマンドの全文を確認できます。[権限と保存先の仕様](SPEC.md)

## 初回セットアップ

1. **準備** — Linux に uv、tmux、使うモデルの CLI を用意します。リポジトリを clone し、ルートで `uv sync --locked` を実行します。確認環境は Python 3.12、Claude Code 2.1.346、Codex CLI 0.174.0 です。
2. **CLI にログイン** — Claude Code は実行ユーザーでログインします。Codex を使う場合は bubblewrap を用意し、`CODEX_HOME="$PWD/runtime/codex" codex login` を実行します。Office 添付の PDF 変換には LibreOffice を使います。
3. **Slack を接続** — [アプリ管理画面](https://api.slack.com/apps) で [manifest](config/slack-manifest.yaml) からアプリを作成し、インストールします。Socket Mode 用に `connections:write` 付きの App-Level Token を発行します。
4. **利用者を登録** — `(umask 077; cp -n config/.env.example config/.env)` を実行し、Bot Token、App-Level Token、依頼を許可する member ID を記入します。
5. **起動して呼ぶ** — `tmux new-session -d -s research-agent ./run.sh` で起動し、Slack で `/invite @research-agent`、続けて `@research-agent 一言で挨拶して` と送ります。Codex だけを使う場合は利用可能な ID を[モデル設定](config/models.toml)に指定し、依頼の先頭に `gpt` を付けます。

応答がないときは `runtime/bot.log` で接続状況を確認してください。👀 のあとで実行が失敗するときは、CLI のログインとモデル設定を確認します。

[技術仕様](SPEC.md) · [開発に参加する](CONTRIBUTING.md) · [MIT ライセンス](LICENSE) · [元プロジェクト](https://github.com/joichiro-12/research-agent-for-slack)
