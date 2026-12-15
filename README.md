# Research Agent

## 概要

Slack から自分の Linux サーバー上の Claude Code や Codex に、調査や実験を依頼できます。

- 資料を添付して質問し、同じスレッドで続きを相談できます。
- 実験が終わると、結果と図がスレッドに届きます。
- 毎朝の進捗報告など、定期実行も会話で設定できます。

## デモ

**円周率を推定して、結果を図で受け取る**

![Slackでモンテカルロ法による円周率の推定と、点の数による精度の比較を依頼する様子](docs/slack-demo-request.png)

![同じスレッドに届いた実験結果の表とグラフ。各条件で500回試すと、点の数を100倍にしたときの誤差は約10分の1になりました。](docs/slack-demo-response.png)

[添付グラフを原寸で見る](docs/monte-carlo-pi.png)

**毎朝の報告を頼む会話例**

> **あなた**　@research-agent 毎朝、昨日の実験結果をまとめて<br>
> **アシスタント**　毎朝、何時にまとめますか？<br>
> **あなた**　朝8時でお願い<br>
> **アシスタント**　毎日8時（日本時間）に、このチャンネルで昨日の実験結果を報告します。

- 設定を変えるときは「毎朝9時に変えて」と返信します。
- Codex に頼むときは `@research-agent gpt この図を説明して` のように指定します。

<details>
<summary>毎週届く利用レポートの例を見る</summary>

[運用チャンネルの設定](SPEC.md#運用チャンネル)

![架空データで表示した週次レポート。日別の件数と前週比較、モデル別・ツール別の利用回数を確認できます。](docs/usage-dashboard.png)

</details>

## 初回セットアップ

1. Linux に Git、uv、flock、setsid と使う CLI を用意し、次を実行します。

   ```sh
   git clone --branch v0.9.1 https://github.com/97kuek/research-agent.git
   cd research-agent
   uv sync --locked --python 3.12
   (umask 077; cp -n config/.env.example config/.env)
   ```

2. Claude Code と Codex は片方だけでも使えます。契約や API の利用量に応じて料金が発生します。使う CLI にログインします。Claude Code は `claude` を起動します。Codex は bubblewrap を用意し、`CODEX_HOME="$PWD/runtime/codex" codex login` を実行します。
3. [Slack の管理画面](https://api.slack.com/apps)で **Create New App → From an app manifest** を選びます。ワークスペースを選択し、YAML 欄に [slack-manifest.yaml](config/slack-manifest.yaml) の全文を貼り付けて作成します。

   ![Slack のアプリ作成画面で下側の From an app manifest を選ぶ](docs/setup/manifest.png)

4. **Install App → Install to …** でインストールを許可します。表示された **Bot User OAuth Token**（`xoxb-`）を `config/.env` の `SLACK_BOT_TOKEN` に保存します。

   <details>
   <summary>インストールと Bot Token の場所を画面で見る</summary>

   ![左の Install App からワークスペースにインストール](docs/setup/install.png)

   ![Installed App Settings で Bot User OAuth Token の Copy を押す](docs/setup/bot-token.png)

   </details>

5. **Basic Information → App-Level Tokens → Generate Token and Scopes** で名前を付け、`connections:write` を追加します。発行されたトークン（`xapp-`）を `SLACK_APP_TOKEN` に保存します。

   ![App-Level Tokens の下にある Generate Token and Scopes ボタン](docs/setup/app-token.png)

6. Slack の自分のプロフィールで **… → メンバー ID をコピー** を選び、`ALLOWED_USER_IDS` に保存します。トークンや `config/.env` は共有しないでください。
7. `.venv/bin/research-agent doctor --online` で設定と Bot 認証を確認します。投稿やモデルの実行はありません。
8. `./run.sh` を起動し、Slack で `/invite @research-agent` の後に 「@research-agent こんにちは」と送ります。

画面例は [Slack 公式ガイド](https://docs.slack.dev/tools/bolt-js/tutorials/custom-steps-workflow-builder-new/) より。表示名は環境によって異なります。

- Codex だけならモデル指定は不要です。両方を導入して Codex を優先する場合は `config/.env` に `AGENT_DEFAULT_MODEL=sol` を指定します。
- 招待直後は閲覧用です。実験を許可するには、[チャンネル設定](config/channels.example.toml)で `profile = "research"` とリポジトリ外の専用の `work_dir` を指定してください。[権限と作業場の設定](SPEC.md#設定と権限)も確認してください。
- 最初の実験は「@research-agent CPU でモンテカルロ法を使って円周率を推定して。点数を100、1,000、10,000に変え、各100回の誤差を図にして。乱数シードと実験条件も記録して」と頼めます。GPU と Office 変換は任意です。

[技術仕様](SPEC.md) · [開発に参加する](CONTRIBUTING.md) · [脆弱性の報告](SECURITY.md) · [MIT ライセンス](LICENSE) · [元プロジェクト](https://github.com/joichiro-12/research-agent-for-slack)
