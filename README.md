# Research Agent for Slack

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
   git clone https://github.com/97kuek/research-agent.git
   cd research-agent
   uv sync --locked --python 3.12
   (umask 077; cp -n config/.env.example config/.env)
   ```

2. 使う CLI にログインします。Claude Code は `claude` を起動します。Codex は bubblewrap を用意し、`CODEX_HOME="$PWD/runtime/codex" codex login` を実行します。
3. [Slack の管理画面](https://api.slack.com/apps)で [manifest](config/slack-manifest.yaml) からアプリを作成・インストールし、`connections:write` 付きの App-Level Token を発行します。
4. `config/.env` に Bot Token、App-Level Token、利用を許可する Slack メンバー ID を記入します。
5. `./run.sh` を起動し、Slack で `/invite @research-agent` の後に `@research-agent こんにちは` と送ります。

Codex だけを使う場合は、[モデル設定](.agents/models.toml)で利用可能な ID を確認し、依頼の先頭に `gpt` を付けます。新しいチャンネルは閲覧用です。実験を動かす前に[権限と作業場の設定](SPEC.md#設定と権限)を確認してください。

[技術仕様](SPEC.md) · [開発に参加する](CONTRIBUTING.md) · [MIT ライセンス](LICENSE) · [元プロジェクト](https://github.com/joichiro-12/research-agent-for-slack)
