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

## 尺度を決める

- 図の一点から、元の行と各列に戻れるか試す。数値の試行 ID は分類として扱う。表示範囲の外に消える点や区間があれば、全体を示す図を添えるか、範囲と省略した件数を明記する。
- 棒の長さや塗った面積が量を表すならゼロを起点にする。縦軸を絞るなら点や塗りのない線も試す。件数を円の面積で示すなら半径は件数の平方根に比例させる。ライブラリが受け取る値が面積か直径かを確認する。
- 正の倍率を比べるなら1倍の両側で0.5倍と2倍が等距離になる対数軸が使える。目盛りに元の値と単位を残す。先に対数に変換した値を描くなら底も示す。ゼロや負の値を含むときは、全ての値を示せる軸を選ぶか、該当する値を別に示す。

## 色で何を伝えるか

投稿規定や既存の図があれば、まず手法名と色・記号の対応を拾う。新しく決めるときは同梱の Tableau 10 を出発点にする。対象名をキーに配色と記号を保存し、系列の順番が入れ替わったときや一部の条件だけを描くときにも引き継ぐ。

| 読み手が知りたいこと | 選び方 |
| --- | --- |
| どの系列か | 対等な2系列なら、例えば青の丸と橙の四角。色と線種や記号を組み合わせ、点とその区間はそろえる。横軸が手法名で一つの値ずつ比べるなら、棒の色をそろえて長さを見せる。 |
| 何が変わったか | 主な比較は濃い色、背景の例は灰色。提案手法だけを追うなら赤（`paper.colors["ours"]`）も候補。比べる相手も重要なら両方を強くする。基準線は中立の破線にする。 |
| 同じ手法で設定がどう違うか | 深さのように順序がある設定は同系色の濃淡（`paper.make_shades`）と記号で示す。全体の内訳は隣同士を見分けやすい順の `paper.make_part_colors`（9項目まで）を使う。 |
| 値がどれほど大きいか | 明暗が一方向に変わる `paper` や `viridis` を使う。方角など一周して元に戻る量には両端がつながる `twilight` などを使う。 |
| 基準からどちらにどれだけ離れたか | ゼロや既定値を中心に、同じ大きさの差に同じ明暗を使う。例えば差が −2〜+5 なら `paper-diverging` で −5〜+5 を表示する。 |

複数の図で同じ量を見比べるときは、色の範囲、単位、目盛りをそろえる。欠測は斜線や「欠測」で示し、ゼロや範囲外と区別する。

**背景との見分けやすさ**　白地の小さな点や細線には、岡部・伊藤の配色の青 `#0072B2` と朱色 `#D55E00` の組も使える。画面では背景との明暗差を `paper.contrast_ratio(色, 背景色)` で調べ、必要な線や点は3対1、通常の文字は4.5対1を点検の目安にする。淡い橙の線なら `paper.shift_lightness(色, -1)` で一段濃くする。色付きの文字が読みにくければ黒にし、そばに系列の印を置く。背景に対する見え方と、系列どうしを区別できるかは別々に確認する。

## 図のどこに値を書くか

- 数値の注記を隠しても傾向が読めるか確かめる。正確な値で判断が変わる箇所にだけ、数値を一度添える。例えば最終成績なら共通の評価時点に、条件ごとの差なら差を示す図に置く。
- 引用値は出典の桁を保つ。計算値は同じ指標で桁をそろえる。小さな値がゼロに見えたら、単位を変えるか指数表記にする。差や順位は丸める前に計算し、表示上同点になる場合は測定精度の範囲で桁を増やすか、差を別に示す。
- 手法、計算量、評価条件をそれぞれ何で見分けるか決める。例えば計算量を濃淡で示すと、白黒印刷で別の手法と紛らわしくなる。手法は線種や記号、評価条件は小図に分ける。

## 実寸と配置

既存の図を使う場合も、掲載時の文字サイズを「元の文字サイズ × 掲載幅 ÷ 元の図幅」で確かめる。例えば幅300 mmで12 ptの文字は、85 mmに縮めると3.4 ptになる。掲載幅で描き直し、混み合う説明はキャプションに移す。

- TeX の一段幅は `\columnwidth`、段抜きは `\textwidth`。TeX の pt は 72.27 で割り、25.4 を掛けて mm に直す。Matplotlib の幅は mm を 25.4 で割ってインチにする。投稿規定が優先。テンプレートが求める最小文字サイズを凡例、目盛り、注記にも適用する。
- 印刷時の幅で描く。軸には量と単位、凡例には条件を書く。基準との差を見せるなら基準を明示し、どの手法も同じ尺度で比べる。
- 一系列だけなら軸名か説明文で足りる。線を見分けやすい位置に短い系列名を置く。測定値や注記が混み合うときや同じ系列の小図が続くときは、目で追う順に一つの凡例にまとめる。記号には対象名を付け、「点は平均、線は95%信頼区間」のような読み方は説明文に置く。`ax.legend()` で位置を任せ、点を隠すときは枠外に移す。設定名が繰り返されるときは `paper.add_legend_rows(ax, [("深さ", handles, [2, 4, 8])])` のように共通の語を一度だけ書く。
- 窮屈なら軸や凡例を共有し、向きを変えるか段抜きや分割を試す。数値が一部しか入らないときは、同じ種類の値をまとめてキャプションか表に移す。図を分けても同じ比較を縦か横にたどれるようにする。
- 近い値や軸の端で記号が重なるときは、測った位置を保ち、記号の大きさ、余白、図の高さを調整する。代表値と基準線や区間の端が重なる場合も、両方をたどれるか確かめる。比較するパネルには同じ高さを使う。`paper.finalize_figure` の高さ指定は XS、S、M、L、XL がそれぞれ 1、1.5、2、2.5、3 インチ。SQ は正方形。
- 判断基準には基準線を、離れた値の照合には主目盛りから薄い補助線を引く。凡例が測定点に見えたら枠外に出す。棒と隙間や小図の境界を見失う場合は淡い塗りを試す。
- 書き出した図を掲載幅と縮小表示で開き、目盛りと注記を読む。凡例の記号を図中で探し、向きや塗りまで合うか確かめる。日本語は同梱設定の IPAexGothic を使える。欠けた文字があればフォントを修正して出力し直す。白黒表示では明度を、利用可能なローカルの色覚シミュレーションでは隣の系列を識別できるかを確かめる。実際に確認した点と、確認が残る点を分けて伝える。

## 同梱の描画ライブラリを使う

標準はこの研究で使ってきた書式。投稿先や印刷方法に合わせたいときは、SciencePlots を参考にした次の設定を使える。掲載幅、文字サイズ、日本語フォント、系列の配色は維持する。

| 目的 | 設定と見え方 |
| --- | --- |
| Nature 風 | `with paper.style("nature"):`　欧文はサンセリフ。目盛りは内向きで、凡例の枠と格子線を省く。 |
| IEEE 風 | `with paper.style("ieee"):`　欧文はセリフ。白黒でも線を追えるよう線種を変える。 |

軸の作成から描画、`paper.finalize_figure`、手動での保存までを同じ `with` に入れる。小さな図で補助目盛りが混むなら `ax.minorticks_off()` で主目盛りに絞る。投稿時は掲載先の規定を優先する。

**Slack の終了報告**　`render_figure` では、渡された `metrics` を使い、用意された `fig` に描く。`paper` は読み込み済みで、保存は自動。警告は作図した画像を点検する手掛かりとして使う。

**研究フォルダでの作図**　`assets` を Python の探索先に加え、`import paper` で配色と掲載用のスタイルを読む。`read_research_guide` で実行環境と場所を確認できる。

PDF と PNG は、下の例のように同じ図から一度に書き出す。保存先のフォルダは先に用意する。

以下は研究フォルダで CSV を読む例。同じ対象で測った処理時間と正解率を手法ごとに一行ずつ記録している。原稿に合わせて列名、掲載幅、文字サイズ、記号を選ぶ。複数の図に共通する色と記号は、出力先の後に全手法名を毎回同じ順で渡してそろえる。例えば A と B の比較図でも B だけの図でも末尾は `A B`。単独の図なら省略できる。

```python
import csv
import sys
from pathlib import Path

assets, source, width_mm, output, *method_order = sys.argv[1:]
sys.path.insert(0, assets)
import paper
import matplotlib.pyplot as plt

with Path(source).open(encoding="utf-8") as f:
    rows = list(csv.DictReader(f))
width = paper.width_inches(float(width_mm))
size = 8
plt.rcParams.update({"font.size": size, "legend.fontsize": size, "axes.labelsize": size,
                     "xtick.labelsize": size, "ytick.labelsize": size})
fig, ax = plt.subplots(figsize=(width, 2), layout="constrained")
markers = ("o", "s", "^", "D", "v", "P", "X")
methods = method_order or list(dict.fromkeys(row["method"] for row in rows))
if len(methods) > min(len(markers), len(paper.series_colors)):
    raise ValueError("手法を区別できる記号を追加するか、図を分けてください。")
styles = {}
for method, marker, color in zip(methods, markers, paper.series_colors):
    for _ in range(2):
        if paper.contrast_ratio(color) >= 3:
            break
        color = paper.shift_lightness(color, -1)
    styles[method] = (marker, color)
for row in rows:
    marker, color = styles[row["method"]]
    ax.plot(float(row["latency_ms"]), float(row["accuracy_pct"]), marker, color=color, label=row["method"])
ax.set(xlabel="処理時間 (ms)", ylabel="正解率 (%)")
if len(rows) > 1:
    ax.legend()
paper.finalize_figure(fig, ax, height="M")
print(paper.save_pair(fig, output))  # output は拡張子を除いた保存先
```

- `paper.save_pair(fig, stem, dpi=300)` は PDF の幅（mm）、TrueType フォントの埋め込みの有無、PNG の画素数を返す。85 mm・300 dpi なら横幅は最低 1,004 px。画像を開いて掲載幅と白黒で確かめる。
- 白黒での区別を検査できるよう、凡例を別に作る場合も線・点・棒を描くたびに `label=系列名` を渡す。繰り返す名前は凡例で一つにまとめる。値の注記は `gid="value-label"` で枠内に収めやすくなる。
- 軸、凡例、カラーバーを置いてから `paper.finalize_figure(fig, axes)` に全パネルを渡す。縦横比の自動調整には `aspect="auto"` を使う。正方形の比較図なら `height="SQ"`。軸の範囲や目盛り、文字の重なりと見切れを見直す。混み合うと文字が5 ptまで縮む場合がある。投稿先の下限を割ったら配置を変えて再出力する。
- 指定幅を保つには通常の `savefig` で保存する。`bbox_inches="tight"` は余白とともにページ幅も変える。幅を取得できなければ `pdfinfo` などで測る。投稿時は `pdffonts` などで全書体の埋め込みと種類を照合する。
- 写真に文字を重ねたら圧縮後も小さな文字が読めるか確かめる。点が多くて表示が重ければ点の層だけを画像化し、軸と文字はベクトルのまま残す。元画像に必要な画素数は掲載幅（mm）÷ 25.4 × 指定の画素密度（ppi）を切り上げる。
