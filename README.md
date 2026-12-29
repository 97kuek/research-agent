# Research Agent

## 概要

Slack のスレッドで研究を進める Bot。Claude Code と Codex を切り替えながら、依頼、添付、進捗、承認、結果を同じ場所で扱う。繰り返す作業は定期実行できる。Socket Mode で待ち受けるので公開 URL は不要。[機能一覧と制約](docs/features.md)

[実験・定期実行・改善の承認](docs/operations.md) · [エージェントの設定とスキル](.agents/README.md) · [設計思想](AGENTS.md) · [開発ガイド](CONTRIBUTING.md) · [競合調査と改善案](docs/always-on-research.md)

## 呼び出し方

初めて招待すると、[▶︎オンボーディング](docs/research-memory.md#招待して研究を始める) のスレッドで質問が届く。「検索精度を比べたい」「添付のメモの続きから」のように、そのまま返信する。**使い方を見る** で本人だけに操作例が出る。

| 同じスレッドでの投稿例 | 動き |
| --- | --- |
| `@Research Agent` | 使い方や記録の場所を本人だけに表示。管理・研究チャンネルで [Notion を接続](docs/notion.md)できる |
| `@Research Agent opus high 仮説を整理して` | Opus で開始 |
| `@Research Agent astra medium この仮説を検証して` | 直近のやりとりを引き継いで Astra に切り替え |
| `結果を図にして` | メンションなしで Astra を継続 |
| `ここからは呼ぶまで見なくていいよ` | このスレッドだけ、次の投稿からメンション時に返信 |
| `@Research Agent また普通に返事して` | このスレッドでメンションなしの返信を再開 |
| `@Research Agent --low` | エフォートだけ変更。モデル呼び出しなし |
| `@Research Agent opus` | Opus に戻す。エフォートは low のまま |
| `学習データを増やして GPU 1 で試して` | 空きと条件を確認し、本人が「開始」を押すと `▶︎学習データを増やした効果を調べる` のスレッドを作成 |
| `このチャンネルの既定モデルを Sol にしたい` | 利用可否を調べ、管理チャンネルに変更を提案 |
| `このチャンネルの既定のエフォートを high にして` | 既定モデルはそのままで、管理者の承認後に新しいスレッドから high を使う |
| `毎週金曜17時に今週の実験を集計して` | 内容と日時を確認し、本人がボタンで登録 |
| `今後は実験条件ごとの比較を表にしてほしい` | 会話中のモデルが指示の変更かコードの修正かを判断し、管理チャンネルに提案 |

実際のアプリをメンションし、直後にモデル名、その次にエフォートを書く。どちらも省略可。エフォートだけを指定して依頼するときは `--high 調べて` のように書く。

- Claude Code は `opus`、`sonnet`、`haiku`。Codex は `astra`、`sol`、`luna`、`terra`。
- エフォートは `low`、`medium`、`high`、`xhigh`、`max`。利用可否は CLI・モデル・契約による。
- 指定はスレッドごとに保持する。未指定の項目は [channels.toml](config/channels.toml) の設定を使い、既定は Sonnet・medium。承認や修正案の確認中は先に回答する。
- 最終回答の末尾に実行時間、モデル、指定エフォート、合計トークン数を表示する。取得できない値は「未取得」。[計測と引き継ぎの範囲](CONTRIBUTING.md#セッションと計測)も参照。

## 権限

`ALLOWED_USER_IDS` に信頼できる人だけを登録する。両 CLI から Bot の Slack・GitHub トークンを除き、研究用コマンドには共通の [guard.toml](.agents/profiles/research/guard.toml) を使う。ガードは操作ミスを防ぐための照合で、スクリプト内部の処理までは検査しない。

**研究チャンネルのコマンドは、どちらの CLI でも Bot と同じ Linux ユーザー権限でホスト上で動く。** Claude Code は Bash フック、Codex はガード付きの専用ツールを通す。作業場外のファイルや API へのアクセスもこのユーザーの権限に従う。研究専用のユーザーと信頼できる作業場で運用する。GPU は[実験の開始](docs/operations.md#実験を開始する)時に割り当てる。会話や添付は Git 管理外の `runtime/` と各 CLI の履歴に残る。

## 初回セットアップ

1. Linux に [uv](https://docs.astral.sh/uv/) と tmux を用意し、使う CLI に Bot の実行ユーザーでログインする。Claude Code は 2.1.295 以降、Codex CLI の動作確認版は 0.177.4。[実験終了後の作図](docs/operations.md#実験の図を論文に使う)には bubblewrap、Office 添付の PDF 変換には LibreOffice が必要。
2. [Slack アプリ管理画面](https://api.slack.com/apps) で [マニフェスト](config/slack-manifest.yaml) を使う。新規なら **Create New App → From a manifest** で作成してワークスペースにインストールする。既存アプリなら **App Manifest** で差分を確認して保存し、権限を追加したら再インストールする。[Slack の更新手順](https://docs.slack.dev/app-manifests/#updating-configurations-via-manifests)
3. 下記を実行し、`config/.env` に同じアプリの **OAuth & Permissions** にある Bot User OAuth Token（`SLACK_BOT_TOKEN`）、**Basic Information → App-Level Tokens** で発行する `connections:write` 付きトークン（`SLACK_APP_TOKEN`）、依頼者の Slack メンバー ID（`ALLOWED_USER_IDS`）を設定する。

   ```bash
   git clone https://github.com/97kuek/research-agent.git
   cd research-agent
   cp -n config/.env.example config/.env
   chmod 600 config/.env
   ```

   管理者を `ADMIN_USER_IDS` に指定する。既存の研究フォルダを使う場合だけ、招待前に [設定例](config/channels.toml) に沿って `config/channels.local.toml` に対応を書く。

4. `tmux new-session -d -s research-agent scripts/run.sh` で起動し、管理者が最初に管理チャンネルへ **Research Agent** を招待する。既に [管理先](docs/operations.md#改善案を管理する) を指定していればそちらが優先される。
5. 研究チャンネルへ招待する。新しい研究では `~/research/チャンネル名` が作られる。[最初の案内](docs/research-memory.md#招待して研究を始める)のスレッドに、確かめたいことを一文で返信する。案内が届かなければ `@Research Agent` だけ送る。
