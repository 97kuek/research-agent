# HTML の雛形と部品

この資料と同じフォルダにある [template.html](template.html) を作業場に複製する。表紙と本文1枚が入っている。CSS は埋め込み済み。ファイル名、題、言語を資料に合わせ、所属・発表者・発表日・フッターには確認できた情報を使う。各ページは `.deck` 直下の `section.slide` にする。

## ページの組み立て

[components.html](components.html) の「部品:」で必要な例を探し、該当する `section` の構造を使う。例の数値や出典は見本。見出しは `.ttl`、要点は `.lead` に2行まで、根拠は `.body`、出典は `.cite` に置く。空の `.foot` にページ番号が付く。

| 用途 | 部品と目安 |
| --- | --- |
| 全体の位置を示す | 目次 `.toc` と章扉 `.section`。短い発表は本題から入る |
| 条件を照合する | 標準表 `table.std`、手法と指標の成績表 `table.bt`。項目は左、数値は右揃え。表題は上 |
| 図を説明する | `figure.fig` の下に `figcaption`。説明と並べるときは `.cols`。図の文字が小さければ図を単独で見せる |
| 処理の流れを示す | SVG の文字は `text`。水平・垂直の線を基本に、前後の図で同じ処理は同じ位置に置く |
| 式・実装・出典を示す | 数式は MathML と `.eq`、コードは `pre.code`、文献は `ol.refs` |

白地に黒・グレー・紺。標準は見出し30、本文22、注16px。強調する場所を絞り、色とラベルを併用する。詰まったら重複を削り、意味の切れ目でページを分ける。編集できる文字は HTML や SVG で保つ。単体配布では画像も data URI で埋め込み、外部フォントやアプリへの依存を確認する。

## 点検して渡す

ブラウザ幅を 1440px にして、画像とフォントの読み込み後に [check.js](check.js) をページ上で評価する。例えば Python の Playwright が使える場合は次の形で全ページを画像にする。検査用のコードは配布する HTML から分ける。

```python
# page は作成した資料を開いたページ。assets と preview は Path。
page.set_viewport_size({"width": 1440, "height": 900})
page.wait_for_load_state("load")
print(page.evaluate((assets / "check.js").read_text(encoding="utf-8")))
for i, slide in enumerate(page.locator(".deck > section.slide").all(), 1):
    slide.screenshot(path=preview / f"{i}.png")
```

ページ数を骨子と照合し、はみ出し、配色や文字サイズの乱れ、仮置き、画像の欠落を直す。全画像で日本語の字形、文節での改行、図と本文の対応を確認する。PDF を求められたら CSS の用紙サイズと背景を有効にして印刷し、1枚1ページで出ているか確認する。描画できない環境では未確認のページと項目を伝える。
