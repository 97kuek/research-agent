---
version: alpha
name: 研究図版
description: 実際の掲載寸法で、研究者がひと目で根拠を確かめられる図を作る。
colors:
  # Tableau 10 (Tableau's default palette since 2016), in its own order; its red is ours, its grey neutral
  series-1: "#4E79A7"  # blue, L* 50
  series-2: "#F28E2B"  # orange, L* 68
  series-3: "#E15759"  # red, L* 56
  series-4: "#76B7B2"  # teal, L* 70
  series-5: "#59A14F"  # green, L* 60
  series-6: "#EDC948"  # yellow, L* 82
  series-7: "#B07AA1"  # purple, L* 58
  series-8: "#FF9DA7"  # pink, L* 75
  series-9: "#9C755F"  # brown, L* 53
  ours: "{colors.series-3}"
  neutral: "#BAB0AC"  # grey, L* 73
  reference: "{colors.series-6}"  # reference lines: previous SOTA, baseline score, threshold, diagonal
  ink: "#000000"
  paper: "#FFFFFF"  # the page: marker edges, legend fill
typography:
  tick-label:
    fontFamily: Inter
    fontSize: 5pt
  tick-label-text:
    fontFamily: Inter
    fontSize: 7pt
  label:
    fontFamily: Inter
    fontSize: 7pt
  legend:
    fontFamily: Inter
    fontSize: 7pt
  value-label:
    fontFamily: Inter
    fontSize: 7pt
    fontWeight: 400
  title:
    fontFamily: Inter
    fontSize: 7pt
    fontWeight: 400
  value-label-small:
    fontFamily: Inter
    fontSize: 5pt
spacing:
  layout-pad: 0in
  canvas-pad: 0in
  panel-gap: 5%
  legend-gap: 0.25in
  title-pad: 4pt
  label-pad: 1pt
  tick-pad: 1pt
  data-margin: 0.125in
components:
  tick:
    size: 2pt
    minor-size: 1pt
    spacing: 0.25in
  panel:
    height-xs: 1in
    height-s: 1.5in
    height-m: 2in
    height-l: 2.5in
    height-xl: 3in
  grid:
    color: "{colors.ink}"
    opacity: 0.1
  line:
    width: 1pt  # the one line weight; every other line is a multiple of it, by role (Shapes)
    data: 1
    compared: 1
    outline: 1
    context: 0.5
  marker:
    size: 3  # × line.width
    highlight-size: 6  # × line.width: points of interest, and points read on a color scale
    edge: "{colors.paper}"
    highlight-edge: "{colors.ink}"  # dark, so the lightest shades stand apart from the paper
  box:
    color: "{colors.ink}"  # box plot outline, whiskers, caps, median and outliers
  frame:
    lighter: 0  # legend frame: `neutral` this many stops lighter
  legend:
    fill: "{colors.paper}"
    handle-length: 1.5  # this and below in legend font sizes
    handle-text-pad: 0.5
    column-spacing: 1
    label-spacing: 0.25
    border-pad: 0.3
    border-axes-pad: 0.25
  series:
    order: [series-1, series-2, series-4, series-5, series-6, series-7, series-8, series-9]  # equal terms: Tableau order, ours skipped
  shades:
    stop: 12  # L* one lightness stop moves (shift_lightness)
    step: 18  # L* between neighbouring make_shades shades: apart in grayscale
    lightest: 90  # L* range make_shades stays in; a color's darkest shade is the color itself
    darkest: 15
  part-colors:
    order: [series-1, series-5, series-4, series-6, series-2, series-7, series-9, series-3, series-8]  # make_part_colors: the first four ≥10 L* apart, then neighbours
  colormap:
    # as Tableau's default continuous palettes: "Blue", and "Orange-Blue Diverging"
    sequential: "{colors.series-1}"  # low values light, high dark: cmap="paper" (the default)
    negative: "{colors.series-2}"  # signed values below zero: cmap="paper-diverging"
    positive: "{colors.series-1}"  # above zero
    lightest: 95  # L* at the low end, and at zero of the diverging map
    darkest: 20  # L* at the high end, and at both ends of the diverging map
  colorbar:
    width: 0.1in
    gap: 0.05in
---

# 作図と検査

## 元データから再現できる形にする

- 既存の作図コードと原稿の指定を確認する。元データの場所、条件、実験のキー、どの値を使ったか、計算手順がたどれるように、作業場に図ごとの作図コードを残す。公開ファイルから非公開の識別子を外す。
- 元ファイルを読み込んで値と注記を計算する。数値や順位を手で写さない。報告する「差」は同じ評価条件で引く。率の差はポイント、相対変化は基準値を明記した百分率。元の値で計算し、単位、丸め、表示精度をそろえる。
- 本文とキャプションで使う数値は補足も含めてコードで出力する。例えば「全対象で改善」なら、対象がそろい、対ごとの差が全て改善の向きかを確かめる。範囲と件数は同じ差から計算する。最大値と最終値、学習経過と独立試行を区別する。計算と主張が合わなければ主張を直す。

## 実寸と配置

- TeX の一段幅は `\columnwidth`、段抜きは `\textwidth`。TeX の pt は 72.27 で割り、25.4 を掛けて mm に直す。Matplotlib の幅は mm を 25.4 で割ってインチにする。投稿規定が優先。テンプレートが求める最小文字サイズを凡例、目盛り、注記にも適用する。
- 印刷時の幅で描く。軸には量と単位、凡例には条件を書く。同じ変数は図をまたいで同じ色、記号、順序を使う。色だけに頼らず線種や形を変える。基準との差を見せるなら基準を明示し、どの手法も同じ尺度で比べる。
- 図を分けるときは共通の範囲と凡例を使い、同じ比較を縦または横にたどれるようにする。一系列だけなら軸名か説明文で足りる。凡例が観測点を隠す場合は外に移す。込み入ったときは、問いに不要な注記を説明文に移す。比較に必要な情報が収まらなければ分割や段抜きを試す。
- `paper.finalize_figure` の高さ指定は XS、S、M、L、XL がそれぞれ 1、1.5、2、2.5、3 インチ。SQ は正方形。小さな縦の差を見せるときは高さを確保する。比較するパネルには同じ高さを使う。

## 同梱の描画ライブラリを使う

`assets` を Python の探索先に加え、`import paper` で配色と掲載用のスタイルを読む。Slack では `read_figure_guide` が実行環境と場所を返す。次は、同じ評価対象について手法別の処理時間と正解率を記録した CSV を読む例。原稿に合わせて列名、掲載幅、フォントを選ぶ。

```python
import csv
import sys
from pathlib import Path

assets, source, width_mm, output = sys.argv[1:]
sys.path.insert(0, assets)
import paper
import matplotlib.pyplot as plt

with Path(source).open(encoding="utf-8") as f:
    rows = list(csv.DictReader(f))
fig, ax = plt.subplots(figsize=(float(width_mm) / 25.4, 2), layout="constrained")
for row in rows:
    ax.plot(float(row["latency_ms"]), float(row["accuracy_pct"]), "o", label=row["method"])
ax.set(xlabel="処理時間 (ms)", ylabel="正解率 (%)")
ax.legend()
paper.finalize_figure(fig, ax, height="M")
fig.savefig(output)
```

- `paper.series_colors` は同列の比較、`paper.make_shades` は同じ量の段階、`paper.make_part_colors` は構成比に使う。`paper` は量の大小を表す配色、`paper-diverging` は正負のある差に使う配色。正負の基準をどこに置いたかを示す。
- 系列に `label=` を付けると線種や色の区別を検査できる。値の注記には `gid="value-label"` を使うと枠内に収まるよう調整される。
- `paper.finalize_figure` は軸や凡例を配置し、図からはみ出す文字、文字同士やデータとの重なり、区別しづらい系列を検査する。警告を読み、該当箇所を確認して直す。自動調節後も文字が投稿先の下限を満たすか確かめる。
- 線や文字の図は指定に合えばベクトル PDF とし、確認用に PNG を出す。掲載幅を変えてしまう自動切り詰めを避ける。出力後に PDF のページ幅とフォントの埋め込みを調べる（例 `pdfinfo`、`pdffonts`）。実寸、白黒、最終原稿で見て、記号、凡例、差の大きさ、図の説明が読めるかを確かめる。確認できなかった項目は区別して伝える。
