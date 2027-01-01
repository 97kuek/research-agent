# 研究スキル

## プロンプトとスキルの設計

[prompt-engineering](prompt-engineering/SKILL.md) はプロンプトやスキルを作るとき、必要な情報を絞り、例なし・例ありの順で同じ課題を比べる。[架空の比較例](prompt-engineering/references/comparison.md)には採用条件を変えた場合と、測定が足りない場合を含めた。Slack で管理者が修正案の作成を選んだときは、両 CLI が修正用コピー内の同じ手順を参照する。実行できない検証は入力と合格条件を添えて引き継ぐ。

[GitHub の prompt-optimizer](https://github.com/github/awesome-copilot/tree/72b50b3a8e3730d0d4f715cb8202740894414f74/skills/prompt-optimizer) をクローンし、目的と読み手の確認、役割の使い分け、具体的な行動の書き方を日本語で再構成した。[MIT ライセンス](prompt-engineering/LICENSE)を同梱している。再利用する指示では実行時に渡す変数を保つ。例の比較は [OpenAI の指針](https://help.openai.com/en/articles/6654000-best-practices-for-prompt-engineering-with-the-openai-api)、例と資料の区切り方は [Anthropic の指針](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)も参照した。

## 研究の評価と実験設計

[research-evaluation](research-evaluation/SKILL.md) は、研究の相談と実験の終了報告で、今ある結果からどこまで言えるか、もう一つ実験が必要かを考える。過去の比較や本人の決定が結論を左右するときは、同じ研究の実験ノートと Slack の議論をたどる。

| 研究者の相談 | 必要になったときに読む資料 |
| --- | --- |
| 「比較を増やそうか」 | [実験の組み立て方](research-evaluation/references/design.md)で、別の説明を見分けられる比較と、結果によって変わる判断を整理する。 |
| 「この結果で発表できそう？」 | [根拠の確かめ方](research-evaluation/references/evidence.md)で、前回の条件、測った範囲、差のばらつきと合意した基準を照合する。 |

以下の3件をクローンし、研究相談に必要な判断を日本語にまとめた。[各原典の MIT ライセンス](research-evaluation/LICENSE)を同梱している。

- [Linlin Jia の research-critic](https://github.com/jajupmochi/agent-harness/tree/d9d2e0e1f2a3271f7eed65df5922b3a56924afd2/skills/general/research-critic) から、主張を数値と比較条件に戻って確かめる手順と、記録が見つからない場合や食い違う場合の調べ方を取り入れた。
- [jurgendn の research-experimentation](https://github.com/jurgendn/agent-skills/tree/b0cc3a613ad38368f6979b6cf3c5609d3882a5fd/skills/research-experimentation) から、目的に合う比較相手の選び方、個々の工夫の効果を切り分ける対照、実験前に判断基準を決める手順を取り入れた。
- [K-Dense の scientific-critical-thinking](https://github.com/K-Dense-AI/scientific-agent-skills/tree/cf1d86a151032053f89089b79f24642240b754cb/skills/scientific-critical-thinking) から、割り付けや反復の単位、欠測と偏り、結論ごとに根拠の確かさを見直す観点を取り入れた。

査読の観点は、[TMLR](https://www.jmlr.org/tmlr/acceptance-criteria.html) の主張と証拠の対応、[ACL ARR](https://aclrollingreview.org/reviewerguidelines) の比較・評価、[SIGIR](https://www.sigir.org/sigir2022/checklist-to-strengthen-an-ir-paper/) の検索実験の検証を参照した。品質の低下をどこまで許せるかは、[非劣性の検証に関する論文](https://doi.org/10.1145/3726302.3730345)を参考にした。

## 実験の準備

[experiment-setup](experiment-setup/SKILL.md) に、Bot で実験を実行するための測定値の書式、ファイルの保存先、起動条件をまとめた。実験を開始できる研究で、コードの準備や次の実験の提案に使う。

## 先行研究の調査

[literature-review](literature-review/SKILL.md) は Claude Code と Codex が共通で使う。研究チャンネルでは、モデルが必要に応じて `read_research_guide` で手順を読む。スキル名を指定する必要はない。

| 研究者の依頼 | 判断に使う情報 |
| --- | --- |
| 「このテーマは何から読めばいい？」 | 手法の違い、最初に読む論文と該当箇所、まだ答えが分かれている問い |
| 「この実験と同じ比較をした人はいる？」 | 最も近い研究の方法や結果表、比較相手と条件の差、追加実験が必要か |
| 「毎朝、新しい論文を3本まで紹介して」 | 期間内の初出と未紹介の区別、重要な訂正、現在の計画への影響 |

[通常の予定](../../docs/operations.md#実行の条件)と手動の調査、実験終了時の報告で同じスキルを使う。研究全体の紹介履歴は `read_paper_history` の `scope="channel"` で、同じチャンネルの Bot 投稿から文献 ID を取得する。候補を検索しただけでは履歴に残らない。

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

[paper-writing](paper-writing/SKILL.md) は研究の問いと実験の根拠を確かめて、和文・英文の LaTeX 原稿を書く。指定された一段落から既存原稿の改訂まで扱う。研究ごとの用語や書き方は、その作業場の `AGENTS.md`、既存原稿、研究者が選んだ添削例を参照する。先行研究の探索と掲載図の作成には、それぞれ既存のスキルを使う。

| 依頼 | 必要になったときに読む資料 |
| --- | --- |
| この実験で論文に何が書ける？ | [主張と構成](paper-writing/references/writing.md) · 研究の問い、比較条件、主張と根拠の照合 |
| 今ある英語の原稿に表を入れて。引用も確認して | [LaTeX と引用](paper-writing/references/latex.md) · 文献の版、BibTeX、数式、組版と PDF の確認 |
| 別の会議に出したい。何を変える？ | [投稿・査読](paper-writing/references/submission.md) · 公式要件、投稿先の変更、匿名化、査読回答、最終稿 |

[Orchestra Research の ml-paper-writing](https://github.com/Orchestra-Research/AI-Research-SKILLs/tree/773a52944ba4747a18bd4ae9ade53fff041adcbc/20-ml-paper-writing/ml-paper-writing) をクローンし、[MIT ライセンス](paper-writing/LICENSE)を同梱した。研究コードから主張を絞る方法、章立て、引用の裏取り、投稿先の変更、査読者の観点を日本語に再構成した。年ごとの規定と書式は、実際の投稿先の公式資料を使う。テンプレートや外部検索サービスは同梱していない。

補足には次の資料を参照した。研究固有の判断を増やせるよう、定型的な採点、専用の進捗ファイル、固定の章構成は設けていない。

- [Max Simchowitz](https://github.com/msimchowitz/writing-skills/blob/main/for-agents/paper-writing/SKILL.md) と [framing-check](https://github.com/hisazumi/paper-review-skills/blob/main/skills/framing-check/SKILL.md) から、研究の問いと測った対象の対応、本文に残す根拠の選び方。
- [Sheng Jin](https://github.com/jin-s13/ai-research-writing-skill/blob/main/SKILL.md)、[ARIS](https://github.com/wanshuiyin/Auto-claude-code-research-in-sleep/blob/main/skills/paper-claim-audit/SKILL.md)、[K-Dense](https://github.com/K-Dense-AI/scientific-agent-skills/blob/main/skills/scientific-writing/SKILL.md) から、原稿の数値と実験記録の照合、主張の適用範囲、未確認事項の扱い。
- [Academic-paper-revision](https://github.com/ZoeLinUTS/Academic-paper-revision/blob/master/SKILL.md) から、投稿先が近い論文を使った見直しと、既存の LaTeX 原稿を保つ改訂手順。
- [Qiita の論文執筆・学会発表の暗黙知](https://qiita.com/lychee1223_Lab/items/1943231ecbc4fce68268) の1〜12、18〜25、35〜47、52〜55を中心に、略語・数式・引用・著者確認・匿名化・査読対応を整理した。著者順や文章の慣習は分野と研究室の方針を確かめる。

[架空の原稿での比較](../../docs/validation.md#論文の執筆)

## 論文の図

[scientific-figures](scientific-figures/SKILL.md) は最初から論文図を作り、Slack にも同じ図を届ける。図の種類や強調する値は、研究の目的と読者に合わせてモデルが選ぶ。Claude Code と Codex で同じ資料と作図用ツールを使う。作業場へのコピーや Slack でのスキル名の指定は不要。

| 役割 | 使うもの |
| --- | --- |
| 文・表・図を選ぶ | 問いと測定値から見せ方を決める。作図や画像の確認には `read_research_guide` で [scientific-figures](scientific-figures/SKILL.md) を読む。 |
| 比較の方法や投稿先に合わせる | [references/](scientific-figures/references/) の4資料から、必要なものを同じツールで読む。 |
| 測定値から描く | [render.py](scientific-figures/scripts/render.py) でモデルの作図コードを隔離して実行する。画像を見て修正し、採用した版の PNG を添える。同じコードと測定値から掲載幅に合わせた PDF を作れる。 |
| 実験中に図を用意する | [作図と検査](scientific-figures/assets/DESIGN.md) と [描画ライブラリ](scientific-figures/assets/paper/) を使う。実験中に用意した PNG も終了時に画像を確認してから選ぶ。 |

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

研究の問いに合う図の選び方や誤読の点検には、Claus O. Wilke の著者公開版を参照した。[章・節別の確認範囲と反映先](figure-sources.md)は保守用。モデルには上記の各資料から必要なものだけを渡す。

### 配色と手法図

K-Dense の [scientific-visualization](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/scientific-visualization/references/color_palettes.md) から、量・差・周期に応じた配色、岡部・伊藤の配色例と背景との見分け方を[作図と検査](scientific-figures/assets/DESIGN.md#色で何を伝えるか)に取り込んだ。[scientific-schematics](https://github.com/K-Dense-AI/scientific-agent-skills/blob/cf1d86a151032053f89089b79f24642240b754cb/skills/scientific-schematics/references/best_practices.md) の読み順、矢印の意味、接続の照合は[手法図](scientific-figures/references/communication.md#手法図で何が変わるかを見せる)で扱う。

明暗差は画面での確認に W3C の[図形](https://www.w3.org/WAI/WCAG22/Understanding/non-text-contrast.html)と[文字](https://www.w3.org/WAI/WCAG22/Understanding/contrast-minimum.html)の目安を使う。印刷時には実物で線の太さや色の違いを確かめる。

この2スキルは同じ版をクローンし、配色と手法図の判断・点検手順を日本語でまとめた。[MIT ライセンス](K-Dense-LICENSE.md)を同梱している。

## スライド

[slides](slides/SKILL.md) は研究発表、進捗報告、製品紹介や提案の骨子作成から、HTML の編集・点検までを扱う。スライドに載せるグラフや手法図も [scientific-figures](scientific-figures/SKILL.md) で作り、完成図を画像として貼る。

[本人の Slide Craft](https://github.com/97kuek/slide-craft/tree/d67236a60e8ff24df02421efd7a8ad0c78520640/skill/slide-craft) をクローンし、[骨子](slides/references/story.md)・[文章](slides/references/writing.md)・[図表](slides/references/diagrams.md)・[点検](slides/references/review.md)を Slack 向けに整えた。[ラボセミナーの雛形と CSS](https://github.com/97kuek/slide-craft/tree/d67236a60e8ff24df02421efd7a8ad0c78520640/templates/lab-seminar)を単体の [HTML](slides/assets/template.html) にまとめ、見本から[部品](slides/assets/components.html)、build.py から[ブラウザでの表示検査](slides/assets/check.js)を抽出した。[使い方](slides/assets/layout.md)に沿って作業場で使う。専用アプリの起動や外部への公開は不要。

書体は原版と同じ [Noto Sans JP 5.3.0](https://www.npmjs.com/package/@fontsource-variable/noto-sans-jp/v/5.3.0) を使う。同梱の [配布パッケージ](slides/assets/noto-sans-jp-5.3.0.tgz) からフォントと SIL Open Font License を [HTML に埋め込む](slides/scripts/embed_font.py)。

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
- 既定では研究チャンネルの対話、管理者の管理チャンネルでの対話、研究スレッドの定期実行が対象。Slack での対象を絞る場合だけ、冒頭の YAML に次の項目を足す。下の例は研究の対話と実験終了報告で使える。

```yaml
metadata:
  research-agent: research report
```

`research` は研究の対話、`admin` は管理者の対話、`scheduled` は研究スレッドの定期実行、`report` は実験終了報告。`experiment` は新しい実験を提案できる研究の対話と終了報告で使う。週報の自動配信は記録を直接集計し、夜間の棚卸しは専用の指示を使う。操作の権限や承認条件はスキルから変更できない。

**導入前に内容を確認する。** 共通スキルに個別の研究データや秘密情報は入れない。上の指定は Bot が案内する範囲に適用する。開発者が CLI を直接起動したときは各 CLI のスキル機能が使われる。

### 研究フォルダだけで使う場合

作業場固有のスキルは、管理者が確認した版を `work_dir/.agents/skills/<name>/` に置き、`work_dir/.claude/skills/<name>` から相対リンクを張る。[Codex の探索範囲](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)と [Claude Code のリンク対応](https://code.claude.com/docs/en/skills#choose-where-skills-load)を利用する。埋め込みコマンドは Bot の承認フックを通らないため、[実行権限](https://code.claude.com/docs/en/skills#permission-checks-on-injected-commands)を確認する。
