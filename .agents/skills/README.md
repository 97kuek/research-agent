# Claude Code と Codex で研究手順を共有する

両 CLI はチャンネルの `work_dir` で動きます。作業場が別のリポジトリなら、Bot 側に置いたスキルは自動で見つかりません。以下は導入案です。スキル本体の同梱、自動配布、既存の作業場への追加は行っていません。

## 配置と更新

1. Bot 側の `.agents/skills/<name>/SKILL.md` を正本にします。冒頭の YAML にフォルダ名と同じ `name` と、用途を短く記した `description` を書きます。
2. 管理者が内容を確認し、各作業場で必要なフォルダだけを `work_dir/.agents/skills/` にコピーします。更新時も作業場ごとに差分を確認します。
3. 同じ作業場で Claude Code 用の相対リンクを作ります。既存の同名スキルは上書きしません。

```text
work_dir/
├── .agents/skills/literature-review/SKILL.md
└── .claude/skills/literature-review -> ../../.agents/skills/literature-review
```

これで両 CLI が同じ版を参照し、Bot の更新時にも研究途中の手順が変わりません。[Codex の探索範囲](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)と [Claude Code のリンク対応](https://code.claude.com/docs/en/skills#choose-where-skills-load)を利用します。

## 導入後の呼び分け

| CLI | Slack での依頼例 |
| --- | --- |
| Codex | `@Research Agent astra $literature-review 推薦システムの評価方法を比較して` |
| Claude Code | `@Research Agent opus /literature-review 推薦システムの評価方法を比較して` |

Codex は 0.176.0 以降、既定の候補一覧に説明文が入らないため、明示的に指定するときは [`$名前`](https://learn.chatgpt.com/docs/build-skills#how-chatgpt-and-codex-use-skills) を使います。[Claude Code の非対話実行](https://code.claude.com/docs/en/headless)では、モデル指定を除いた本文の先頭に `/名前` を置きます。`--bare` を付けると作業場のスキルの自動探索とフックが止まります。

## 権限と確認方法

- 共有するのは手順と参照資料に絞ります。Claude Code はスキル読み込み時の埋め込みコマンドに権限規則を適用しますが、Bot が承認に使う `PreToolUse` は呼びません。[埋め込みコマンドの権限確認](https://code.claude.com/docs/en/skills#permission-checks-on-injected-commands)
- Codex の [`--ignore-user-config`](https://learn.chatgpt.com/docs/non-interactive-mode#permissions-and-safety) はユーザー設定を読み飛ばします。個人設定での無効化に頼らず、実行ユーザーと作業場のスキルを確認します。候補に出ても [読み取り権限](https://learn.chatgpt.com/docs/permissions) がなければ本文は使えません。
- **確認済み**　Codex CLI 0.177.4 の一時作業場で `codex debug prompt-input --disable plugins` を実行し、作業場内のスキルとリンク先が候補に載ることを確認しました。
- **未検証**　Slack 経由での両 CLI の呼び出しと実際の読み取り権限です。導入時はテスト用の手順に固有の合言葉を書き、別々の新規スレッドで返答を照合すると、同名の別スキルを拾っていないか確認できます。

## 今後追加する候補

- 論文の執筆。主張と根拠を対応させ、引用元と数値を照合する。
- ゼミ資料の作成。研究の問い、前回からの進展、議論したい点をまとめる。
- 論文用の図の作成。元データ、単位、軸、凡例、図の説明を一緒に確認する。

繰り返し必要になる手順を確かめてから、用途ごとに追加します。個別の実験データは各作業場に残します。
