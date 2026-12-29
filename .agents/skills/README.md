# 研究スキル

## プロンプトとスキルの設計

[prompt-engineering](prompt-engineering/SKILL.md) はプロンプトやスキルを作るとき、必要な情報を絞り、例なし・例ありの順で同じ課題を比べる。[架空の比較例](prompt-engineering/references/comparison.md)には採用条件を変えた場合と、測定が足りない場合を含めた。Slack で管理者が修正案の作成を選んだときは、両 CLI が修正用コピー内の同じ手順を参照する。実行できない検証は入力と合格条件を添えて引き継ぐ。

[GitHub の prompt-optimizer](https://github.com/github/awesome-copilot/tree/72b50b3a8e3730d0d4f715cb8202740894414f74/skills/prompt-optimizer) をクローンし、目的と読み手の確認、役割の使い分け、具体的な行動の書き方を日本語で再構成した。[MIT ライセンス](prompt-engineering/LICENSE)を同梱している。再利用する指示では実行時に渡す変数を保つ。例の比較は [OpenAI の指針](https://help.openai.com/en/articles/6654000-best-practices-for-prompt-engineering-with-the-openai-api)、例と資料の区切り方は [Anthropic の指針](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)も参照した。

## 論文の図

[scientific-figures](scientific-figures/SKILL.md) は最初から論文図を作り、Slack にも同じ図を届ける。図の種類や強調する値は、研究の目的と読者に合わせてモデルが選ぶ。Claude Code と Codex で同じ資料と作図用ツールを使う。作業場へのコピーや Slack でのスキル名の指定は不要。

| 役割 | 使うもの |
| --- | --- |
| 文・表・図を選ぶ | 正常終了し、作図できる測定値か候補の図があるときに [SKILL.md](scientific-figures/SKILL.md) を渡す。それ以外でも必要なら `read_figure_guide` の「目的から選ぶ」で読む。 |
| 比較の方法や投稿先に合わせる | [references/](scientific-figures/references/) の4資料から、必要なものを同じツールで読む。 |
| 測定値から描く | [render.py](scientific-figures/scripts/render.py) も同じ [論文図の設定](scientific-figures/assets/DESIGN.md) を使う。掲載寸法で描き、PNG と PDF で軸名・配色・文字サイズをそろえる。 |
| 独自の図を描く | [作図と検査](scientific-figures/assets/DESIGN.md) と [描画ライブラリ](scientific-figures/assets/paper/) を使う。終了報告ではシェルを使えないため、候補 PNG は実験中に用意する。 |

### クローン元から引き継いだもの

[bigohofone/paper-figure-skill](https://github.com/bigohofone/paper-figure-skill/tree/c814b23db96e8bdbd83b676b04f95fc227083137) をクローンし、研究の用途に合わせて次の内容を日本語に翻案した。[MIT ライセンス](scientific-figures/LICENSE)と [Inter のフォントライセンス](scientific-figures/assets/paper/Inter-LICENSE.txt) を同梱している。

| 元の手順・機能 | Research Agent での扱い |
| --- | --- |
| 調査、計画、作図、実行、確認 | [研究の問いから決める](scientific-figures/SKILL.md)。実験を始める前に問いを残し、結果から主張を再検討する。 |
| 12種類の図と複数パネルの解説 | [比較と構成](scientific-figures/references/comparisons.md)、[推移と関係](scientific-figures/references/relationships.md)、[分布とばらつき](scientific-figures/references/distributions.md) に整理。 |
| 配色、文字、余白、図の検査 | [掲載用の設定と実行例](scientific-figures/assets/DESIGN.md) と [元の描画ライブラリ](scientific-figures/assets/paper/) を同梱。日本語フォントを補い、他の研究の設定を継承しない。 |
| 投稿先と強調の決定 | 寸法は対象年の公式資料で確かめる。強調する対象は問いに合わせ、提案手法の優位を仮定しない。 |
| Research Agent での追加 | [論文の図表](scientific-figures/references/communication.md) で手法図、比較例、キャプションも扱う。[実験終了時](../../docs/operations.md#実験の図を論文に使う)は実験が作った図を確認して選ぶか、実測値から直接描く。 |

読者の問いに応じた情報の選び方は Rougier らの [Ten Simple Rules for Better Figures](https://doi.org/10.1371/journal.pcbi.1003833) を参考にした。例は[論文の図表](scientific-figures/references/communication.md)を参照。

研究の問いに合う図の選び方や誤読の点検には、Claus O. Wilke の著者公開版を参照した。[章・節別の確認範囲と反映先](figure-sources.md)は保守用。モデルには上記の各資料から必要なものだけを渡す。

## スキルを追加するとき

繰り返し使う手順は利用条件を確認した既存のスキルを土台にし、出典とライセンスを残す。正本は `.agents/skills/<name>/SKILL.md`。研究データは各作業場に置く。

作業場固有のスキルは、管理者が確認した版を `work_dir/.agents/skills/<name>/` に置き、`work_dir/.claude/skills/<name>` から相対リンクを張る。[Codex の探索範囲](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)と [Claude Code のリンク対応](https://code.claude.com/docs/en/skills#choose-where-skills-load)を利用する。埋め込みコマンドは Bot の承認フックを通らないため、[実行権限](https://code.claude.com/docs/en/skills#permission-checks-on-injected-commands)を確認する。
