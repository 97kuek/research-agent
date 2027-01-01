---
name: slides
description: ゼミ・最終報告・学会・製品紹介や提案の骨子、スライドの作成・修正・点検に使う。標準の HTML は lab-seminar。
---

# スライドを作る

**研究発表では、当初の問いにどこまで答えたかを軸にする。** 骨子や結論を決めるときは、利用できれば [research-evaluation](../research-evaluation/SKILL.md) で主張を左右する比較を確認する。持ち時間と聞き手の予備知識に合わせる。

| 依頼 | 進め方 |
| --- | --- |
| 骨子だけ | [話の組み立て](references/story.md)に沿って、各ページの見出し、要点一文、根拠を並べて返す。 |
| 新しい資料 | 標準は Slide Craft の `lab-seminar`。[雛形](assets/layout.md)の `template.html` を複製し、表紙、黒い見出しと下線、直下の要点、本文、ページ番号は元の CSS と部品を使う。本人が別の様式を指定したらそちらを優先する。 |
| 既存の資料 | 指定された箇所を直す。図だけなら、本文・配置・画像の枠を保って図を差し替える。 |
| 点検だけ | [点検リスト](references/review.md)に沿って、話の筋、根拠、読みやすさの順に該当ページと直し方を返す。 |

Slack では `read_research_guide` の `topic` に `slides/assets/layout.md` を指定すると雛形の場所が分かる。構成は[話の組み立て](references/story.md)、原稿は[文章と文字](references/writing.md)で確かめる。要点だけを順に読んで話がつながり、各ページの根拠がその一文を支えるようにする。

## 図を作って配置する

[図表の使い分け](references/diagrams.md)で、どの比較を見せるか決める。数値の照合には表を使う。グラフと手法図は次のように用意する。

1. 骨子の各図に、条件と出典が合う完成画像を割り当てる。新しく描く図や直す図は、背景の模式図や処理の流れも含め、ページを組む前に [scientific-figures](../scientific-figures/SKILL.md) で作る。Slack の `topic` は `scientific-figures`。配色・出力の手順と、手法図ならアーキテクチャ図の手順まで読む。
2. 掲載幅で確認した完成PNGを `figure.fig` 内の `img` にそのまま埋め込む。HTML は配置、見出し、説明を担う。投影時に読みにくければ配置を広げるか、作図元で直して画像を差し替える。

## 仕上げ

HTML に Noto Sans JP を埋め込む。標準様式では `assets/check.js` の検査枚数と骨子の枚数を照合する。[点検リスト](references/review.md)で全ページの画像を見て、直した箇所と前後を見直す。

Slack で添付先が指定されたら、完成版だけを今回の添付先に置く。成果物の名前と枚数を伝え、本人に見て判断してほしい点や未確認の出典はページ番号を添える。
