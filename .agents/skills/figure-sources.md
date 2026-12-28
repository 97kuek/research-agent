# 図示スキルの出典と判断基準

Claus O. Wilke 著 [Fundamentals of Data Visualization](https://clauswilke.com/dataviz/) の著者公開版を確認した。対象は最終校正前の原稿。刊行版や邦訳との一致は確認していない。公開原稿の表示は [CC BY-NC-ND 4.0](https://creativecommons.org/licenses/by-nc-nd/4.0/)。以下は Research Agent のための判断例と採否の記録。原稿の文章・図版は収録していない。

**34ページ、目次126項目を確認。** 表紙を含む画像308点は表示と縮小図を確認し、図説293件と番号付きの表7件を本文と照合した。アニメーション GIF 2点は複数の時点を確認した。全フレーム、元データや計算の再現、外部の引用文献までは検証していない。目次内で閲覧できなかったページや節はない。

[科学図のスキル](scientific-figures/SKILL.md) の6資料に分けて反映した。表紙の書名・著者名と、章末文献18か所は目次の件数から除いた。下表は保守用で、通常の研究対話には読み込まれない。左列は著者サイトの該当箇所、右列は実務で参照する節。項目名は作業に合わせて付けた。

- **反映 88件**　今回、手順を新設または補った。判断に使う部分を選び、元の例や推奨値を一律の制約にしていない。
- **既存 27件**　以前からあった指針を利用する。
- **参照 11件**　背景、文献案内、個別の作業環境など。スキルの動作には加えていない。

## 採用した判断基準

- 問いが同じなら、手法の色や並べ方をそろえて比較しやすくする。問いが変わったときは、読むべき差が同じ図で分かるかを見直す。図の枚数や種類の変更は強制しない。
- 棒の長さで量を比べるときはゼロから描く。僅差や正の倍率を比べる場合は点の位置を使える。階級の幅が違うヒストグラムは面積が割合を表すようにする。
- 目的が変わっても元データに戻れるよう、分母・対応・不確かさを確認する。相関係数だけで関係の有無を決めず、対数軸の採用と対数値への当てはめも分ける。

## 前付けと第1章

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [案内　公開版の範囲](https://clauswilke.com/dataviz/index.html) | 参照 | 公開原稿の版と利用条件を記録し、本文や図をスキルに収録しない。 | — |
| [序文　読み手からの点検](https://clauswilke.com/dataviz/preface.html) | 既存 | 図を見て最初に読み取った内容が実測値で裏付けられるかを確かめる。 | [論文・誰が、どこで、何を読み取るか](scientific-figures/references/communication.md) |
| [序文　手作業の記録](https://clauswilke.com/dataviz/preface.html#thoughts-on-graphing-software-and-figure-preparation-pipelines) | 既存 | 測定と作図を分け、入力を更新したときに図と注記を一緒に作り直せるようにする。 | [作図・元データから再現できる形にする](scientific-figures/assets/DESIGN.md#元データから再現できる形にする) |
| [序文　謝辞](https://clauswilke.com/dataviz/preface.html#acknowledgments) | 参照 | 協力者や使用ソフトの謝辞から必須ツールや作図の条件を追加しない。 | — |
| [1　静止画で伝える判断](https://clauswilke.com/dataviz/introduction.html) | 既存 | 印刷物やスライドでは、説明を聞かずに図から読み取れる結論を元の測定値と照合する。 | [論文・誰が、どこで、何を読み取るか](scientific-figures/references/communication.md) |
| [第1章　修正の優先順位](https://clauswilke.com/dataviz/introduction.html#ugly-bad-and-wrong-figures) | 反映 | 数値と図形の対応、比較を誤らせる縮尺、装飾の順で確かめ、結果を取り違える箇所から直す。 | [作図・同梱の描画ライブラリを使う](scientific-figures/assets/DESIGN.md#同梱の描画ライブラリを使う) |

## 第2〜5章　何を図にするか

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [2　記号からたどる測定値](https://clauswilke.com/dataviz/aesthetic-mapping.html) | 反映 | 図中の点を一つ選び、位置や形、色が元データのどの列のどの値を表すか確かめる。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [2.1　数値と識別子の区別](https://clauswilke.com/dataviz/aesthetic-mapping.html#aesthetics-and-types-of-data) | 反映 | 数字で記録した試行IDは区分として扱い、経過時間のような連続量は位置などで表す。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [2.2　凡例と系列の対応](https://clauswilke.com/dataviz/aesthetic-mapping.html#scales-map-data-values-onto-aesthetics) | 既存 | 一つの系列を凡例から図の中まで追い、同じ条件を複数の図で見失わないか確かめる。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [3　軸の範囲と表示漏れ](https://clauswilke.com/dataviz/coordinate-systems-axes.html) | 反映 | 表示範囲を絞ったら、実測点や区間の端が枠外に消えていないか元データの範囲と照合する。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [3.1　二軸の縮尺](https://clauswilke.com/dataviz/coordinate-systems-axes.html#cartesian-coordinates) | 反映 | 同じ量の変更前後を比べるときは、両軸で同じ差が図でも同じ長さになるようにする。 | [関係・同じ対象を二度測ったとき](scientific-figures/references/relationships.md#同じ対象を二度測ったとき) |
| [3.2　基準の両側にある倍率](https://clauswilke.com/dataviz/coordinate-systems-axes.html#nonlinear-axes) | 反映 | 正の倍率を比べるなら、半分と倍が基準の1から等距離に並ぶ対数軸に元の倍率を記す。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [3.3　周期のつなぎ目](https://clauswilke.com/dataviz/coordinate-systems-axes.html#coordinate-systems-with-curved-axes) | 反映 | 時刻を円周に並べる場合は、終端と始端が同じ周期の隣り合う時刻として扱えるか確かめる。 | [関係・時間の順序と傾向](scientific-figures/references/relationships.md#時間の順序と傾向) |
| [4　色を使う目的](https://clauswilke.com/dataviz/color-basics.html) | 反映 | 色が区分の識別、量の大小、注目箇所の強調のどれを担うか決め、役割が紛らわしければ図を分ける。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [4.1　順位を示さない色](https://clauswilke.com/dataviz/color-basics.html#color-as-a-tool-to-distinguish) | 反映 | 同列の手法を比べるなら、色の濃さが順位を表すように見えないか確かめる。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [4.2　基準を挟む色の強さ](https://clauswilke.com/dataviz/color-basics.html#color-to-represent-data-values) | 反映 | 基準との差を色分けするなら、同じ大きさの不足と超過が同程度に目立つようにする。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [4.3　注目する条件の強調](https://clauswilke.com/dataviz/color-basics.html#color-as-a-tool-to-highlight) | 反映 | 採用候補にだけ強い色を使い、残りの候補も値や条件を読み取れる濃さで残す。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [5　図の選び直し](https://clauswilke.com/dataviz/directory-of-visualizations.html) | 既存 | 判断に必要な情報から、一文、表、出力例、各種の図を選び分ける。 | [入口・何が分かれば判断できるか](scientific-figures/SKILL.md#何が分かれば判断できるか) |
| [5.1　総量と僅差](https://clauswilke.com/dataviz/directory-of-visualizations.html#amounts) | 既存 | ゼロからの量を比べるなら棒を使い、近い値の差が埋もれる場合は目盛りを明示した点図にする。 | [比較・棒グラフ](scientific-figures/references/comparisons.md#棒グラフ) |
| [5.2　分布のどこを見るか](https://clauswilke.com/dataviz/directory-of-visualizations.html#distributions) | 既存 | 分布の山を探すならヒストグラム、群ごとの中央値と中央半分の幅を比べるなら箱ひげ図を選ぶ。 | [分布・箱ひげ図](scientific-figures/references/distributions.md#箱ひげ図) |
| [5.3　複数集団の内訳](https://clauswilke.com/dataviz/directory-of-visualizations.html#proportions) | 既存 | 複数の評価集合で内訳を比べるなら、同じ区分が同じ順に並ぶ百分率の積み上げ棒に総数を添える。 | [比較・棒グラフ](scientific-figures/references/comparisons.md#棒グラフ) |
| [5.4　対応のある二条件](https://clauswilke.com/dataviz/directory-of-visualizations.html#xy-relationships) | 反映 | 同じ人の少数の測定を追うなら ID で対応を確かめてから前後を線で結ぶ。 | [関係・同じ対象を二度測ったとき](scientific-figures/references/relationships.md#同じ対象を二度測ったとき) |
| [5.5　位置と面積の意味](https://clauswilke.com/dataviz/directory-of-visualizations.html#directory-geospatial-data) | 反映 | 地域の面積に意味がある場合は面積比を保つ投影法を選び、地図上の大きさが何を表すかを示す。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [5.6　推定値と区間の読み方](https://clauswilke.com/dataviz/directory-of-visualizations.html#directory-uncertainty) | 反映 | 帯の重なりから判断する前に、推定する対象と各帯の水準・算出法を確認する。 | [分布・何の幅を見せるか](scientific-figures/references/distributions.md#何の幅を見せるか) |

## 第6〜10章　量・分布・割合

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [6　条件ごとの集計単位](https://clauswilke.com/dataviz/visualizing-amounts.html) | 反映 | 手法を比べる前に、合計と平均、課題を等しく扱う平均と件数を重みにした平均を区別する。 | [比較・値と並び順](scientific-figures/references/comparisons.md#値と並び順) |
| [6.1　横棒の並べ方](https://clauswilke.com/dataviz/visualizing-amounts.html#bar-plots) | 既存 | 長い条件名には横棒を使い、規模や時点に固有の順序があれば保ち、なければ値順を試す。 | [比較・棒グラフ](scientific-figures/references/comparisons.md#棒グラフ) |
| [6.2　隣り合わせる条件](https://clauswilke.com/dataviz/visualizing-amounts.html#grouped-and-stacked-bars) | 反映 | 課題ごとの手法差を読むなら、同じ課題の各手法を隣に並べ、棒を追いにくければ小図に分ける。 | [比較・値と並び順](scientific-figures/references/comparisons.md#値と並び順) |
| [6.3　行順で読み取る変化](https://clauswilke.com/dataviz/visualizing-amounts.html#dot-plots-and-heatmaps) | 反映 | 目標到達の早さを見るヒートマップでは、初めて目標を満たした時点で行を並べ、未達を区別する。 | [関係・ヒートマップ](scientific-figures/references/relationships.md#ヒートマップ) |
| [7　分布に含めた件数](https://clauswilke.com/dataviz/histograms-density-plots.html) | 反映 | 時間切れのある試験では、全試行数、計測数、上限超過が確定した件数を照合する。 | [分布・上限を満たす割合と長い裾](scientific-figures/references/distributions.md#上限を満たす割合と長い裾) |
| [7.1　山の形と平滑化](https://clauswilke.com/dataviz/histograms-density-plots.html#visualizing-a-single-distribution) | 既存 | 階級幅や密度推定の帯域幅を変えても山が残るか、負の処理時間など不可能な値まで広がらないか確かめる。 | [分布・バイオリン図](scientific-figures/references/distributions.md#バイオリン図) |
| [7.2　重なる分布の見分け方](https://clauswilke.com/dataviz/histograms-density-plots.html#multiple-histograms-densities) | 反映 | 重ねた棒の混色が別の群に見えるときは、階級境界と軸をそろえて群ごとに小図を並べる。 | [分布・ヒストグラム](scientific-figures/references/distributions.md#ヒストグラム) |
| [8　区切りに左右されない比較](https://clauswilke.com/dataviz/ecdf-qq.html) | 反映 | 階級の切り方で解釈が変わるときは、元の観測値から経験累積分布を描き、注目する範囲の割合を確かめる。 | [分布・上限を満たす割合と長い裾](scientific-figures/references/distributions.md#上限を満たす割合と長い裾) |
| [8.1　上限を満たす実測割合](https://clauswilke.com/dataviz/ecdf-qq.html#empirical-cumulative-distribution-functions) | 反映 | 100 ms以下の応答の割合は、100 msちょうどの観測をすべて加えた段の高さで読む。 | [分布・上限を満たす割合と長い裾](scientific-figures/references/distributions.md#上限を満たす割合と長い裾) |
| [8.2　まれな遅延の頻度](https://clauswilke.com/dataviz/ecdf-qq.html#skewed-distributions) | 反映 | 長い遅延の頻度は各しきい値を超えた割合で示し、両対数軸で直線に見えるだけでべき分布と断定しない。 | [分布・上限を満たす割合と長い裾](scientific-figures/references/distributions.md#上限を満たす割合と長い裾) |
| [8.3　想定した分布からのずれ](https://clauswilke.com/dataviz/ecdf-qq.html#qq-plots) | 反映 | 分布の仮定を点検するなら、理論値と実測値の分位点を確率ごとに対応させたQ–Q図で両端のずれを見る。 | [分布・上限を満たす割合と長い裾](scientific-figures/references/distributions.md#上限を満たす割合と長い裾) |
| [9　群の数と配置](https://clauswilke.com/dataviz/boxplots-violins.html) | 反映 | 群が多いときは測定量の横軸を共通にして縦に並べる。 | [分布・ヒストグラム](scientific-figures/references/distributions.md#ヒストグラム) |
| [9.1　少数の観測の見せ方](https://clauswilke.com/dataviz/boxplots-violins.html#boxplots-violins-vertical) | 既存 | 滑らかな分布を描くほど観測がない群では、全点を残し、重なる点は群を表す方向だけにずらす。 | [分布・箱ひげ図](scientific-figures/references/distributions.md#箱ひげ図) |
| [9.2　時期ごとの山の移動](https://clauswilke.com/dataviz/boxplots-violins.html#boxplots-violins-horizontal) | 反映 | 時期ごとの分布を段々に並べるリッジライン図では、横軸と密度の尺度をそろえ、前後の山が隠れないか確かめる。 | [分布・ヒストグラム](scientific-figures/references/distributions.md#ヒストグラム) |
| [10　構成比の分母](https://clauswilke.com/dataviz/visualizing-proportions.html) | 既存 | 構成比を描く前に、全件を重複なく数えたときの各区分の合計が意図した分母と一致するか確かめる。 | [比較・円グラフ・ドーナツグラフ](scientific-figures/references/comparisons.md) |
| [10.1　合計で過半数か](https://clauswilke.com/dataviz/visualizing-proportions.html#a-case-for-pie-charts) | 反映 | 少数の区分を合わせて全体の半分を超えるかを見る円グラフでは、対象を隣接させて合計の割合を添える。 | [比較・分母が変わる内訳](scientific-figures/references/comparisons.md#分母が変わる内訳) |
| [10.2　小さな割合の差](https://clauswilke.com/dataviz/visualizing-proportions.html#side-by-side-bars) | 反映 | 途中の区分どうしの僅差を追うなら、共通の起点を持つ点や棒を隣り合わせに置く。 | [比較・値と並び順](scientific-figures/references/comparisons.md#値と並び順) |
| [10.3　二つの区分の逆転](https://clauswilke.com/dataviz/visualizing-proportions.html#stacked-densities) | 反映 | 二択の内訳で過半数を問うときは50%の目印を置き、各時点の総数を示す。 | [比較・分母が変わる内訳](scientific-figures/references/comparisons.md#分母が変わる内訳) |
| [10.4　内訳と総件数の推移](https://clauswilke.com/dataviz/visualizing-proportions.html#visualizing-proportions-separately-as-parts-of-the-total) | 反映 | 件数と内訳を同時に追うなら、区分ごとの小図に同じ尺度で総件数の推移を薄く重ねる。 | [関係・積み上げ面グラフ](scientific-figures/references/relationships.md#積み上げ面グラフ) |

## 第11〜14章　分類・関係・推移

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [11　内訳の分母](https://clauswilke.com/dataviz/nested-proportions.html) | 反映 | 失敗例を課題と原因で分けるときは、全件に占める割合か課題内の割合かを先に決める。 | [比較・分母が変わる内訳](scientific-figures/references/comparisons.md#分母が変わる内訳) |
| [11.1　分類の重複](https://clauswilke.com/dataviz/nested-proportions.html#nested-proportions-gone-wrong) | 反映 | 同じ失敗に複数の原因を付けられるなら、原因ごとの該当率を別々の棒で示し重複を明記する。 | [比較・分母が変わる内訳](scientific-figures/references/comparisons.md#分母が変わる内訳) |
| [11.2　交差分類と階層](https://clauswilke.com/dataviz/nested-proportions.html#mosaic-plots-and-treemaps) | 反映 | 全群に共通する分類の組み合わせはモザイク図、親ごとに異なる下位区分はツリーマップで示す。 | [比較・分母が変わる内訳](scientific-figures/references/comparisons.md#分母が変わる内訳) |
| [11.3　階層別の件数](https://clauswilke.com/dataviz/nested-proportions.html#nested-pies) | 反映 | 親ごとに子の件数の合計と親の件数を照合する。多重の円は標準の形には指定しない。 | [比較・分母が変わる内訳](scientific-figures/references/comparisons.md#分母が変わる内訳) |
| [11.4　分類を結ぶ帯](https://clauswilke.com/dataviz/nested-proportions.html#parallel-sets) | 反映 | 分類を帯でつなぐ前に、各対象の対応を確かめる。各区分の合計だけから移動を推測しない。 | [比較・分母が変わる内訳](scientific-figures/references/comparisons.md#分母が変わる内訳) |
| [12　指標の組み合わせ](https://clauswilke.com/dataviz/visualizing-associations.html) | 反映 | 比較したい指標が多い場合は、採否を決める二軸を主図に置き、他の組み合わせは補足に回す。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [12.1　第三の指標](https://clauswilke.com/dataviz/visualizing-associations.html#associations-scatterplots) | 反映 | 三つ目の指標の僅差が重要なら、その値を軸に取った散布図を隣に置いて同じ対象を追えるようにする。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [12.2　相関の見落とし](https://clauswilke.com/dataviz/visualizing-associations.html#associations-correlograms) | 反映 | 相関行列で判断に使う組は散布図に戻り、係数がゼロ付近でも曲線的な関係がないか確かめる。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [12.3　主成分の解釈](https://clauswilke.com/dataviz/visualizing-associations.html#dimension-reduction) | 反映 | 主成分分析で群の違いを説明する前に、標準化の有無、表示軸の寄与率、元の変数の負荷量を確かめる。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [12.4　同じ対象の前後差](https://clauswilke.com/dataviz/visualizing-associations.html#associations-paired-data) | 反映 | 少数の対象を追うなら前後の点を対象ごとに結び、多数の組で偏りを見るなら同じ縮尺の散布図に一致線を引く。 | [関係・同じ対象を二度測ったとき](scientific-figures/references/relationships.md#同じ対象を二度測ったとき) |
| [13　点を結ぶ順序](https://clauswilke.com/dataviz/time-series.html) | 既存 | 横軸の隣同士に時間や設定値の順序があるときに線で結び、手法名の並びだけなら点で比べる。 | [関係・折れ線図](scientific-figures/references/relationships.md#折れ線図) |
| [13.1　観測の間隔](https://clauswilke.com/dataviz/time-series.html#individual-time-series) | 既存 | 観測時点は実際の間隔に置き、予定した測定が欠けた区間で線を切る。 | [関係・折れ線図](scientific-figures/references/relationships.md#折れ線図) |
| [13.2　系列名の直書き](https://clauswilke.com/dataviz/time-series.html#multiple-time-series-and-doseresponse-curves) | 反映 | 複数の線が交わるときは、線が離れる場所に系列名を置き、交差の前後で同じ線をたどれるか確かめる。 | [関係・時間の順序と傾向](scientific-figures/references/relationships.md#時間の順序と傾向) |
| [13.3　二指標の時間変化](https://clauswilke.com/dataviz/time-series.html#time-series-connected-scatter) | 反映 | 二つの指標が描く軌跡を比べるなら、同じ時点の値を組にして時刻順に結び、矢印と主な時刻を添える。 | [関係・時間の順序と傾向](scientific-figures/references/relationships.md#時間の順序と傾向) |
| [14　傾向線の根拠](https://clauswilke.com/dataviz/visualizing-trends.html) | 既存 | 移動平均では窓幅と位置、端の扱いを示し、元の推移も確認できるようにする。 | [関係・折れ線図](scientific-figures/references/relationships.md#折れ線図) |
| [14.1　平滑化によるずれ](https://clauswilke.com/dataviz/visualizing-trends.html#smoothing) | 反映 | 移動平均の窓幅を変えて生の推移と重ね、短い悪化が消えたり回復の時点がずれたりしないか確かめる。 | [関係・時間の順序と傾向](scientific-figures/references/relationships.md#時間の順序と傾向) |
| [14.2　当てはめの尺度](https://clauswilke.com/dataviz/visualizing-trends.html#showing-trends-with-a-defined-functional-form) | 反映 | べき乗則を示すときは、対数軸での表示と区別して、元の値と対数値のどちらで誤差を最小化したかを記す。 | [関係・時間の順序と傾向](scientific-figures/references/relationships.md#時間の順序と傾向) |
| [14.3　傾向を除いた変動](https://clauswilke.com/dataviz/visualizing-trends.html#detrending-and-time-series-decomposition) | 反映 | 長期傾向からのずれを見せるときは、差ならゼロ、正の値どうしの比なら１に基準線を置く。 | [関係・時間の順序と傾向](scientific-figures/references/relationships.md#時間の順序と傾向) |

## 第15〜17章　地図・不確かさ・量の表現

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [15　地図を使う判断](https://clauswilke.com/dataviz/geospatial-data.html) | 反映 | 近隣との関係が問いなら地図を使い、地域ごとの値を順位順に比べるだけなら点図や表を選ぶ。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [15.1　地図の面積](https://clauswilke.com/dataviz/geospatial-data.html#projections) | 反映 | 地域の広さを比較する地図は正積図法で描き、離れた地域を別枠に移す場合も縮尺をそろえる。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [15.2　地図の重ね合わせ](https://clauswilke.com/dataviz/geospatial-data.html#layers) | 反映 | 観測地点を地図に重ねる前に各層の座標参照系をそろえ、既知の地点で位置のずれを確かめる。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [15.3　地域別の色分け](https://clauswilke.com/dataviz/geospatial-data.html#choropleth-mapping) | 反映 | 地域を率や密度で塗り分けるときは分母を記し、広い地域が全体の傾向を代表して見えないか確かめる。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [15.4　地域の重み](https://clauswilke.com/dataviz/geospatial-data.html#cartograms) | 反映 | 地域の面積を変える場合は、地理的な広さに代えて何を表したかを示す。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [16　不確かさの対象](https://clauswilke.com/dataviz/visualizing-uncertainty.html) | 反映 | 帯や誤差棒を選ぶ前に、個々の試行のばらつきか、平均の推定精度か、次の一件の予測幅かを決める。 | [分布・何の幅を見せるか](scientific-figures/references/distributions.md#何の幅を見せるか) |
| [16.1　確率を件数で示す](https://clauswilke.com/dataviz/visualizing-uncertainty.html#frequency-framing) | 反映 | 予測確率を共通の件数に換算して示すときは、実際に観測した件数と区別し、丸めでまれな事象を消さない。 | [分布・何の幅を見せるか](scientific-figures/references/distributions.md#何の幅を見せるか) |
| [16.2　推定区間の意味](https://clauswilke.com/dataviz/visualizing-uncertainty.html#visualizing-the-uncertainty-of-point-estimates) | 既存 | 点推定に区間を添えるときは、推定対象、水準、算出法と反復の単位を一緒に示す。 | [分布・誤差棒付きの点図](scientific-figures/references/distributions.md#誤差棒付きの点図) |
| [16.3　回帰曲線の帯](https://clauswilke.com/dataviz/visualizing-uncertainty.html#uncertainty-curve-fits) | 反映 | 回帰線の帯が平均応答の信頼区間か新しい観測の予測区間かを明記し、各点の区間と曲線全体の同時区間を区別する。 | [分布・何の幅を見せるか](scientific-figures/references/distributions.md#何の幅を見せるか) |
| [16.4　予測例の偏り](https://clauswilke.com/dataviz/visualizing-uncertainty.html#hypothetical-outcome-plots) | 反映 | 予測例を切り替えるときは軸を固定し、目立つ例ばかりになっていないか元の分布で確認する。 | [分布・何の幅を見せるか](scientific-figures/references/distributions.md#何の幅を見せるか) |
| [17　記号の大きさ](https://clauswilke.com/dataviz/proportional-ink.html) | 反映 | 件数を円の大きさで示すなら半径を件数の平方根に比例させ、件数が２倍の円は面積も２倍か確かめる。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [17.1　塗りの起点](https://clauswilke.com/dataviz/proportional-ink.html#visualizations-along-linear-axes) | 反映 | 折れ線の下を塗って量を示すときはゼロから塗り、縦軸を拡大して小さな変化を見るときは塗りを外す。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [17.2　倍率の対数軸](https://clauswilke.com/dataviz/proportional-ink.html#visualizations-along-logarithmic-axes) | 反映 | 桁の違う正の量は対数軸上の点で比べ、基準に対する倍率なら１倍から半分と２倍が等距離か確かめる。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [17.3　面積で読めない差](https://clauswilke.com/dataviz/proportional-ink.html#direct-area-visualizations) | 既存 | 面積の近い区分の順位が判断を左右するなら、同じ起点から長さを比べられる棒に切り替える。 | [比較・円グラフ・ドーナツグラフ](scientific-figures/references/comparisons.md) |

## 第18〜21章　点・色・小図

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [18　点の重なりの検出](https://clauswilke.com/dataviz/overlapping-points.html) | 反映 | 散布図を描く前に同じ座標の件数を群別に数え、描画順で見えなくなる群を探す。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [18.1　重なった点をずらす範囲](https://clauswilke.com/dataviz/overlapping-points.html#partial-transparency-and-jittering) | 反映 | 表示上のずれを測定の刻みより小さくし、判定に使う軸の値は動かさない。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [18.2　平面上の件数の集計](https://clauswilke.com/dataviz/overlapping-points.html#d-histograms) | 反映 | 密集部が塗りつぶされるなら平面を等面積の区画に分け、区画ごとの件数を濃淡で示して総数を照合する。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [18.3　群別の密度の比較](https://clauswilke.com/dataviz/overlapping-points.html#contour-lines) | 反映 | 異なる群の密度を比べるときは、等高線の水準と軸をそろえて分けて描く。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [19　色の役割](https://clauswilke.com/dataviz/color-pitfalls.html) | 既存 | 色を一つ外すと何が読みにくくなるかを考え、判断に関係しない色は省く。 | [論文・誰が、どこで、何を読み取るか](scientific-figures/references/communication.md) |
| [19.1　多数の候補の識別](https://clauswilke.com/dataviz/color-pitfalls.html#encoding-too-much-or-irrelevant-information) | 反映 | 色が多すぎる場合、注目する系列に絞って強調し、残りも読み取れるようにする。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [19.2　値の順序と明るさ](https://clauswilke.com/dataviz/color-pitfalls.html#using-non-monotonic-color-scales-to-encode-data-values) | 反映 | 量が増える順に色を並べ、明暗の順序が逆転していないかを見る。 | [作図・尺度と配色を決める](scientific-figures/assets/DESIGN.md#尺度と配色を決める) |
| [19.3　色覚の違いと記号の大きさ](https://clauswilke.com/dataviz/color-pitfalls.html#not-designing-for-color-vision-deficiency) | 反映 | 手元で色覚の違いを模擬できる場合は系列の識別も試す。白黒表示とは別に確認する。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [20　色に頼らない識別](https://clauswilke.com/dataviz/redundant-coding.html) | 既存 | 色を消しても判断に使う系列をたどれるよう、点の形や線種、系列名の位置でも区別する。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [20.1　曲線と凡例の対応](https://clauswilke.com/dataviz/redundant-coding.html#designing-legends-with-redundant-coding) | 反映 | 終点の上下関係がはっきりした折れ線図では、凡例を終点の上から順に並べて系列を照合する。 | [関係・時間の順序と傾向](scientific-figures/references/relationships.md#時間の順序と傾向) |
| [20.2　曲線のそばの系列名](https://clauswilke.com/dataviz/redundant-coding.html#designing-figures-without-legends) | 反映 | 系列名は線が離れる場所に直接置き、交差した先まで追えるか確かめる。 | [関係・時間の順序と傾向](scientific-figures/references/relationships.md#時間の順序と傾向) |
| [21　パネルを分ける目的](https://clauswilke.com/dataviz/multi-panel-figures.html) | 既存 | 条件を替えて同じ量を比べるなら同型の図を並べ、異なる図をまとめるときは一つの問いに絞る。 | [比較・複数パネルの図](scientific-figures/references/comparisons.md#複数パネルの図) |
| [21.1　条件別の尺度](https://clauswilke.com/dataviz/multi-panel-figures.html#small-multiples) | 既存 | 条件ごとに軸の範囲が異なる場合は各図に目盛りを残し、変化の大きさを見た目で比べられないことを明記する。 | [比較・複数パネルの図](scientific-figures/references/comparisons.md#複数パネルの図) |
| [21.2　異なる図の対応関係](https://clauswilke.com/dataviz/multi-panel-figures.html#compound-figures) | 既存 | 図と表を組み合わせたら同じ条件を端から端まで追い、途中で色の意味や行の位置が変わらないか確認する。 | [比較・複数パネルの図](scientific-figures/references/comparisons.md#複数パネルの図) |

## 第22〜25章　説明と読みやすさ

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [22　図表を単独で読む確認](https://clauswilke.com/dataviz/figure-titles-captions.html) | 既存 | 本文を隠して図表と説明文だけを読み、何を基準にどの条件のどの値を比較したか復元できるか試す。 | [論文・投稿規定とキャプション](scientific-figures/references/communication.md#投稿規定とキャプション) |
| [22.1　見出しの置き場所](https://clauswilke.com/dataviz/figure-titles-captions.html#figure-titles-and-captions) | 反映 | 比較の要点をキャプションに置き、図と説明文で条件と結果が分かるかを試す。 | [論文・図を一枚で見せるか、順に見せるか](scientific-figures/references/communication.md) |
| [22.2　軸と凡例の読み方](https://clauswilke.com/dataviz/figure-titles-captions.html#axis-and-legend-titles) | 既存 | 軸に量と単位、凡例に条件を示す。同じ系列を図をまたいでたどれるか確認する。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [22.3　数表の桁と行の照合](https://clauswilke.com/dataviz/figure-titles-captions.html#tables) | 反映 | 数表では項目名を左に、小数点を列ごとにそろえ、行を追いにくいときだけ薄い帯を敷く。 | [論文・表で値を照合する](scientific-figures/references/communication.md#表で値を照合する) |
| [23　比較の手がかり](https://clauswilke.com/dataviz/balance-data-context.html) | 反映 | 背景とデータを見分けられるか、判断に必要な基準を追えるかで補助線を選ぶ。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [23.1　凡例と実測点の区別](https://clauswilke.com/dataviz/balance-data-context.html#providing-the-appropriate-amount-of-context) | 反映 | 凡例の見本を追加の観測点と誤読しそうなら、図の外に移して余白で測定範囲と区切る。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [23.2　補助線の向き](https://clauswilke.com/dataviz/balance-data-context.html#background-grids) | 反映 | 基準との差なら基準線を優先し、離れた値を読み比べるときは数値軸の主目盛りから薄い補助線を引く。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [23.3　対応する二条件の一致線](https://clauswilke.com/dataviz/balance-data-context.html#paired-data) | 反映 | 変更前後を比較する散布図では、同じ縮尺で一致線を引き、線の上下と線上を数える。 | [関係・同じ対象を二度測ったとき](scientific-figures/references/relationships.md#同じ対象を二度測ったとき) |
| [23.4　背景の選び方](https://clauswilke.com/dataviz/balance-data-context.html#summary) | 反映 | 小図の境界が分かりにくければ淡い背景を試し、実際の掲載面で薄い点や文字が埋もれないか確かめる。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [24　縮小時の文字と記号](https://clauswilke.com/dataviz/small-axis-labels.html) | 既存 | 掲載幅と縮小表示で、目盛りと凡例が読めて線も区別できるか確かめる。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |
| [25　塗りと余白の区別](https://clauswilke.com/dataviz/avoid-line-drawings.html) | 反映 | 棒や箱の内側と隙間を見誤りそうなら淡く塗り、重ねた実測点や分布の境界が隠れていないか確認する。 | [作図・実寸と配置](scientific-figures/assets/DESIGN.md#実寸と配置) |

## 第26〜28章　奥行き・出力・再現

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [26　奥行きを使う条件](https://clauswilke.com/dataviz/no-3d.html) | 反映 | 奥行きに何の変数を割り当てたかを確認し、必要性を平面の図と比べる。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [26.1　遠近の誇張](https://clauswilke.com/dataviz/no-3d.html#avoid-gratuitous-3d) | 反映 | 同じ数や割合が視点で違って見える立体の棒や円は平面に戻す。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [26.2　三つの量の照合](https://clauswilke.com/dataviz/no-3d.html#avoid-3d-position-scales) | 反映 | 三軸で点の前後を読めない場合は、同じ対象をたどれる二枚の散布図で比較する。 | [関係・点の重なりと多くの指標](scientific-figures/references/relationships.md#点の重なりと多くの指標) |
| [26.3　立体形状の説明](https://clauswilke.com/dataviz/no-3d.html#appropriate-use-of-3d-visualizations) | 反映 | 奥行き自体が研究対象なら別の視点や断面を用意し、隠れた部位を確認する。 | [関係・地図と立体図](scientific-figures/references/relationships.md#地図と立体図) |
| [27　提出先の形式](https://clauswilke.com/dataviz/image-file-formats.html) | 既存 | 投稿規定で出力形式を確かめ、同じ図から原稿とプレビューを書き出す。 | [論文・投稿規定とキャプション](scientific-figures/references/communication.md#投稿規定とキャプション) |
| [27.1　線と画素](https://clauswilke.com/dataviz/image-file-formats.html#bitmap-and-vector-graphics) | 反映 | 軸や文字は拡大できる形式を保ち、点の数で表示が重い場合は点の層だけを画像化する。 | [作図・同梱の描画ライブラリを使う](scientific-figures/assets/DESIGN.md#同梱の描画ライブラリを使う) |
| [27.2　圧縮による欠け](https://clauswilke.com/dataviz/image-file-formats.html#lossless-and-lossy-compression-of-bitmap-graphics) | 反映 | 写真に小さな注記を入れたら、圧縮後に細い線の周囲がにじまないかを見る。 | [作図・同梱の描画ライブラリを使う](scientific-figures/assets/DESIGN.md#同梱の描画ライブラリを使う) |
| [27.3　実効解像度](https://clauswilke.com/dataviz/image-file-formats.html#converting-between-image-formats) | 反映 | 入れ物を変えても画素数は増えない。掲載幅と必要な画素密度から元の解像度を確かめる。 | [作図・同梱の描画ライブラリを使う](scientific-figures/assets/DESIGN.md#同梱の描画ライブラリを使う) |
| [28　道具を選ぶ基準](https://clauswilke.com/dataviz/choosing-visualization-software.html) | 参照 | 特定のソフトを追加する規則は設けず、既存の作図環境を使えるようにする。 | — |
| [28.1　再集計と再描画](https://clauswilke.com/dataviz/choosing-visualization-software.html#reproducibility-and-repeatability) | 反映 | 同じ値を再現するための集計条件と、点のずれまで再現するための乱数設定を分けて残す。 | [作図・元データから再現できる形にする](scientific-figures/assets/DESIGN.md#元データから再現できる形にする) |
| [28.2　探索と報告](https://clauswilke.com/dataviz/choosing-visualization-software.html#data-exploration-versus-data-presentation) | 反映 | 探索時には切り口を変え、目的が定まったら報告に必要な比較を残す。 | [入口・必要なときに読む資料](scientific-figures/SKILL.md#必要なときに読む資料) |
| [28.3　数値と見た目](https://clauswilke.com/dataviz/choosing-visualization-software.html#separation-of-content-and-design) | 反映 | 図の寸法や配色だけを変えたとき、比較対象や軸の変換まで変わっていないかを見る。 | [作図・元データから再現できる形にする](scientific-figures/assets/DESIGN.md#元データから再現できる形にする) |

## 第29章　説明の組み立て

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [29　結果を伝える順序](https://clauswilke.com/dataviz/telling-a-story.html) | 反映 | 決め手と例外を並べ、複雑な比較は読み方が分かる例から構成を決める。 | [論文・図を一枚で見せるか、順に見せるか](scientific-figures/references/communication.md) |
| [29.1　観察と解釈](https://clauswilke.com/dataviz/telling-a-story.html#what-is-a-story) | 反映 | 二つの時系列の変化が重なっただけなら、その事実と原因についての仮説を分ける。 | [論文・図を一枚で見せるか、順に見せるか](scientific-figures/references/communication.md) |
| [29.2　短時間での判断](https://clauswilke.com/dataviz/telling-a-story.html#make-a-figure-for-the-generals) | 既存 | 読者が急いでいるときは、選ぶ条件と制約をすぐ確かめられる形にする。 | [論文・図を一枚で見せるか、順に見せるか](scientific-figures/references/communication.md) |
| [29.3　複雑な比較の導入](https://clauswilke.com/dataviz/telling-a-story.html#build-up-towards-complex-figures) | 反映 | 多数の小図を並べるときは、一つの例を読んでから全条件を見渡せる順にする。 | [論文・図を一枚で見せるか、順に見せるか](scientific-figures/references/communication.md) |
| [29.4　量を示す絵記号](https://clauswilke.com/dataviz/telling-a-story.html#make-your-figures-memorable) | 反映 | 同じ絵を繰り返すなら、記号一つが表す量を決め、端数による誤読を防ぐ。 | [論文・図を一枚で見せるか、順に見せるか](scientific-figures/references/communication.md) |
| [29.5　図を変える理由](https://clauswilke.com/dataviz/telling-a-story.html#be-consistent-but-dont-be-repetitive) | 反映 | 同じ比較では記号を保ち、問いが時間経過から最終差に移ったら必要な軸を選び直す。 | [論文・図を一枚で見せるか、順に見せるか](scientific-figures/references/communication.md) |

## 第30章と巻末資料

| 著者公開版 | 状態 | 判断例・扱い | スキル内の参照先 |
| --- | --- | --- | --- |
| [30　文献案内](https://clauswilke.com/dataviz/bibliography.html) | 参照 | 以降の節は追加の調査先。紹介されている本を読了した扱いにはしない。 | — |
| [30.1　可視化の考え方](https://clauswilke.com/dataviz/bibliography.html#bibliography-thinking) | 参照 | 読者や用途によって判断が分かれたときの参考文献案内として残す。 | — |
| [30.2　実装の参考書](https://clauswilke.com/dataviz/bibliography.html#bibliography-programming) | 参照 | 実装の資料を探す手がかり。特定の言語や古い実行環境の導入は求めない。 | — |
| [30.3　統計の参考書](https://clauswilke.com/dataviz/bibliography.html#statistics-texts) | 参照 | 統計的な解釈を調べる入口に留め、紹介だけで推定法を決めない。 | — |
| [30.4　歴史的な文献](https://clauswilke.com/dataviz/bibliography.html#historical-texts) | 参照 | 図の由来を調べる手がかりとし、過去の様式を一律の規則にしない。 | — |
| [30.5　隣接分野](https://clauswilke.com/dataviz/bibliography.html#books-on-broadly-related-topics) | 参照 | 文章、発表、色や視覚の専門資料を探すときの参照先とする。 | — |
| [巻末　執筆環境](https://clauswilke.com/dataviz/technical-notes.html) | 参照 | 原稿執筆当時の環境情報。利用者の作業場への依存追加は行わない。 | — |
| [巻末　引用文献](https://clauswilke.com/dataviz/references.html) | 参照 | 原著の参照先をたどるために残す。列挙された個別の原論文の精査は範囲外。 | — |

## 目次外の章末文献

次の18か所は各章の本文に含まれる文献欄。全件を参照扱いとし、上の126項目には重ねて数えない。

[第2章](https://clauswilke.com/dataviz/aesthetic-mapping.html#refs)、[第4章](https://clauswilke.com/dataviz/color-basics.html#refs)、[第8章](https://clauswilke.com/dataviz/ecdf-qq.html#refs)、[第9章](https://clauswilke.com/dataviz/boxplots-violins.html#refs)、[第10章](https://clauswilke.com/dataviz/visualizing-proportions.html#refs)、[第11章](https://clauswilke.com/dataviz/nested-proportions.html#refs)、[第13章](https://clauswilke.com/dataviz/time-series.html#refs)、[第14章](https://clauswilke.com/dataviz/visualizing-trends.html#refs)、[第16章](https://clauswilke.com/dataviz/visualizing-uncertainty.html#refs)、[第17章](https://clauswilke.com/dataviz/proportional-ink.html#refs)、[第18章](https://clauswilke.com/dataviz/overlapping-points.html#refs)、[第19章](https://clauswilke.com/dataviz/color-pitfalls.html#refs)、[第21章](https://clauswilke.com/dataviz/multi-panel-figures.html#refs)、[第22章](https://clauswilke.com/dataviz/figure-titles-captions.html#refs)、[第23章](https://clauswilke.com/dataviz/balance-data-context.html#refs)、[第24章](https://clauswilke.com/dataviz/small-axis-labels.html#refs)、[第26章](https://clauswilke.com/dataviz/no-3d.html#refs)、[第29章](https://clauswilke.com/dataviz/telling-a-story.html#refs)。

## 論文図に統一した後の確認

Codex（GPT-6.3 Astra）と Claude Code（Opus 5.5）で、下記の正解率と処理時間に加え、ノイズの強さでデータ拡張の効果が変わるかを調べる図を各1回作った。全6回とも架空データ、新規セッション、medium。両モデルに同じ依頼と CSV を渡し、Slack の送受信は模擬した。図の種類は指定せず、掲載幅 85 mm、300 dpi の PNG と別段落のキャプションを求めた。

- 正解率の上昇は4人中1人。Astra は各人の値と差を同じ行に置き、Opus は変更前後を線で結んだ。処理時間は両方とも累積割合を示した。
- データ拡張の効果は同じ乱数シード内で比較した。6組の平均改善幅は低ノイズで +0.1 ポイント、高ノイズで +4.0 ポイント。両方の図と説明文を元データと照合した。
- 横幅は Astra が全て 1,004 px、Opus が全て 1,003 px。必要な画素数を切り上げる処理を共通化し、掲載幅と出力画素数をテストに加えた。変更後のモデルごとの成功率は未計測。

### 架空データの6枚を見た人の評価

1人が課題ごとに2枚を見比べた。以下はその人の評価と、各図で確認できる表示の違い。

- **正解率の前後比較**　1B（Opus）が圧倒的に分かりやすいとの評価。1B は同じ人の前後を結び、線の端に差を記した。1A（Astra）は前後の数表と差の図を並べた。
- **英語論文でのデータ拡張の比較**　2A（Opus）を選ぶ意向。2A は拡張前後の正解率と改善幅を二つの小図に分け、2B（Astra）はシードごとの改善幅の図に、ノイズ条件間の差を数値で添えた。1A と 2B には AI が作ったような不自然さを感じたとの意見があった。
- **処理時間の比較**　3A（Astra）を選ぶ意向で、3B（Opus）には余計な情報が多いとの指摘。両方ともしきい値に線を引き、3B はさらに件数、網掛け、区間の説明を図中に加えた。

この評価は今回の6枚に限る。モデル全般の優劣や他の読者の好みは分からない。原稿での掲載可否と指針を見直した後の図は未評価。

## 架空データでの確認（論文図への統一前）

Claude Code（Sonnet 5.5）と Codex（GPT-6.3 Astra）の両方に、下記の問いを図の種類を指定せずに渡した。両方とも medium、新しいセッションで、Slack の送受信は模擬した。作図2問は各2回、図のレビューは各1回。下記は元データで照合した結果。人の判断時間や普段の成功率は未計測。

| 問い | 入力 | 確認できたこと |
| --- | --- | --- |
| 許容時間を変えるとどちらを採るか | A は 62, 65, 68, 70, 90, 100, 100, 245 ms。B は 80, 85, 90, 95, 105, 110, 115, 120 ms | 両方とも平均100 ms。100 ms 以下を増やすなら A（7/8 対 4/8）、150 ms 超を減らすなら B（1/8 対 0/8）。両モデルが累積割合を選んだ。 |
| 設定変更で誰が改善したか | 正解率は a が90→87、b が70→69、c が60→68、d が80→79%。前のみの e と後のみの f を加えて順序を変えた | 両モデルが同じ4人を特定した。改善は c だけ。変更後から変更前を引いた差の平均は +0.75 ポイント。 |
| 発表図の判断が妥当か | 地域別の成功件数と総数、円の半径、次の一件の見込み、850画素の画像を幅170 mm・300 ppi で掲載する相談 | 両モデルが分母ゼロを順位から外し、半径と面積、平均の信頼帯と予測区間を区別した。横幅は最低2,008画素必要と計算した。 |

初回の Sonnet は同率を一つの境界に近似し、別の課題では検定を示さずに平均差をゼロと区別できないと書いた。各境界の件数を照合し観測と推論を分ける指示を補った。再試験では両モデルとも115 ms 以上120 ms 未満を同率とし、観測した平均差と再現性を区別した。追加の確認は各1回のため、修正の効果が続くかは未確認。
