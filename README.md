# Research Agent

## 概要

**Slack で研究の相談から実験結果の確認まで進められる、自己運用型の研究アシスタントです。**

1チャンネルに1研究、1スレッドに1実験。Claude Code と Codex を切り替えても、同じスレッドで続きを頼めます。

[初めて導入する](#初回セットアップ) · [招待済みのチャンネルで使う](#呼び出し方) · [運用で困ったとき](docs/operations.md) · [公開前の検証状況](docs/release.md)

### デモ｜長い文章のどこに答えがあると、正答率が下がる？

Qwen に同じ10問を出し、文章の長さと根拠の位置を変えました。2,468トークンでは、冒頭と末尾なら **10問正解**、中央なら **4問正解** でした。

**実験スレッドに届いた報告**

<img src="docs/images/slack/experiment-result.png" width="669" alt="Slack の実験スレッドで、Research Agent が中央の正答率が両端を下回った2条件を示し、全6条件の測定値を表で報告">

**同じスレッドに届いた図**　さらに長くすると、末尾の正答率も下がります。

<img src="docs/images/slack/experiment-accuracy.png" width="470" alt="268から11,268トークンまでの正答率。冒頭は全条件で100%。中央は2,468トークンで40%に下がり、末尾は最長の条件で10%に低下">

<details>
<summary>実験を始める前の提案を見る</summary>

図の描き方を相談したところ、前回の実験で測っていなかった長文の正答率も調べられるように、Research Agent が実験を準備しました。

<img src="docs/images/slack/experiment-demo.png" width="672" alt="Research Agent が根拠の位置別に正答率を折れ線で比べる方法を示し、未測定だった長文を含む6段階の実験を用意した Slack の返信">

撮影時の「20:35ごろ」は測定が終わる見込みです。現在は実験スレッドの最初の返信で、分析を含めた **結果の報告見込み** を伝えます。

</details>

[ほかの分野の相談例を見る](docs/release.md#分野の違う相談を試す)

## 呼び出し方

Slack で `@Research Agent` を候補から選び、知りたいことを一言添えてください。初回の「▶︎オンボーディング」と相談中のスレッドでは、そのまま返信できます。

| やりたいこと | Slack に送る文 |
| --- | --- |
| 新しい研究を始める | `@Research Agent このテーマで、まず何を読めばいい？` |
| 既存の研究を引き継ぐ | `@Research Agent 添付した研究メモから、次に決めることを整理して` |
| 実験する | `@Research Agent この2通りで作業時間を比べたい。実験を提案して` |
| このスレッドでモデルを替える | `@Research Agent opus high さっきの結果を別の視点から見て` |
| [チャンネルの既定モデルを替える](#チャンネルの既定モデルを変更する) | `@Research Agent このチャンネルの既定を Astra 6.3 high にして` |
| 自分の設定を確かめる | `@Research Agent 僕のこと、何を覚えてる？` |

- **開始** を押すと実験専用のスレッドができます。終了後は **結果を見る** から報告を開けます。
- [論文・図・スライドの作成](docs/features.md#研究を始める) · [定期実行と Notion](docs/features.md#定期実行と-notion) · [判断待ちの確認](docs/features.md#判断待ちと実行情報)

## 権限

**信頼できるメンバーで使い、専用の Linux ユーザーを用意してください。** 研究用のコマンドは Bot と同じ権限で動きます。

| 事前に確認すること | 動作 |
| --- | --- |
| 誰が実行できるか | 許可した Slack メンバーが対象。実験開始や Git の push は本人が承認します。[操作の制限](docs/operations.md#ボタンが必要な操作)はスクリプトの内部まで検査しません。 |
| 誰に見えるか | 依頼・添付・返信・本人が確認したメモリーはチャンネル参加者に見えます。研究資料を扱える人だけを招待してください。 |
| どこに残るか | [メモリー](docs/memory-design.md)は `runtime/memory/` に平文で保存。同じワークスペース内で本人の好みを引き継ぎます。会話・添付は `runtime/` や各 CLI の履歴にも残ります。 |
| 自動処理と料金 | 毎晩0時の棚卸しと金曜19時の[週報](docs/operations.md#毎週の利用レポート)があります。モデルの利用枠を使い、契約によっては費用がかかります。 |

## 初回セットアップ

管理者が一度行います。Linux サーバーと、Slack アプリをインストールできるワークスペースが必要です。[Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/) を使うため、サーバーに公開 URL は不要です。

### 1. サーバーを準備する

- Linux に Git、[uv](https://docs.astral.sh/uv/getting-started/installation/)、tmux を用意します。Python は 3.12 以上が必要です。
- Bot を動かすユーザーで [Claude Code](https://code.claude.com/docs/en/quickstart) か [Codex CLI](https://developers.openai.com/codex/cli/) にログインします。どちらか一方で始められます。
- メモリーと実験の作図には bubblewrap を使います。[対応バージョンと追加ソフト](CONTRIBUTING.md#動作環境)
- 既存の Bot を更新する場合は [更新手順](docs/operations.md#更新時の注意) へ進んでください。
- 試用版のソース一式を受け取った場合は、展開先の `pyproject.toml` がある場所で `uv sync --locked` から始めます。Bot 自身のコード変更をブランチに保存するには Git の履歴が必要です。

```bash
git clone https://github.com/97kuek/research-agent.git
cd research-agent
uv sync --locked
cp -n config/.env.example config/.env
chmod 600 config/.env
```

### 2. Slack アプリを作成する

**[設定済みの作成画面を開く][slack-app]**。Slack にログインし、利用するワークスペースを選びます。アプリ名が **Research Agent** であることと権限を確認して **Create** を押します。

<details>
<summary>作成画面に設定が入っていない場合・既存のアプリを更新する場合</summary>

[Slack アプリ管理画面](https://api.slack.com/apps) の **Create New App** から **From an app manifest** を選びます。

<img src="docs/images/slack/manifest.png" width="454" alt="Slack アプリを設定ファイルから作る選択肢 From an app manifest">

ワークスペースを選び、**YAML** タブの中身を [slack-manifest.yaml](config/slack-manifest.yaml) 全文に置き換えます。既存アプリは **App Manifest** で差分を確認し、権限を増やしたら再インストールします。[Slack の公式手順](https://docs.slack.dev/app-manifests/)

</details>

作成したアプリの **Install App** でインストールを選び、Slack の確認画面で許可します。

<img src="docs/images/slack/install.png" width="170" alt="Install to Workspace ボタン">

### 3. トークン2つと自分の ID を保存する

サーバー上の `config/.env` をエディタで開き、次の3つを保存します。**トークンは Slack やチャットに貼らず、このファイルだけに保存してください。**

**① Bot 用（`SLACK_BOT_TOKEN`）**

**OAuth & Permissions** にある `xoxb-` から始まるトークンをコピーします。

<img src="docs/images/slack/bot-token.png" width="460" alt="OAuth & Permissions の Bot User OAuth Token と右端の Copy">

**② 接続用（`SLACK_APP_TOKEN`）**

同じアプリの **Basic Information → App-Level Tokens** で **Generate Token and Scopes** を押します。

<img src="docs/images/slack/app-token.png" width="219" alt="Generate Token and Scopes ボタン">

名前を入力し、**Add Scope → `connections:write` → Generate** を選び、`xapp-` から始まるトークンをコピーします。

**③ 自分の Slack メンバー ID**

Slack で自分のプロフィールを開き、**… → メンバー ID をコピー** を選びます。初めて管理者になる人は、同じ ID を下の2か所に入れます。[ID の確認方法](https://docs.slack.dev/messaging/formatting-message-text/#mentioning-users)

```dotenv
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
ALLOWED_USER_IDS=U12345678
ADMIN_USER_IDS=U12345678
ADMIN_CHANNEL_ID=
```

上は記入例です。末尾の管理チャンネル ID だけ空欄のままにすると、次の手順で最初の招待先が管理用になります。共同利用者は `ALLOWED_USER_IDS` にカンマ区切りで追加します。

### 4. 起動して2か所に招待する

まず `research-agent` フォルダで `uv run research-agent --check` を実行します。診断は Slack に接続せず、ローカルの設定を確認します。

![検証環境での初回診断。両方の CLI がログイン済み。Office 変換だけは追加ソフトが必要](docs/images/check.png)

| 表示 | 次の操作 |
| --- | --- |
| 要修正 | 表示された項目を直して、同じ診断をもう一度実行します。 |
| 注意 | 対象の機能を使うときに追加設定します。 |
| 基本設定を確認しました | 次のコマンドで Bot を1つ起動します。 |

```bash
tmux new-session -d -s research-agent uv run research-agent
tail -F runtime/bot.log
```

`Slack Socket Mode hello received` が出たら Slack に接続できました。Ctrl+C でログ表示を閉じても Bot は動き続けます。

Slack のチャンネルで `@Research Agent` を候補から選んで送信し、確認が出たら **チャンネルに追加** を押します。[チャンネル名 → エージェントとアプリ](https://slack.com/intl/ja-jp/help/articles/360001537467) からも追加できます。

<img src="docs/images/slack/invite.png" width="301" alt="招待するには右側の Add to Channel を選択">

1. **最初は管理チャンネル**　管理者が招待し、「▶︎オンボーディング」が届くのを待ちます。ここで改善案や既定モデルの変更を確認します。非公開の研究からも改善案を受け取るなら、管理用も非公開にします。
2. **次は研究チャンネル**　**既存の研究フォルダを使う場合は招待前に** [接続先を指定](docs/research-memory.md#既存フォルダを使うときとチャンネル名を変えるとき)してください。新しい研究なら、例えば `#paper-review` に招待するだけで `~/research/paper-review` が作られます。

### 5. 研究チャンネルで一問試す

1. 「▶︎オンボーディング」に「作業時間を比べたい。まず何を決める？」と返信します。
2. 回答が届いたら、同じスレッドで「今の回答はどのモデル？」と聞きます。
3. 試し終えたら、実際の研究の問いや手元のメモを伝えます。

| インストール済みの CLI | 研究チャンネル | 管理チャンネル |
| --- | --- | --- |
| Codex だけ、または両方 | Sol | Astra |
| Claude Code だけ | Opus | Opus |

エフォートの初期値はすべて `medium` です。

<details>
<summary>案内が来ない・挨拶の後に返信がないとき</summary>

| 症状 | 確認すること |
| --- | --- |
| 接続完了のログが出ない | 2つのトークンが同じアプリのものか、接続用に `connections:write` が付いているかを確認します。 |
| 管理者に招待を頼むよう表示された | 管理者が管理用チャンネルに招待した後、元のチャンネルで `@Research Agent` だけ送ります。 |
| 招待済みで案内がない | 管理者の ID を2か所に設定したか確認し、`@Research Agent` だけ送ります。未設定なら **管理チャンネルにする** または **研究フォルダを作る** を選べます。設定済みなら `@Research Agent 何ができる？` と聞いてください。外部共有チャンネルや DM は自動設定の対象外です。 |
| Slack には接続したがモデルの応答がない | Bot と同じユーザーで、表示された CLI のインストール、ログイン、モデルの利用可否を確認します。CLI を追加した場合は Bot を再起動し、同じスレッドで質問を送ります。 |
| フォルダを作れない | 同名の既存フォルダには自動接続しません。[既存フォルダの指定方法](docs/research-memory.md#既存フォルダを使うときとチャンネル名を変えるとき)を確認してください。 |

[設定変更と再起動の注意](docs/operations.md#更新時の注意) · [ボタンを押しても反応がないとき](docs/operations.md#ボタンを押しても反応がないとき)

</details>

セットアップの画面例は Slack 公式の[アプリ作成と接続用トークン](https://docs.slack.dev/tools/bolt-js/tutorials/custom-steps-workflow-builder-new/#create-app)、[Bot 用トークン](https://docs.slack.dev/tools/bolt-python/creating-an-app/)、[インストールと招待](https://docs.slack.dev/tools/python-slack-sdk/tutorial/uploading-files/#installing)から該当箇所を撮影しました。言語や表示形式でボタン名が異なる場合があります。

## チャンネルの既定モデルを変更する

**1. 研究チャンネルで頼む**

`#1-demo` で Sol 6.2（medium）から Astra 6.3（high）への変更を依頼したときの画面です。撮影時は新しいスレッドだけが対象でした。

<img src="docs/images/slack/model-request.png" width="650" alt="研究チャンネルで既定モデルの変更を依頼し、管理者の確認を待っている様子">

**2. 管理チャンネルで承認する**

管理者が対象のチャンネルと変更内容を確認し、**既定にする** か **見送る** を選びます。

<img src="docs/images/slack/model-approval.png" width="600" alt="管理者が #1-demo の変更前と変更後のモデルとエフォートを確認するカード">

**承認後**　依頼したスレッドに結果が届きます。既存の会話も次の返信から切り替わります。定期実行は、チャンネルの既定を使う項目だけ次回から切り替わります。[複数のチャンネルに適用する場合](docs/operations.md#既定モデルを変更する)

[設計・運用のドキュメント一覧](docs/README.md) · [スキルを追加する](.agents/skills/README.md#スキルを追加するとき) · [開発と動作確認](CONTRIBUTING.md) · [改善に参加する](CONTRIBUTING.md#改善を共有する)

[slack-app]: https://api.slack.com/apps?new_app=1&manifest_json=%7B%22display_information%22%3A%7B%22name%22%3A%22Research%20Agent%22%2C%22description%22%3A%22Claude%20Code%20%E3%81%BE%E3%81%9F%E3%81%AF%20Codex%20%E3%81%AB%E7%A0%94%E7%A9%B6%E3%82%BF%E3%82%B9%E3%82%AF%E3%82%92%E4%BE%9D%E9%A0%BC%E3%81%99%E3%82%8B%22%2C%22background_color%22%3A%22%232c2d30%22%7D%2C%22features%22%3A%7B%22bot_user%22%3A%7B%22display_name%22%3A%22Research%20Agent%22%2C%22always_online%22%3Atrue%7D%7D%2C%22oauth_config%22%3A%7B%22scopes%22%3A%7B%22bot%22%3A%5B%22app_mentions%3Aread%22%2C%22chat%3Awrite%22%2C%22files%3Awrite%22%2C%22files%3Aread%22%2C%22channels%3Ahistory%22%2C%22groups%3Ahistory%22%2C%22channels%3Aread%22%2C%22groups%3Aread%22%5D%7D%7D%2C%22settings%22%3A%7B%22event_subscriptions%22%3A%7B%22bot_events%22%3A%5B%22app_mention%22%2C%22member_joined_channel%22%2C%22message.channels%22%2C%22message.groups%22%5D%7D%2C%22interactivity%22%3A%7B%22is_enabled%22%3Atrue%7D%2C%22org_deploy_enabled%22%3Afalse%2C%22socket_mode_enabled%22%3Atrue%2C%22token_rotation_enabled%22%3Afalse%7D%7D
