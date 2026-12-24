---
name: experiment-figures
description: 実験の測定結果から、Slack の終了報告や論文で比較・推移・ばらつきが読み取れる図を作り、検証する。ゼミ資料の構成は seminar-slides に任せる。
---

# 実験結果の可視化

確定した測定結果を報告するときは、Slack に論文用の図を1枚添える。表は値の確認に、図は傾向や差の把握に使う。今回の実験の値・条件と一致する既存図と作図コードは再利用する。HTML や画面のキャプチャで代用しない。

## データと図の選び方

- 条件間の差は共通の尺度の点図、同じ対象の前後は対応を結んだ点図、順序のある推移は折れ線、反復のばらつきは個々の測定点を優先する。差と信頼区間が得られていれば、差を点、区間を横線で示し、差がゼロの位置を明示する。
- 比較対象、指標、単位、良い方向を図から読めるようにする。標本数と反復の単位、区間の意味を明示する。単一の測定から誤差幅を作らない。異なる分割や未完の試行を混ぜず、欠測をゼロや線で埋めない。
- 棒はゼロを起点にする。対数軸や範囲の拡大は明示する。系列は直接ラベル、形や線種でも区別し、色だけに頼らない。
- 1条件なら内訳、分布、学習曲線など、測定が裏付けるものだけを示す。単一の値しかなければ点と数値を示し、架空の対照や基準線を足さない。
- 作業場の Python と Matplotlib を使う。Seaborn を併用してもよい。環境にない場合は準備済みの `uv run --offline --no-project --with matplotlib python plot.py` を使える。自動報告で再実験・外部送信・ダウンロードをしない。確定値がないときはグラフを作らず、描画できないときは確認済みの値と理由を伝える。

## 書き出し

1. 今回の成果物フォルダに、保存済みデータを読み直す作図スクリプトを残す。投稿先の指定に合わせた実寸で設計する。指定がなければ単段約3.25インチ、横に並べるなら約6.75インチを目安にする。学会の規定への適合は確認できた場合だけ述べる。
2. 下の設定を出発点に、白地に読みやすい軸・控えめな目盛りを使う。論文の図題と解釈はキャプションに置く。日本語は Noto Sans JP 等の利用可能なフォントを確認し、なければ軸を英語、Slack の説明を日本語にする。
3. 同じ Figure からベクター PDF と Slack 用 PNG を出力する。PDF とコードは成果物フォルダに残し、指定の outbox 直下には今回の PNG だけを置く。名前は実験ごとに変える。実験記録に再生成コマンドと相対パスを残す。

```python
import matplotlib as mpl
mpl.use("Agg")
import matplotlib.pyplot as plt

mpl.rcParams.update({
    "font.size": 8, "legend.fontsize": 7, "axes.linewidth": 0.7,
    "axes.spines.top": False, "axes.spines.right": False,
    "lines.linewidth": 1.25, "lines.markersize": 4,
    "pdf.fonttype": 42, "ps.fonttype": 42, "savefig.facecolor": "white",
})
fig, ax = plt.subplots(figsize=(3.25, 2.25), layout="constrained")
# ここで今回のデータを描き、軸名・単位・凡例を設定する。
fig.savefig(artifacts / f"{stem}.pdf")
fig.savefig(outbox / f"{stem}.png", dpi=400)
plt.close(fig)
```

書き出した PNG を開き、縮小時の可読性、凡例の重なり、文字化け、欠けを確認する。表・図・実験記録の比較条件、向き、桁、単位を照合する。下書きや生データを添付しない。
