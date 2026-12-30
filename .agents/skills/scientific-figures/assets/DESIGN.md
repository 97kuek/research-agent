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
- 値、順位、注記は元データから計算する。同じ評価条件で測った値の差を報告する。率の差はポイント、相対変化は基準値を明記した百分率。元の値で計算し、単位、丸め、表示精度をそろえる。
- 本文とキャプションで使う数値は補足も含めてコードで出力する。例えば「全対象で改善」なら、対象がそろい、対ごとの差が全て改善の向きかを確かめる。範囲と件数は同じ差から計算する。最大値と最終値、学習経過と独立試行を区別する。計算と主張が合わなければ主張を直す。

測定値と集計の処理を、配色・文字・出力寸法の設定から分ける。データを差し替えて同じ集計ができるか確認する。表示位置をランダムにずらす場合など、同じ見た目も必要なら乱数の生成法とシード、フォント、ライブラリの版を残す。手直しも記録する。

## 尺度と配色を決める

- 図の一点から、元の行と各列に戻れるか試す。数値の試行 ID は分類として扱う。表示範囲の外に消える点や区間があれば、全体を示す図を添えるか、範囲と省略した件数を明記する。
- 棒の長さや塗った面積が量を表すならゼロを起点にする。縦軸を絞るなら点や塗りのない線も試す。件数を円の面積で示すなら半径は件数の平方根に比例させる。ライブラリが受け取る値が面積か直径かを確認する。
- 正の倍率を比べるなら1倍の両側で0.5倍と2倍が等距離になる対数軸が使える。目盛りに元の値と単位を残す。先に対数に変換した値を描くなら底も示す。ゼロや負の値を含むときは、全ての値を示せる軸を選ぶか、該当する値を別に示す。

投稿規定と原稿の既存の配色を優先する。新しく決めるときは同梱の Tableau 10 を使う。何を比べるかに応じて配色を決め、同じ比較では手法図でもグラフでも色を引き継ぐ。例えば、手法を色分けした図の次にモデルを比較するなら、モデルごとに色と記号を決めて凡例に書く。別の図で使った色も、対応が明確なら再び使える。

- **対等な比較**　`paper.series_colors` の青、橙、青緑、緑の順に使う。例えば青の丸と橙の四角で対等な2系列を示す。点とその区間は同じ色にし、白黒でも形や線種で追えるようにする。
- **提案手法を強調する比較**　提案手法は赤（`paper.colors["ours"]`）、比較対象は灰色（`paper.colors["neutral"]`）を候補にする。ほかの値も読める濃さを残す。
- **同じ手法の設定違い**　順序のある設定は同系色の濃淡（`paper.make_shades`）で示す。量は明暗が順に変わる色、基準との差は同じ大きさの正負が同程度に目立つ色を使う。

## 図のどこに値を書くか

- 結果を比べる図では、結論を確かめる値を比較した位置に添える。複数の系列で条件が共通なら、条件名を一度書き、同じ条件の点を並べる。学習中の損失など、経過を追う図は線の形を見せる。学習曲線で最終成績を比べるなら、共通の評価時点だけに値を置く。
- 引用値は出典の桁を保つ。計算値は同じ指標で桁をそろえる。小さな値がゼロに見えたら、単位を変えるか指数表記にする。差や順位は丸める前に計算し、表示上同点になる場合は測定精度の範囲で桁を増やすか、差を別に示す。
- 手法、計算量、評価条件をそれぞれ何で見分けるか決める。例えば計算量を濃淡で示すと、白黒印刷で別の手法と紛らわしくなる。手法は線種や記号、評価条件は小図に分ける。

## 実寸と配置

既存の図を使う場合も、掲載時の文字サイズを「元の文字サイズ × 掲載幅 ÷ 元の図幅」で確かめる。例えば幅300 mmで12 ptの文字は、85 mmに縮めると3.4 ptになる。掲載幅で描き直し、混み合う説明はキャプションに移す。

- TeX の一段幅は `\columnwidth`、段抜きは `\textwidth`。TeX の pt は 72.27 で割り、25.4 を掛けて mm に直す。Matplotlib の幅は mm を 25.4 で割ってインチにする。投稿規定が優先。テンプレートが求める最小文字サイズを凡例、目盛り、注記にも適用する。
- 印刷時の幅で描く。軸には量と単位、凡例には条件を書く。同じ変数は図をまたいで同じ色、記号、順序を使う。色だけに頼らず線種や形を変える。基準との差を見せるなら基準を明示し、どの手法も同じ尺度で比べる。
- 一系列だけなら軸名か説明文で足りる。複数の系列は図を目で追う順に凡例を並べる。`ax.legend()` で位置を任せ、点を隠すときは枠外に移す。設定名が繰り返されるときは `paper.add_legend_rows(ax, [("深さ", handles, [2, 4, 8])])` のように共通の語を一度だけ書く。
- 窮屈なら軸や凡例を共有し、向きを変えるか段抜きや分割を試す。数値が一部しか入らないときは、同じ種類の値をまとめてキャプションか表に移す。図を分けても同じ比較を縦か横にたどれるようにする。
- 近い値や軸の端で記号が重なるときは、測った位置を保ち、記号の大きさ、余白、図の高さを調整する。代表値と基準線や区間の端が重なる場合も、両方をたどれるか確かめる。比較するパネルには同じ高さを使う。`paper.finalize_figure` の高さ指定は XS、S、M、L、XL がそれぞれ 1、1.5、2、2.5、3 インチ。SQ は正方形。
- 判断基準には基準線を、離れた値の照合には主目盛りから薄い補助線を引く。凡例が測定点に見えたら枠外に出す。棒と隙間や小図の境界を見失う場合は淡い塗りを試す。
- 書き出した図を掲載幅と縮小表示で開き、目盛りと注記を読む。凡例の記号を図中で探し、向きや塗りまで合うか確かめる。日本語は同梱設定の IPAexGothic を使える。欠けた文字があればフォントを修正して出力し直す。白黒表示では明度を、利用可能なローカルの色覚シミュレーションでは隣の系列を識別できるかを確かめる。実際に確認した点と、確認が残る点を分けて伝える。

## 同梱の描画ライブラリを使う

**Slack の終了報告**　`render_figure` では、渡された `metrics` を使い、用意された `fig` に描く。`paper` は読み込み済みで、保存は自動。警告は作図した画像を点検する手掛かりとして使う。

**研究フォルダでの作図**　`assets` を Python の探索先に加え、`import paper` で配色と掲載用のスタイルを読む。`read_research_guide` で実行環境と場所を確認できる。

以下は研究フォルダで CSV を読む例。同じ対象で測った処理時間と正解率を手法ごとに一行ずつ記録している。原稿に合わせて列名、掲載幅、文字サイズ、記号を選ぶ。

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
width = paper.width_inches(float(width_mm), dpi=300 if Path(output).suffix == ".png" else None)
size = 8
plt.rcParams.update({"font.size": size, "legend.fontsize": size, "axes.labelsize": size,
                     "xtick.labelsize": size, "ytick.labelsize": size})
fig, ax = plt.subplots(figsize=(width, 2), layout="constrained")
markers = ("o", "s", "^", "D", "v", "P", "X")
if len(rows) > len(markers):
    raise ValueError("手法を区別できる記号を追加するか、図を分けてください。")
for row, marker in zip(rows, markers):
    ax.plot(float(row["latency_ms"]), float(row["accuracy_pct"]), marker, label=row["method"])
ax.set(xlabel="処理時間 (ms)", ylabel="正解率 (%)")
ax.legend()
paper.finalize_figure(fig, ax, height="M")
fig.savefig(output, dpi=300, facecolor="white")
```

- PNG では保存後の横幅を画素数で確認する。例えば 85 mm・300 dpi なら最低 1,004 px。上の `paper.width_inches` は PNG の端数を切り上げ、PDF では指定した掲載幅を保つ。
- `paper.series_colors` は同列の比較、`paper.make_shades` は同じ量の段階、`paper.make_part_colors` は構成比に使う。`paper` は量の大小を表す配色、`paper-diverging` は正負のある差に使う配色。正負の基準をどこに置いたかを示す。
- 白黒での区別を検査できるよう、凡例を別に作る場合も線・点・棒を描くたびに `label=系列名` を渡す。繰り返す名前は凡例で一つにまとめる。値の注記は `gid="value-label"` で枠内に収めやすくなる。
- 軸、凡例、カラーバーを置いてから `paper.finalize_figure(fig, axes)` に全パネルを渡す。縦横比の自動調整には `aspect="auto"` を使う。正方形の比較図なら `height="SQ"`。軸の範囲や目盛り、文字の重なりと見切れを見直す。混み合うと文字が5 ptまで縮む場合がある。投稿先の下限を割ったら配置を変えて再出力する。
- 指定幅を保つには通常の `savefig` で保存する。`bbox_inches="tight"` は余白とともにページ幅も変える。出力した PDF の幅を `pdfinfo` などで測る。`pdffonts` では埋め込み欄（`emb`）が全行 `yes` か、投稿先が認める種類かを見る。
- 写真に文字を重ねたら圧縮後も小さな文字が読めるか確かめる。点が多くて表示が重ければ点の層だけを画像化し、軸と文字はベクトルのまま残す。元画像に必要な画素数は掲載幅（mm）÷ 25.4 × 指定の画素密度（ppi）を切り上げる。
