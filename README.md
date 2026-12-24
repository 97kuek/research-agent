# Research Agent

## 概要

人間とAIが協働して研究を進めるための研究支援エージェントです。

Slack から Linux サーバー上の Claude Code や Codex に、調査や実験を依頼できます。

- **研究支援**　文献調査、実験の実行、結果の分析・可視化を依頼できます。
- **実験の比較**　過去の条件や失敗を探し、設定の違い、再現に足りない情報、報告と記録の食い違いを確認できます。
- **定期実行**　先行研究の調査や実験結果の整理を定期的に実行できます。
- **研究の振り返り**　実験を横断して知見を整理し、次の研究に活かします。
- **改善提案**　Slack から改善要望を作成し、GitHub に Issue として提出できます。

## デモ

**円周率を推定して、結果を図で受け取る**

![Slackでモンテカルロ法による円周率の推定と、点の数による精度の比較を依頼する様子](docs/slack-demo-request.png)

![同じスレッドに届いた実験結果の表とグラフ。各条件で500回試すと、点の数を100倍にしたときの誤差は約10分の1になりました。](docs/slack-demo-response.png)

<details>
<summary>毎週の利用レポート</summary>

[運用チャンネル](SPEC.md#運用チャンネル)に要約と日別グラフが届きます。「この週の内訳」と「最新の利用状況を開く」から、モデル別の利用量や実験の完了件数を Slack 内で確認できます。

</details>

<details>
<summary>研究の現在地と次の判断を確認する</summary>

「研究の現在地を見せて」と頼むと、Slack に2つのボタンが届きます。過去の投稿からも最新の記録を開けます。

- **最新の研究状況を開く**　研究の問いごとに仮説、比較条件、主な数値、次の判断を確認できます。
- **実験の詳細**　実験ごとの測定値や評価条件を確認できます。

実験の終了報告や振り返りに付く「根拠を見る」からは、その回答で使った実験だけを確認できます。定期配信では、前回から記録の更新がなければ投稿を省きます。下の画像は、架空の研究を [CLI で HTML に書き出した例](SPEC.md#研究レポートと-cli-の併用)です。

![研究の問い、次の判断、仮説と根拠、最近の実験を一覧にしたレポート](docs/research-overview.png)

</details>

## 初回セットアップ

**インストール**

Linux に Git、uv、flock、setsid と使う CLI を用意し、次を実行します。

```sh
git clone --branch main https://github.com/97kuek/research-agent.git
cd research-agent
uv sync --locked --python 3.12
(umask 077; cp -n config/.env.example config/.env)
```

論文用の図を作るには、研究の作業場に Matplotlib を用意します。予備の描画環境はアプリと同じユーザーで `uv run --no-project --with matplotlib python -c "import matplotlib"` を一度実行すると準備できます。

**先に手元で試す**　以下を実行すると Slack やモデルへの接続なしで試せます。架空のデータは一時ディレクトリにだけ保存します。

```sh
agent="$PWD/.venv/bin/research-agent"
demo=$(mktemp -d)
"$agent" init "$demo"
(
  cd "$demo" || exit 1
  echo '評価条件 v1、誤差 MAE=4' | "$agent" record C1 base
  echo '評価条件 v1、誤差 MAE=3' | "$agent" record C1 trial
  "$agent" compare C1:local:base C1:local:trial
  "$agent" overview C1 > overview.html
  echo "$PWD/overview.html"
)
```

**Slack で使う**　既存の研究ディレクトリで使う場合は[CLI との併用方法](SPEC.md#研究レポートと-cli-の併用)もご覧ください。


1. Claude Code と Codex は片方だけでも使えます。契約や API の利用量に応じて料金が発生します。使う CLI にログインします。Claude Code は `claude` を起動します。Codex は bubblewrap を用意し、`CODEX_HOME="$PWD/runtime/codex" codex login` を実行します。
2. [Slack の管理画面](https://api.slack.com/apps)で **Create New App → From an app manifest** を選びます。ワークスペースを選択し、YAML 欄に [slack-manifest.yaml](config/slack-manifest.yaml) の全文を貼り付けて作成します。

   ![Slack のアプリ作成画面で下側の From an app manifest を選ぶ](docs/setup/manifest.png)

3. **Install App → Install to …** でインストールを許可します。表示された **Bot User OAuth Token**（`xoxb-`）を `config/.env` の `SLACK_BOT_TOKEN` に保存します。

   <details>
   <summary>インストールと Bot Token の場所</summary>

   ![左の Install App からワークスペースにインストール](docs/setup/install.png)

   ![Installed App Settings で Bot User OAuth Token の Copy を押す](docs/setup/bot-token.png)

   </details>

4. **Basic Information → App-Level Tokens → Generate Token and Scopes** で名前を付け、`connections:write` を追加します。発行されたトークン（`xapp-`）を `SLACK_APP_TOKEN` に保存します。

   ![App-Level Tokens の下にある Generate Token and Scopes ボタン](docs/setup/app-token.png)

5. Slack の自分のプロフィールで **… → メンバー ID をコピー** を選び、`ALLOWED_USER_IDS` に保存します。登録した人は招待先で[サーバー上のコマンドを実行](SPEC.md#設定と権限)できるので、信頼できる人に限定してください。
6. `.venv/bin/research-agent doctor --online` で設定と Bot 認証を確認します。
7. `./run.sh` を起動し、Slack で `/invite @research-agent` の後に 「@research-agent こんにちは」と送ります。

画面例は [Slack 公式ガイド](https://docs.slack.dev/tools/bolt-js/tutorials/custom-steps-workflow-builder-new/) より。表示名は環境によって異なります。

[技術仕様](SPEC.md) · [開発に参加する](CONTRIBUTING.md) · [脆弱性の報告](SECURITY.md) · [MIT ライセンス](LICENSE)
