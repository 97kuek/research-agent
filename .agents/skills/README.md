# 研究スキル

[scientific-figures](scientific-figures/SKILL.md) は実験の設計から結果の報告、論文や発表までを扱う。実験終了時は両 CLI に判断の手順を渡す。実験準備、通常の作図、発表用の仕上げでは、必要な資料だけを `read_figure_guide` で取得する。作業場へのコピーや Slack でのスキル名の指定は不要。

[bigohofone/paper-figure-skill](https://github.com/bigohofone/paper-figure-skill/tree/c814b23db96e8bdbd83b676b04f95fc227083137) をクローンし、研究の用途に合わせて次の内容を日本語に翻案した。[MIT ライセンス](scientific-figures/LICENSE)と [Inter のフォントライセンス](scientific-figures/assets/paper/Inter-LICENSE.txt) を同梱している。

| 元の手順・機能 | Research Agent での扱い |
| --- | --- |
| 調査、計画、作図、実行、確認 | [研究の問いから決める](scientific-figures/SKILL.md)。実験を始める前に問いを残し、結果から主張を再検討する。 |
| 12種類の図と複数パネルの解説 | [比較と構成](scientific-figures/references/comparisons.md)、[推移と関係](scientific-figures/references/relationships.md)、[分布とばらつき](scientific-figures/references/distributions.md) に整理。 |
| 配色、文字、余白、図の検査 | [掲載用の設定と実行例](scientific-figures/assets/DESIGN.md) と [元の描画ライブラリ](scientific-figures/assets/paper/) を同梱。日本語フォントを補い、他の研究の設定を継承しない。 |
| 投稿先と強調の決定 | 寸法は対象年の公式資料で確かめる。強調する対象は問いに合わせ、提案手法の優位を仮定しない。 |
| Research Agent での追加 | [論文と発表](scientific-figures/references/communication.md) で手法図、比較例、口頭発表も扱う。[実験終了時](../../docs/operations.md#実験の図を論文に使う)は実験が作った図を確認して選ぶか、実測値から直接描く。 |

## スキルを追加するとき

繰り返し使う手順は利用条件を確認した既存のスキルを土台にし、出典とライセンスを残す。正本は `.agents/skills/<name>/SKILL.md`。研究データは各作業場に置く。

作業場固有のスキルは、管理者が確認した版を `work_dir/.agents/skills/<name>/` に置き、`work_dir/.claude/skills/<name>` から相対リンクを張る。[Codex の探索範囲](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)と [Claude Code のリンク対応](https://code.claude.com/docs/en/skills#choose-where-skills-load)を利用する。埋め込みコマンドは Bot の承認フックを通らないため、[実行権限](https://code.claude.com/docs/en/skills#permission-checks-on-injected-commands)を確認する。
