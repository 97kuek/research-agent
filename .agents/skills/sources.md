# 研究スキルの出典と変更点

[使い分けと追加方法](README.md) · [図の原著を章・節ごとに確認した記録](figure-sources.md) · [検証結果](../../docs/validation.md)

## 研究の評価と実験設計

以下の3件をクローンし、研究相談に必要な判断を日本語にまとめた。[各原典の MIT ライセンス](research-evaluation/LICENSE)を同梱している。

- [Linlin Jia の research-critic](https://github.com/jajupmochi/agent-harness/tree/d9d2e0e1f2a3271f7eed65df5922b3a56924afd2/skills/general/research-critic) から、主張を数値と比較条件に戻って確かめる手順と、記録が見つからない場合や食い違う場合の調べ方を取り入れた。
- [jurgendn の research-experimentation](https://github.com/jurgendn/agent-skills/tree/b0cc3a613ad38368f6979b6cf3c5609d3882a5fd/skills/research-experimentation) から、目的に合う比較相手の選び方、個々の工夫の効果を切り分ける対照、実験前に判断基準を決める手順を取り入れた。
- [K-Dense の scientific-critical-thinking](https://github.com/K-Dense-AI/scientific-agent-skills/tree/cf1d86a151032053f89089b79f24642240b754cb/skills/scientific-critical-thinking) から、割り付けや反復の単位、欠測と偏り、結論ごとに根拠の確かさを見直す観点を取り入れた。

査読の観点は、[TMLR](https://www.jmlr.org/tmlr/acceptance-criteria.html) の主張と証拠の対応、[ACL ARR](https://aclrollingreview.org/reviewerguidelines) の比較・評価、[SIGIR](https://www.sigir.org/sigir2022/checklist-to-strengthen-an-ir-paper/) の検索実験の検証を参照した。品質の低下をどこまで許せるかは、[非劣性の検証に関する論文](https://doi.org/10.1145/3726302.3730345)を参考にした。

## 先行研究の調査

### K-Dense との照合

[K-Dense の literature-review](https://github.com/K-Dense-AI/scientific-agent-skills/tree/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review) の12ファイルを確認し、[MIT ライセンス](literature-review/LICENSE)を同梱した。普段は[基本手順](literature-review/SKILL.md)を読み、必要に応じて[検索と検証](literature-review/references/search.md)と[回答例](literature-review/references/examples.md)を参照する。

| 元のファイル | 取り込んだ判断と、用途に合わせた変更 |
| --- | --- |
| [SKILL.md](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/SKILL.md) | 読む順を決め、論点ごとに経緯、相反する結果、残る問いをまとめる手順を補った。 |
| [database_strategies.md](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/references/database_strategies.md) | 分野別の検索先、検索式の調整、初出と登録日の区別を補った。採否は研究の条件と設計で判断する。 |
| [core_workflow.md](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/references/core_workflow.md) | 同じ研究の別報告を追い、書誌・報告・研究を分ける。系統的レビューでの独立判定と、結果ごとの確かさの確認を補った。 |
| [search_and_citation.md](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/references/search_and_citation.md) | 引用元と後続研究の両方をたどる。文献の実在、版、主張を別々に確認する。 |
| [citation_styles.md](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/references/citation_styles.md) | 投稿時に本文と文献一覧を相互に照合する。書式は投稿先の規定を参照する。 |
| [example_workflow.md](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/references/example_workflow.md)・[review_template.md](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/assets/review_template.md) | 調査範囲、採否の件数、限界、出典を残す。長い報告書のひな型は、件数の計算例と短い回答例に置き換えた。 |
| [search_databases.py](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/scripts/search_databases.py)・[verify_citations.py](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/scripts/verify_citations.py) | 検索の記録、件数上限、DOI 照会失敗の扱いを反映した。検索先ごとの接続コードは増やさず、利用可能な検索手段を使う。 |
| [generate_pdf.py](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/scripts/generate_pdf.py)・[generate_schematic.py](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/scripts/generate_schematic.py)・[generate_schematic_ai.py](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/literature-review/scripts/generate_schematic_ai.py) | PDF 作成、外部の画像生成サービス、AI による図の採点は移植対象外。必要な論文図は[作図スキル](scientific-figures/SKILL.md)を使う。 |

実験前に条件を照合する手順は、[Microsoft ResearchStudio の scoop-check](https://github.com/microsoft/ResearchStudio/blob/main/ResearchStudio-Idea/skills/scoop_check/SKILL.md) も参考にした。新規性を点数にせず、確認した条件と残る違いを示す。

## 論文の執筆

[Orchestra Research の ml-paper-writing](https://github.com/Orchestra-Research/AI-Research-SKILLs/tree/773a52944ba4747a18bd4ae9ade53fff041adcbc/20-ml-paper-writing/ml-paper-writing) をクローンし、[MIT ライセンス](paper-writing/LICENSE)を同梱した。研究コードから主張を絞る方法、章立て、引用の裏取り、投稿先の変更、査読者の観点を日本語に再構成した。年ごとの規定と書式は、実際の投稿先の公式資料を使う。テンプレートや外部検索サービスは同梱していない。

補足には次の資料を参照した。研究固有の判断を増やせるよう、定型的な採点、専用の進捗ファイル、固定の章構成は設けていない。

- [Max Simchowitz](https://github.com/msimchowitz/writing-skills/blob/main/for-agents/paper-writing/SKILL.md) と [framing-check](https://github.com/hisazumi/paper-review-skills/blob/main/skills/framing-check/SKILL.md) から、研究の問いと測った対象の対応、本文に残す根拠の選び方。
- [Sheng Jin](https://github.com/jin-s13/ai-research-writing-skill/blob/main/SKILL.md)、[ARIS](https://github.com/wanshuiyin/Auto-claude-code-research-in-sleep/blob/main/skills/paper-claim-audit/SKILL.md)、[K-Dense](https://github.com/K-Dense-AI/scientific-agent-skills/blob/main/skills/scientific-writing/SKILL.md) から、原稿の数値と実験記録の照合、主張の適用範囲、未確認事項の扱い。
- [Academic-paper-revision](https://github.com/ZoeLinUTS/Academic-paper-revision/blob/master/SKILL.md) から、投稿先が近い論文を使った見直しと、既存の LaTeX 原稿を保つ改訂手順。
- [Qiita の論文執筆・学会発表の暗黙知](https://qiita.com/lychee1223_Lab/items/1943231ecbc4fce68268) の1〜12、18〜25、35〜47、52〜55を中心に、略語・数式・引用・著者確認・匿名化・査読対応を整理した。著者順や文章の慣習は分野と研究室の方針を確かめる。

[架空の原稿での比較](../../docs/validation.md#論文の執筆)

## 論文の図

[図の種類・目的別の資料](scientific-figures/references/) · [作図と検査](scientific-figures/assets/DESIGN.md)

### 参考図と投稿用の書式

| 参照先 | 取り込んだこと |
| --- | --- |
| [AgentFigureGallery 軽量版](https://github.com/Dsadd4/AgentFigureGallery/tree/53fbfa2c566bcf577fc7944184709a0f8b798e71/assets/packs/minimal) | 284候補のうち画像が異なる86点を確認し、[29例を問い別に整理](scientific-figures/references/gallery.md)。参考図は手元で見る。好みは本人の既存のメモリーを使う。 |
| [SciencePlots](https://github.com/garrettj403/SciencePlots/tree/b9b16959570bd2fbc9ff5118bacc423c3bddd592/src/scienceplots/styles) | Nature・IEEE 向けの目盛り、書体、線種を [paper.style](scientific-figures/assets/paper/__init__.py) に取り込んだ。追加パッケージや TeX は不要。 |
| [nature-figure](https://github.com/Yuan1z0825/nature-skills/tree/912dda8ff4c4fed4f1518a52504cb903bd3c83eb/skills/nature-figure) | [小図の選び方](scientific-figures/references/comparisons.md#複数パネルの図)に、各図が結論に加える根拠の点検を取り入れた。 |

[ライセンスと変更点](scientific-figures/THIRD_PARTY_NOTICES.txt) · [参考図の出典と利用条件](https://github.com/Dsadd4/AgentFigureGallery/blob/53fbfa2c566bcf577fc7944184709a0f8b798e71/THIRD_PARTY_ATTRIBUTION.md)

参考図の画像を手元でも開く場合は、初回に次を実行する。画像がなくても問い別の表を読める。

```sh
dest="$HOME/.cache/research-agent/AgentFigureGallery/53fbfa2"
git clone --filter=blob:none --no-checkout --single-branch https://github.com/Dsadd4/AgentFigureGallery.git "$dest" &&
  git -C "$dest" restore --source=53fbfa2c566bcf577fc7944184709a0f8b798e71 --worktree -- assets/packs/minimal LICENSE THIRD_PARTY_ATTRIBUTION.md
```

### クローン元から引き継いだもの

[bigohofone/paper-figure-skill](https://github.com/bigohofone/paper-figure-skill/tree/c814b23db96e8bdbd83b676b04f95fc227083137) をクローンし、研究の用途に合わせて次の内容を日本語に翻案した。[MIT ライセンス](scientific-figures/LICENSE)と [Inter のフォントライセンス](scientific-figures/assets/paper/Inter-LICENSE.txt) を同梱している。

| 元の手順・機能 | Research Agent での扱い |
| --- | --- |
| 調査、計画、作図、実行、確認 | [研究の問いから決める](scientific-figures/SKILL.md)。実験を始める前に問いを残し、結果から主張を再検討する。 |
| 棒・円・レーダー・複数パネル | [比較と内訳](scientific-figures/references/comparisons.md)。校正図、条件の対応、共通の軸と凡例を含む。 |
| 折れ線・積み上げ面・散布図・等高線・ヒートマップ | [推移と関係](scientific-figures/references/relationships.md)。PR 曲線の階段は再現率の順序に合わせ、面積を報告値と照合する。 |
| 箱ひげ・誤差棒・ヒストグラム・バイオリン | [分布とばらつき](scientific-figures/references/distributions.md)。個々の値と要約の重ね方、反復数に応じた統計量を含む。 |
| 配色、文字、余白、図の検査 | [掲載用の設定と実行例](scientific-figures/assets/DESIGN.md) と [描画ライブラリ](scientific-figures/assets/paper/) を同梱。日本語フォント、背景との明暗差の計算、誤差棒の見分けやすさの検査を加えた。 |
| 投稿先と強調の決定 | 寸法は対象年の公式資料で確かめる。強調する対象は問いに合わせ、提案手法の優位を仮定しない。 |
| 構成図と処理の流れ | [アーキテクチャ図](scientific-figures/references/architecture.md)に原著8本の例をまとめた。手法の資料から描き、各経路を実装と照合する。[Marshall らの設計指針](https://arxiv.org/pdf/2008.12566#page=47)も参照した。 |
| Research Agent での追加 | [論文の図表](scientific-figures/references/communication.md) で手法図、比較例、キャプションも扱う。[実験終了時](../../docs/operations.md#実験の図を論文に使う)は実験が作った図を確認して選ぶか、実測値から直接描く。 |

更新時は元の [描画テスト](https://github.com/bigohofone/paper-figure-skill/blob/c814b23db96e8bdbd83b676b04f95fc227083137/test_paper.py) と [作図例](https://github.com/bigohofone/paper-figure-skill/tree/c814b23db96e8bdbd83b676b04f95fc227083137/examples/chart-types) を同じ環境で比べる。警告文の照合は日本語に合わせる。モデルの評価では図の見た目に加え、必要な資料を参照できたか、比較した値と分母が合うかを確かめる。

読者の問いに応じた情報の選び方は Rougier らの [Ten Simple Rules for Better Figures](https://doi.org/10.1371/journal.pcbi.1003833) を参考にした。例は[論文の図表](scientific-figures/references/communication.md)を参照。

研究の問いに合う図の選び方や誤読の点検には、Claus O. Wilke の著者公開版を参照した。[章・節別の確認範囲と反映先](figure-sources.md)は保守用。モデルには作図資料から必要なものだけを渡す。

### 配色と手法図

K-Dense の [scientific-visualization](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/scientific-visualization/references/color_palettes.md) から、量・差・周期に応じた配色、岡部・伊藤の配色例と背景との見分け方を[作図と検査](scientific-figures/assets/DESIGN.md#色で何を伝えるか)に取り込んだ。[scientific-schematics](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/scientific-schematics/references/best_practices.md) の読み順、矢印の意味、接続の照合は[手法図](scientific-figures/references/communication.md#手法図で何が変わるかを見せる)で扱う。

明暗差は画面での確認に W3C の[図形](https://www.w3.org/WAI/WCAG22/Understanding/non-text-contrast.html)と[文字](https://www.w3.org/WAI/WCAG22/Understanding/contrast-minimum.html)の目安を使う。印刷時には実物で線の太さや色の違いを確かめる。

K-Dense の2スキルは同じ版をクローンし、配色と手法図の判断・点検手順を日本語でまとめた。[MIT ライセンス](K-Dense-LICENSE.md)を同梱している。

## 学会ポスターと研究発表の見やすさ

名古屋大学高等教育研究センター『研究を視覚的に伝える　学術情報デザインの基礎』増補改訂版（2016年、第2版）を参考に、研究発表の判断と点検に使う手順を作成した。ページは冊子のノンブル。

| 本文 | 取り入れた判断 |
| --- | --- |
| pp. 6–16、18–29 | [学会ポスター](conference-poster/SKILL.md)で、会場の視線、段組み、情報のまとまり、強調、文字の読みやすさを確認する。 |
| pp. 32–41 | [図表の確認](scientific-figures/references/communication.md)で、比較条件を追う線・ラベル、写真の境界と縮尺、図単独での説明を照合する。 |
| pp. 44–52 | [スライドの点検](slides/references/review.md)で、投影時の読み順、情報量、画面を切り替えたときの位置を確認する。 |

## スライド

[「良い発表をするために」](https://www.graco.c.u-tokyo.ac.jp/labs/morihata/presentation_memo.htm)を参考に、[導入とページのつながり](slides/references/story.md)、[発表練習からの見直し](slides/references/review.md#発表練習を資料に生かす)、[図の投影時の確認](scientific-figures/SKILL.md#何を渡すか)をまとめた。

[本人の Slide Craft](https://github.com/97kuek/slide-craft/tree/d67236a60e8ff24df02421efd7a8ad0c78520640/skill/slide-craft) をクローンし、[骨子](slides/references/story.md)・[文章](slides/references/writing.md)・[図表](slides/references/diagrams.md)・[点検](slides/references/review.md)を Slack 向けに整えた。[ラボセミナーの雛形と CSS](https://github.com/97kuek/slide-craft/tree/d67236a60e8ff24df02421efd7a8ad0c78520640/templates/lab-seminar)を単体の [HTML](slides/assets/template.html) にまとめ、見本から[部品](slides/assets/components.html)、build.py から[ブラウザでの表示検査](slides/assets/check.js)を抽出した。[使い方](slides/assets/layout.md)に沿って作業場で使う。専用アプリの起動や外部への公開は不要。

書体は原版と同じ [Noto Sans JP 5.3.0](https://www.npmjs.com/package/@fontsource-variable/noto-sans-jp/v/5.3.0) を使う。同梱の [配布パッケージ](slides/assets/noto-sans-jp-5.3.0.tgz) からフォントと SIL Open Font License を [HTML に埋め込む](slides/scripts/embed_font.py)。

## プロンプトとスキルの設計

松尾研究所テックブログの[「暗黙知をAIで言語化する」](https://zenn.dev/mkj/articles/2a126f37f30b4a)を参考に、本人の選択から好みと適用範囲を確かめる方法を[プロンプト設計](prompt-engineering/SKILL.md)と[図の比較](scientific-figures/references/gallery.md)に取り入れた。

[GitHub の prompt-optimizer](https://github.com/github/awesome-copilot/tree/72b50b3a8e3730d0d4f715cb8202740894414f74/skills/prompt-optimizer) をクローンし、目的と読み手の確認、役割の使い分け、具体的な行動の書き方を日本語で再構成した。[MIT ライセンス](prompt-engineering/LICENSE)を同梱している。再利用する指示では実行時に渡す変数を保つ。例の比較は [OpenAI の指針](https://help.openai.com/en/articles/6654000-best-practices-for-prompt-engineering-with-the-openai-api)、例と資料の区切り方は [Anthropic の指針](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)も参照した。
