# Research Agent

## 概要

Slack で研究の問いを相談し、実験を始め、結果を確かめるための常駐 Bot です。**1チャンネルに1研究、1スレッドに1実験**。Claude Code と Codex を途中で切り替えても、同じスレッドで続きを頼めます。

**[初めて導入する](#初回セットアップ)**　·　[招待済みのチャンネルで頼む](#呼び出し方)　·　[機能と使い方](docs/features.md)　·　[運用とトラブル対応](docs/operations.md)

## 呼び出し方

研究チャンネルで `@Research Agent` を入力し、Slack の候補からアプリを選びます。初回の「▶︎オンボーディング」には、そのまま返信できます。

> **あなた**　@Research Agent 検索結果を5件から10件に増やす価値があるか、何を比べればいい？
>
> **Research Agent**　同じ100問で正答数と平均回答時間を比べましょう。正答数が変わらず遅くなるなら、5件を維持する判断ができます。
>
> **あなた**　その条件で実験を提案して。

実験案には、何を比べてどう決めるか、CPU と共有 GPU のどちらを使うかが出ます。実行方法は本人が **詳細** で確認できます。**開始** を押すと専用スレッドができ、報告が届くと元のカードから **結果を見る** を開けます。[実験の手順](docs/operations.md#実験を開始する)

| やりたいこと | Slack に送る文 |
| --- | --- |
| 自分だけに使い方を表示 | `@Research Agent` |
| [自分のメモリー](docs/memory-design.md)を確認 | `@Research Agent 僕のこと、何を覚えてる？` |
| 呼び名と話し方を伝える | `@Research Agent ユウと呼んで。気軽な口調で話して` |
| この研究だけ話し方を変える | `@Research Agent このチャンネルでは敬語でお願い` |
| このスレッドでモデルと考える深さを指定 | `@Research Agent opus high 結果を検討して` |
| [判断待ちを確認](docs/features.md#判断待ちと実行情報) | `@Research Agent 今、僕が決めることある？` |
| 続きを Codex に依頼 | `@Research Agent astra medium 先週の実験と比べて` |
| [論文の執筆](.agents/skills/README.md#論文の執筆) | `@Research Agent この実験の結果を英語で表にして、今の LaTeX 原稿に入れて` |
| [スライド](.agents/skills/slides/SKILL.md)を作成 | `@Research Agent この実験の結果を5分の発表用に、HTMLスライド3枚にまとめて` |
| [週報](docs/operations.md#毎週の利用レポート)を今見る | `@Research Agent 利用レポートをお願い` |
| 定期実行を依頼 | `@Research Agent 毎週月曜の朝9時に、新着論文を調べて` |

[モデルの指定と会話の引き継ぎ](docs/features.md#会話とモデル) · [研究の記録](docs/research-memory.md) · [Notion 連携](docs/notion.md)

## 権限

**研究用コマンドはサーバー上で、Bot と同じ Linux ユーザーの権限で実行されます。** 研究専用のユーザーを用意し、依頼を許可する人と作業フォルダを絞ってください。実験の開始や Git の push には本人の承認が必要です。[操作の制限](docs/operations.md#ボタンが必要な操作)はスクリプトの内部まで検査しません。

**チャンネルの参加者は、依頼、添付、メモリーの確認結果を読めます。** モデルは会話から今後も役立つ好みや背景を覚え、同じ Slack ワークスペースの別の研究でも本人への回答に使います。[記憶する範囲と訂正方法](docs/memory-design.md)

メモリーの本文はサーバーの `runtime/memory/` に個人と研究室を分けて平文で保存します。会話や資料は Git 管理外の `runtime/` や各 CLI の履歴にも残ります。トークンはサーバーの `config/.env` にだけ保存し、Slack やチャットには貼りません。

## 初回セットアップ

管理者が一度行います。Linux サーバーと、Slack アプリをインストールできるワークスペースが必要です。[Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/) を使うため、サーバーに公開 URL は不要です。

### 1. サーバーを準備する

Git、[uv](https://docs.astral.sh/uv/getting-started/installation/)、tmux を用意し、Bot を動かすユーザーで [Claude Code](https://code.claude.com/docs/en/quickstart) か [Codex CLI](https://developers.openai.com/codex/cli/) にログインします。両方使う場合は両方にログインします。[対応バージョンと追加ソフト](CONTRIBUTING.md#動作環境)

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

サーバー上の `config/.env` をエディタで開き、次の3つを保存します。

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

`research-agent` フォルダで Bot を1つだけ起動します。

```bash
tmux new-session -d -s research-agent ./scripts/run.sh
tail -F runtime/bot.log
```

`Slack Socket Mode hello received` が出たら接続完了です。Ctrl+C でログ表示を閉じても Bot は動き続けます。

Slack のチャンネルで `@Research Agent` を候補から選んで送信し、確認が出たら **チャンネルに追加** を押します。[チャンネル名 → エージェントとアプリ](https://slack.com/intl/ja-jp/help/articles/360001537467) からも追加できます。

<img src="docs/images/slack/invite.png" width="301" alt="招待するには右側の Add to Channel を選択">

1. **最初は管理チャンネル**　管理者が招待し、「▶︎オンボーディング」が届くのを待ちます。ここで改善案や既定モデルの変更を確認します。非公開の研究からも改善案を受け取るなら、管理用も非公開にします。
2. **次は研究チャンネル**　**既存の研究フォルダを使う場合は招待前に** [接続先を指定](docs/research-memory.md#既存フォルダを使うときとチャンネル名を変えるとき)してください。新しい研究なら、例えば `#paper-review` に招待するだけで `~/research/paper-review` が作られます。

### 5. 研究チャンネルで一問試す

「▶︎オンボーディング」に「検索の速さと精度を比べる方法を一つ教えて」と返信します。質問への回答が届けば完了です。使ったモデルは「今の回答はどのモデル？」と聞くと確認できます。

| インストール済みの CLI | 研究チャンネル | 管理チャンネル |
| --- | --- | --- |
| Codex だけ、または両方 | Sol | Astra |
| Claude Code だけ | Opus | Opus |

エフォートの初期値はすべて `medium` です。既定を替えるには、変更したいチャンネルで `@Research Agent このチャンネルの既定を Sol にして` と頼み、管理者が[変更を承認](docs/operations.md#既定モデルを変更する)します。

<details>
<summary>案内が来ない・挨拶の後に返信がないとき</summary>

| 症状 | 確認すること |
| --- | --- |
| 接続完了のログが出ない | 2つのトークンが同じアプリのものか、接続用に `connections:write` が付いているかを確認します。 |
| 招待済みで案内がない | 管理者の ID を2か所に設定したか確認し、`@Research Agent` だけ送ります。未設定なら **管理チャンネルにする** または **研究フォルダを作る** を選べます。外部共有チャンネルや DM は自動設定の対象外です。 |
| Slack には接続したがモデルの応答がない | Bot と同じユーザーで、表示された CLI のインストール、ログイン、モデルの利用可否を確認します。CLI を追加した場合は Bot を再起動し、同じスレッドで質問を送ります。 |
| フォルダを作れない | 同名の既存フォルダには自動接続しません。[既存フォルダの指定方法](docs/research-memory.md#既存フォルダを使うときとチャンネル名を変えるとき)を確認してください。 |

[設定変更と再起動の注意](docs/operations.md#更新時の注意) · [ボタンを押しても反応がないとき](docs/operations.md#ボタンを押しても反応がないとき)

</details>

画面例は Slack 公式の[アプリ作成と接続用トークン](https://docs.slack.dev/tools/bolt-js/tutorials/custom-steps-workflow-builder-new/#create-app)、[Bot 用トークン](https://docs.slack.dev/tools/bolt-python/creating-an-app/)、[インストールと招待](https://docs.slack.dev/tools/python-slack-sdk/tutorial/uploading-files/#installing)から該当箇所を撮影しました。言語や表示形式でボタン名が異なる場合があります。

[設計・運用のドキュメント一覧](docs/README.md) · [スキルを追加する](.agents/skills/README.md#スキルを追加するとき) · [開発と動作確認](CONTRIBUTING.md)

[slack-app]: https://api.slack.com/apps?new_app=1&manifest_json=%7B%22display_information%22%3A%7B%22name%22%3A%22Research%20Agent%22%2C%22description%22%3A%22Claude%20Code%20%E3%81%BE%E3%81%9F%E3%81%AF%20Codex%20%E3%81%AB%E7%A0%94%E7%A9%B6%E3%82%BF%E3%82%B9%E3%82%AF%E3%82%92%E4%BE%9D%E9%A0%BC%E3%81%99%E3%82%8B%22%2C%22background_color%22%3A%22%232c2d30%22%7D%2C%22features%22%3A%7B%22bot_user%22%3A%7B%22display_name%22%3A%22Research%20Agent%22%2C%22always_online%22%3Atrue%7D%7D%2C%22oauth_config%22%3A%7B%22scopes%22%3A%7B%22bot%22%3A%5B%22app_mentions%3Aread%22%2C%22chat%3Awrite%22%2C%22files%3Awrite%22%2C%22files%3Aread%22%2C%22channels%3Ahistory%22%2C%22groups%3Ahistory%22%2C%22channels%3Aread%22%2C%22groups%3Aread%22%5D%7D%7D%2C%22settings%22%3A%7B%22event_subscriptions%22%3A%7B%22bot_events%22%3A%5B%22app_mention%22%2C%22member_joined_channel%22%2C%22message.channels%22%2C%22message.groups%22%5D%7D%2C%22interactivity%22%3A%7B%22is_enabled%22%3Atrue%7D%2C%22org_deploy_enabled%22%3Afalse%2C%22socket_mode_enabled%22%3Atrue%2C%22token_rotation_enabled%22%3Afalse%7D%7D
