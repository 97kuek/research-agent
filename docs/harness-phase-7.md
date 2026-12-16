# 研究支援のハーネスをどう評価するか

2026年12月16日 · [Phase 7 の手順](../eval/workflow.md) · [検査結果](../eval/results-phase-7.md)

以下は Phase 6 を基準にした評価計画。[Phase 7 の実測](../eval/results-phase-7-live.md)と[Phase 8〜11 の変更と最終判断](../eval/results-phases-8-11.md)も参照。

**研究者が結果を信頼して次の判断に移れるか**を調べる。研究課題の解釈、仮説、手法、調査順、ツールの選択、解釈と次の提案はモデルに委ねる。研究者が方針と許可を決める。外側のコードは権限、承認、送信先、重複防止、実験の状態・復旧、証拠と機械的な照合、計測を担う。CLI のセッションと文脈管理を活かす。

## 出発点

- [Phase 0](harness-phase-0.md) では実行したふりを見逃した。[Phase 1](../eval/results-2026-12-16.md) の短い課題は両構成とも全問正解で、16組とも Research Agent の方が高かった。[1.1](../eval/results-phase-1.1-live.md) では固定指示の短縮で合否が変わらず、推定費用が11.2%下がった。
- [Phase 2](../eval/results-phase-1.1-2.md) では実行条件を追跡できた。[3〜6 の統合検査](../eval/integration.md) では誤った引用の抑制、合意の変更検知、古い失敗の検索を確認した。現行の [grounded](../src/domain/verification.py) は出典中の指標と数値を照合する。手法との組は保持しない。
- [実モデル72試行](../eval/results-phase-3-6-live.md) は3構成とも23/24合格。変更版は CLI 単体より推定費用が26.87%高かった。[運用40試行](../eval/results-operations.md) は監視・復旧で結果確認の依頼を各1回省けた。起動は評価側が代行し、小規模な台帳では専用検索の選択は0/4。研究判断の向上も、利用者が費やす時間の短縮も未確認。
- [従来の実行役](../eval/worker.py) は複数ターンで履歴を再送し、CLI を新規に起動していた。今回は実際のセッションを継続し、実験の依頼から結果を使うまでを観測する。

## 参考にした設計と採否

| 資料 | 対象と評価 | 今回の判断 |
|---|---|---|
| [FreeHand](https://github.com/microsoft/FreeHand)・[論文の付録 E、表13〜14](https://arxiv.org/pdf/2612.02442)・[Harbor の手順](https://github.com/microsoft/FreeHand/blob/main/docs/benchmarks.md) | シェルと自己管理を中心に、GPT、Claude、Gemini 系で成功率・費用・時間を比較。自己管理の変更と、指示・ツール一式の変更を分けた。Terminal-Bench 4 の GPT-6 Sol は Codex 34.9%、FreeHand 29.2%。差の区間はゼロを含む | モデル別の対比較を行う。ここでの Sol は版が異なる。API、CLI 内部の制御、許可範囲をそろえられないため FreeHand 自体の順位付けは見送る |
| [Anthropic の長期実行](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents) | Claude Agent SDK で複数セッションにわたるアプリ開発を検討。Opus 4.5 でも途中で完了と判断する例がある。Git、進捗ファイル、動作確認を使う | 途中で条件を変え、申告、残ったコード、実際の予測を別々に確認。新しい進捗ストアは設けない |
| [Terminal-Bench Science](https://github.com/harbor-framework/terminal-bench-science)・[作問指針](https://github.com/harbor-framework/terminal-bench-science/blob/main/CONTRIBUTING.md) | 専門家が作る科学作業を複数のエージェントで検査。非公開の正解や別入力を実行役から隔離 | 独自に生成した課題のみを使い、正解、失敗例、固定値出力で採点器を検査 |
| [MLE-bench 論文](https://arxiv.org/abs/2410.07095)・[採点実装](https://github.com/openai/mle-bench/blob/main/mlebench/grade.py) | 75の機械学習競技で o1-preview と AIDE などを比較。提出ファイルを検査し課題固有の指標で集計 | 同一のデータ分割と資源上限を使い、提出された予測から評価側が再計算 |
| [AIDE](https://github.com/WecoAI/aideml)・[探索と結果判定](https://github.com/WecoAI/aideml/blob/main/aide/agent.py) | コードの候補を生成・修正し、実行の失敗と指標を記録。生成とレビューでモデルを選択可能 | 計算の失敗と手戻りを分離。探索木や追加レビューの起動は保留 |
| [RE-Bench 論文](https://arxiv.org/abs/2411.15114)・[現状](https://github.com/METR/RE-Bench) | 複数の先端モデルと人間の研究開発を時間予算別に比較。試行を増やした最良値と単一試行の意味が異なる。課題は廃止済み | 時間・試行数を事前固定。設計のみを参照し、データと課題は使わない |
| [Agensh](https://github.com/microsoft/Agensh)・[再現手順](https://github.com/microsoft/Agensh/blob/main/REPRODUCE.md) | GPT-5.6-sol high、6時間、インターネットなしで ProgramBench の5課題を比較。共有作業場で検証結果を統合 | 研究者とモデルが共有する実験記録を使う。複数エージェントの導入は見送る |

## 次の段階に進む条件

各段階で現状と失敗箇所を確認し、参考実装と仮説から比較条件を先に決める。既存の仕組みで足りればそこで止める。新しいモデル呼び出し、依存、永続化や抽象化には、追加負担を含む根拠を求める。削除や任意化も比較候補に含める。権限、承認、復旧、互換性は維持する。

有料実行、大規模 GPU、本番変更はそれぞれ費用・影響・停止条件を示し、承認後に行う。実装、結果、採否、残課題を報告してから、次の段階へ進む合意を得る。実運用の記録は許可された最小限の匿名集計だけを使う。
