# 研究スキル

Slack では普段の言葉で依頼する。Claude Code と Codex は同じ一覧から、今回必要な手順を選んで読む。

| 依頼の例 | 使うスキル | Slack で使える場面 |
| --- | --- | --- |
| 今の結果で発表できる？ | [研究の評価と実験設計](#研究の評価と実験設計) | 研究・終了報告 |
| この比較をした論文はある？ | [先行研究の調査](#先行研究の調査) | 研究・定期・終了報告 |
| 条件は決まった。実験を準備して | [実験の準備](#実験の準備) | 新しい実験を提案できる研究・終了報告 |
| この差を図にして | [論文の図](#論文の図) | 研究・管理・定期・終了報告 |
| 結果を英語の論文に書きたい | [論文の執筆](#論文の執筆) | 研究・管理・定期 |
| ゼミで話す内容を5枚にまとめて | [スライド](#スライド) | 研究・管理・定期 |
| 発表内容を学会のポスターにまとめて | [学会ポスター](#学会ポスター) | 研究・管理・定期 |
| このスキルの指示を見直して | [プロンプトとスキルの設計](#プロンプトとスキルの設計) | 管理 |

研究は研究チャンネルの対話、管理は管理チャンネルでの管理者の対話、定期は研究スレッドの定期実行を指す。管理チャンネルが研究も兼ねる場合、管理者は両方のスキルを使える。

[スキルを追加するとき](#スキルを追加するとき) · [出典・変更点・ライセンス](sources.md) · [検証結果](../../docs/validation.md)

## 研究の評価と実験設計

[research-evaluation](research-evaluation/SKILL.md) で当初の問いに戻り、別の理由でも結果を説明できるかを考える。過去の測定や合意が判断に関われば、同じ研究の実験ノートと Slack の議論をたどる。

- [根拠の確かめ方](research-evaluation/references/evidence.md)で、以前の条件と今の判断基準を照合する。
- 手元の結果で決められれば区切る。新しい比較が必要なら[実験の組み立て方](research-evaluation/references/design.md)で条件を絞る。

## 先行研究の調査

[literature-review](literature-review/SKILL.md) で読む順を決め、近い研究の方法と結果を今回の条件と比べる。[検索と検証](literature-review/references/search.md)で版、訂正、反対の結果を確認し、[短い回答や比較表](literature-review/references/examples.md)にまとめる。

[定期調査](../../docs/operations.md#実行の条件)では「期間内の初出」と「この研究で初めて紹介」を分ける。研究全体の紹介履歴は `read_paper_history(scope="channel")` で Bot が投稿した文献 ID をたどる。

## 実験の準備

[experiment-setup](experiment-setup/SKILL.md) で実験コード、測定値の書式、出力先、起動条件と報告見込みを確認する。開始カードは比較条件が決まってから用意し、本人の操作で実行する。

## 論文の図

[scientific-figures](scientific-figures/SKILL.md) が、研究の問いに合う図を選ぶ。グラフも手法図も最初から掲載幅で描き、[配色・文字・出力](scientific-figures/assets/DESIGN.md)を画像で確認する。

- [問い別の参考図](scientific-figures/references/gallery.md) · [比較と内訳](scientific-figures/references/comparisons.md) · [推移と関係](scientific-figures/references/relationships.md) · [分布とばらつき](scientific-figures/references/distributions.md)
- [アーキテクチャ図](scientific-figures/references/architecture.md) · [具体例と投稿規定](scientific-figures/references/communication.md)
- 終了報告では実験中に用意した画像か、測定値から[描いた図](scientific-figures/scripts/render.py)を確認し、必要な1枚を選ぶ。

## 論文の執筆

[paper-writing](paper-writing/SKILL.md) で和文・英文の LaTeX 原稿を作る。研究ごとの用語や書き方は、作業場の `AGENTS.md`、既存の原稿、本人が選んだ添削例に合わせる。

[主張と構成](paper-writing/references/writing.md) · [LaTeX と引用](paper-writing/references/latex.md) · [投稿・査読](paper-writing/references/submission.md)

## スライド

[slides](slides/SKILL.md) が[骨子](slides/references/story.md)、[文章](slides/references/writing.md)、[図表の配置](slides/references/diagrams.md)、[投影と発表練習の点検](slides/references/review.md)を担う。標準は [lab-seminar の HTML](slides/assets/layout.md)。グラフや手法図の新規作成・修正は作図スキルに任せ、完成図の色と比率を保って貼る。

## 学会ポスター

[conference-poster](conference-poster/SKILL.md) が、掲示条件に合わせて問い・主結果・裏付けを一枚にまとめる。全体の縮小表示と印刷寸法の両方で確認する。グラフや手法図の作成は[論文の図](#論文の図)に任せる。

## プロンプトとスキルの設計

[prompt-engineering](prompt-engineering/SKILL.md) で目的と合格条件を決め、実行できる初稿を書く。好みが曖昧なら、本人が選んだ案を手掛かりに、違いを一つに絞って比べる。[全件で検証する例](prompt-engineering/references/comparison.md)に沿って、指示、質問、データのどこを直すかを見分ける。管理者が Slack で修正案の作成を選ぶと、両 CLI は修正用コピーの手順を読む。

## スキルを追加するとき

**共通スキルは `.agents/skills/<名前>/SKILL.md` を置くだけで追加できる。** このリポジトリから動かす Bot は次の依頼から検出する。Python の登録、研究フォルダへのコピー、再起動は不要。

| 利用する場所 | 読み込み方 |
| --- | --- |
| Slack の Research Agent | 両 CLI が共通のスキル一覧から必要な項目を選ぶ。 |
| Codex でリポジトリを直接開く | `.agents/skills/` を自動で読み込む。 |
| Claude Code でリポジトリを直接開く | ルートで `claude --plugin-dir .agents` を実行する。コマンド名は `/.agents:slides` のように表示される。[Claude Code の公式仕様](https://code.claude.com/docs/en/plugins/manifest-reference) |

最小構成は、[スライドの例](slides/SKILL.md)のように名前と説明を冒頭の YAML に、手順を本文に書く。

- `name` はフォルダ名と同じ半角英小文字・数字・区切りのハイフンで64文字以内。`description` に、どんな依頼で使うかを書く。既存のスキルを取り込むときは、利用条件を確認し、出典とライセンスを残す。
- Bot は名前と説明を両 CLI に渡す。モデルが必要と判断したら `read_research_guide` で本文を読む。追加の資料は `references/` または `assets/` 直下の Markdown から `slides/assets/layout.md` のように指定する。各ファイルは UTF-8、256 KiB まで。リンクを通じた別の場所の読み込みや、スクリプトの自動実行は行わない。
- 既定は `research admin scheduled`。Slack で使う場面を変えるときは、冒頭の YAML に対象をすべて書く。次の例は研究の対話と実験終了報告で使える。

```yaml
metadata:
  research-agent: research report
```

`research` は研究の対話、`admin` は管理者の対話、`scheduled` は研究スレッドの定期実行、`report` は実験終了報告。`experiment` は新しい実験を提案できる研究の対話と終了報告で使う。週報の自動配信は記録を直接集計し、夜間の棚卸しは専用の指示を使う。操作の権限や承認条件はスキルから変更できない。

**導入前に内容を確認する。** 例には公開資料か架空のデータを使う。上の指定は Bot が案内する範囲に適用する。開発者が CLI を直接起動したときは各 CLI のスキル機能が使われる。

### 研究フォルダだけで使う場合

作業場固有のスキルは、管理者が確認した版を `work_dir/.agents/skills/<name>/` に置き、`work_dir/.claude/skills/<name>` から相対リンクを張る。[Codex の探索範囲](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)と [Claude Code のリンク対応](https://code.claude.com/docs/en/skills#choose-where-skills-load)を利用する。埋め込みコマンドは Bot の承認フックを通らないため、[実行権限](https://code.claude.com/docs/en/skills#permission-checks-on-injected-commands)を確認する。
