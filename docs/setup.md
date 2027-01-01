# Slack に導入する

**サーバーで Bot を起動し、管理用、研究用の順に Slack チャンネルへ招待します。** [Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/) を使うので、サーバーの公開 URL は不要です。

[起動する](#4-起動して接続を確認する) · [接続できないとき](#接続できないとき) · [既存の Bot を更新する](operations.md#更新時の注意)

## 1. サーバーを準備する

- Linux に Git、Python 3.12 以上、[uv](https://docs.astral.sh/uv/getting-started/installation/)、tmux を用意します。
- Bot 専用のユーザーで [Claude Code](https://code.claude.com/docs/en/quickstart) か [Codex CLI](https://developers.openai.com/codex/cli/) にログインします。
- メモリーと実験の作図には bubblewrap を使います。[対応バージョンと追加ソフト](../CONTRIBUTING.md#動作環境)

```bash
git clone https://github.com/97kuek/research-agent.git
cd research-agent
uv sync --locked
cp -n config/.env.example config/.env
chmod 600 config/.env
```

ソースを展開済みなら、`pyproject.toml` がある場所で `uv sync --locked` から始めます。

## 2. Slack アプリを作る

1. インストール権限のあるアカウントで **[設定済みの作成画面][slack-app]** を開き、ワークスペースを選びます。
2. アプリ名 **Research Agent** と権限を確認し、**Create** を押します。
3. **Install App → Install to Workspace** からインストールを許可します。

<img src="images/slack/install.png" width="170" alt="Install to Workspace ボタン">

<details>
<summary>作成画面が空の場合・既存アプリの設定を更新する場合</summary>

[Slack アプリ管理画面](https://api.slack.com/apps) で **Create New App → From an app manifest** を選びます。

<img src="images/slack/manifest.png" width="454" alt="From an app manifest を選択">

ワークスペースを選び、**YAML** タブに [slack-manifest.yaml](../config/slack-manifest.yaml) の全文を貼ります。既存アプリでは **App Manifest** で差分を確認し、権限を追加したら再インストールします。[Slack の手順](https://docs.slack.dev/app-manifests/)

</details>

## 3. トークンと自分の ID を保存する

トークンはサーバーの `config/.env` にだけ保存します。最初の管理者は自分のメンバー ID を2か所に入れます。

```dotenv
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
ALLOWED_USER_IDS=U12345678
ADMIN_USER_IDS=U12345678
ADMIN_CHANNEL_ID=
```

**Bot 用トークン**　同じアプリの **OAuth & Permissions** で `xoxb-` から始まる値をコピーします。

<img src="images/slack/bot-token.png" width="460" alt="Bot User OAuth Token の右端の Copy">

**接続用トークン**　**Basic Information → App-Level Tokens → Generate Token and Scopes** を開きます。名前を入力し、**Add Scope → `connections:write` → Generate** で `xapp-` から始まる値を取得します。

<img src="images/slack/app-token.png" width="219" alt="Generate Token and Scopes ボタン">

**メンバー ID**　Slack の自分のプロフィールで **… → メンバー ID をコピー** を選びます。共同利用者の [メンバー ID](https://docs.slack.dev/messaging/formatting-message-text/#mentioning-users) は `ALLOWED_USER_IDS` にカンマ区切りで追加します。

## 4. 起動して接続を確認する

`research-agent` フォルダで `uv run research-agent --check` を実行します。「要修正」を直し、「基本設定を確認しました」が出たら起動します。「注意」は対象の機能を使うときに確認します。

<details>
<summary>診断結果の画面例</summary>

![両 CLI がログイン済みで、Office 変換には追加ソフトが必要な例](images/check.png)

</details>

```bash
tmux new-session -d -s research-agent uv run research-agent
tail -F runtime/bot.log
```

`Slack Socket Mode hello received` が接続成功の目印です。Ctrl+C でログ表示を閉じても Bot は動き続けます。

## 5. Slack に招待する

各チャンネルで `@Research Agent` を選んで送り、**チャンネルに追加** を押します。[チャンネル名 → エージェントとアプリ](https://slack.com/intl/ja-jp/help/articles/360001537467) からも追加できます。

<img src="images/slack/invite.png" width="301" alt="Add to Channel ボタン">

| 順番 | 招待先 | 確認すること |
| --- | --- | --- |
| 1 | 管理チャンネル | `ADMIN_CHANNEL_ID` が空なら、管理者が最初に招待したチャンネルで改善案やモデル変更を承認します。非公開の研究から提案を受け取る場合は管理用も非公開にします。 |
| 2 | 研究チャンネル | 新規なら `#paper-review` に招待すると `~/research/paper-review` ができます。既存の研究は **招待前に** [フォルダを指定](research-memory.md#既存フォルダを使うときとチャンネル名を変えるとき)します。 |

「▶︎オンボーディング」に **「2つの手法を比べたい。最初に何を決める？」** と返信してみてください。[Slack での頼み方](features.md)

### 研究室で使うとき

- 実験は Bot の権限で動きます。スクリプトの内容とアクセスできるファイルを確認し、研究資料を共有できる人を招待します。[操作の承認](operations.md#ボタンが必要な操作)
- 依頼や添付は `runtime/` や各 CLI の履歴に残ります。[メモリー](memory-design.md)は `runtime/memory/` に平文で保存します。本人が Slack で照会した内容は参加者にも見えます。
- [毎晩0時の棚卸し](operations.md#毎晩の棚卸し)にはモデルの利用枠を使います。[金曜19時の週報](operations.md#毎週の利用レポート)は Bot が記録を集計し、管理チャンネルに1通届けます。

## 接続できないとき

| 症状 | 次に確認すること |
| --- | --- |
| 接続ログが出ない | 2つのトークンが同じアプリのものか、接続用に `connections:write` があるか |
| 管理者の招待を求められた | 管理者が管理用に招待してから、元のチャンネルで `@Research Agent` に最初の依頼を送る |
| 招待後の案内が来ない | 管理者 ID の2か所を確認し、内部チャンネルで `@Research Agent` を送る。DM と外部共有チャンネルは自動設定の対象外 |
| 案内の後に回答が来ない | Bot のユーザーで CLI のログインとモデルの利用可否を確認。CLI を追加したら [再起動](operations.md#更新時の注意) |
| 同名のフォルダがある | [既存フォルダを指定](research-memory.md#既存フォルダを使うときとチャンネル名を変えるとき) |

## 最初のモデル

エフォートの初期値は `medium` です。

| インストール済みの CLI | 研究チャンネル | 管理チャンネル |
| --- | --- | --- |
| Codex のみ、または両方 | Sol | Astra |
| Claude Code のみ | Opus | Opus |

## チャンネルの既定モデルを変更する

1. **研究チャンネルで頼む**　「このチャンネルの既定を Astra 6.3 high にして」と送ります。
2. **管理チャンネルで承認する**　対象と変更内容を確認し、**既定にする** か **見送る** を選びます。

承認結果は依頼元に届き、既存の会話も次の返信から切り替わります。定期実行はチャンネルの既定を使う予定が対象です。[複数チャンネルへの適用](operations.md#既定モデルを変更する)

<details>
<summary>依頼・承認画面を見る（撮影時の適用範囲は新規スレッドのみ）</summary>

<img src="images/slack/model-request.png" width="650" alt="研究チャンネルでモデル変更を依頼">
<img src="images/slack/model-approval.png" width="600" alt="管理者が Sol から Astra への変更を確認">

</details>

Slack の設定画面の出典　[アプリ作成と接続用トークン](https://docs.slack.dev/tools/bolt-js/tutorials/custom-steps-workflow-builder-new/#create-app)・[Bot 用トークン](https://docs.slack.dev/tools/bolt-python/creating-an-app/)・[インストールと招待](https://docs.slack.dev/tools/python-slack-sdk/tutorial/uploading-files/#installing)

[slack-app]: https://api.slack.com/apps?new_app=1&manifest_json=%7B%22display_information%22%3A%7B%22name%22%3A%22Research%20Agent%22%2C%22description%22%3A%22Claude%20Code%20%E3%81%BE%E3%81%9F%E3%81%AF%20Codex%20%E3%81%AB%E7%A0%94%E7%A9%B6%E3%82%BF%E3%82%B9%E3%82%AF%E3%82%92%E4%BE%9D%E9%A0%BC%E3%81%99%E3%82%8B%22%2C%22background_color%22%3A%22%232c2d30%22%7D%2C%22features%22%3A%7B%22bot_user%22%3A%7B%22display_name%22%3A%22Research%20Agent%22%2C%22always_online%22%3Atrue%7D%7D%2C%22oauth_config%22%3A%7B%22scopes%22%3A%7B%22bot%22%3A%5B%22app_mentions%3Aread%22%2C%22chat%3Awrite%22%2C%22files%3Awrite%22%2C%22files%3Aread%22%2C%22channels%3Ahistory%22%2C%22groups%3Ahistory%22%2C%22channels%3Aread%22%2C%22groups%3Aread%22%5D%7D%7D%2C%22settings%22%3A%7B%22event_subscriptions%22%3A%7B%22bot_events%22%3A%5B%22app_mention%22%2C%22member_joined_channel%22%2C%22message.channels%22%2C%22message.groups%22%5D%7D%2C%22interactivity%22%3A%7B%22is_enabled%22%3Atrue%7D%2C%22org_deploy_enabled%22%3Afalse%2C%22socket_mode_enabled%22%3Atrue%2C%22token_rotation_enabled%22%3Afalse%7D%7D
