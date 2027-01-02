# lab-seminar の雛形と部品

この資料と同じフォルダにある [template.html](template.html) を作業場に複製する。表紙と本文1枚が入っている。埋め込み済みの CSS と様式名を保ち、題、言語、`.deck` 直下の `section.slide` を編集する。所属・発表者・発表日には確認できた情報を使う。必要なフッターは別の `style` に `:root{--foot-text:"…"}` を追加する。

## ページの組み立て

[components.html](components.html) の「部品:」で必要な例を探し、該当する `section` の構造を使う。見本の数値・出典・強調は今回の根拠に合わせて書き直す。`.ttl` に短い見出し、`.lead` に要点を2行まで、根拠は `.body`、出典は `.cite` に置く。空の `.foot` にページ番号が付く。

| 用途 | 部品と目安 |
| --- | --- |
| 全体の位置を示す | 目次 `.toc` と章扉 `.section`。短い発表は本題から入る |
| 条件を照合する | 標準表 `table.std`、手法と指標の成績表 `table.bt`。項目は左、数値は右揃え。表題は上 |
| 図を説明する | `figure.fig` の下に `figcaption`。説明と並べるときは `.cols`。図の文字が小さければ図を単独で見せる |
| グラフや手法図を貼る | 新規・修正は `scientific-figures` で先に描く。説明用の模式図も、完成PNGを `<figure class="fig"><img src="data:image/png;base64,…" alt="…"></figure>` に埋め込む。元の比率と色を保ち、同じ処理は同じ位置に置く |
| 式・実装・出典を示す | 数式は MathML と `.eq`、コードは `pre.code`、文献は `ol.refs` |

白地に黒・グレー・紺。標準は見出し30、本文22、注16px。強調する場所を絞り、色とラベルを併用する。詰まったら重複を削り、意味の切れ目でページを分ける。ページの文字は HTML で保つ。画像は data URI で埋め込む。

## 書体をそろえる

作業用の HTML は雛形のまま編集する。完成時に同梱の [埋め込み用スクリプト](../scripts/embed_font.py) で Noto Sans JP とライセンスを入れる。下の `assets` はこの資料があるフォルダ。入力を残し、出力は新しいファイル名にする。

```sh
python3 "$assets/../scripts/embed_font.py" draft.html slides.html
```

修正するときは作業用の HTML を直し、もう一度書き出す。完成済み HTML の画像だけを交換するときは、埋め込み済みのフォントとライセンスを残し、画像を差し替えたコピーを検査する。本人が別の様式を指定した場合だけ `--custom-template` を付け、その様式の見本と全ページを照合する。

## 点検して渡す

`lab-seminar` ではブラウザ幅を 1440px にして、画像とフォントの読み込み後に [check.js](check.js) をページ上で評価する。例えば Python の Playwright が使える場合は次の形で全ページを画像にする。検査用のコードは配布する HTML から分ける。

```python
# page は完成版を開いたページ。expected は骨子の枚数。assets と preview は Path。
page.set_viewport_size({"width": 1440, "height": 900})
page.wait_for_load_state("load")
check = (assets / "check.js").read_text(encoding="utf-8")
report = page.evaluate(check)
assert len(report["slides"]) == expected, report
assert not any(s["issues"] for s in report["slides"]), report
assert not (report["drafts"] or report["unresolved"] or report["missing"]), report
for i, slide in enumerate(page.locator(".deck > section.slide").all(), 1):
    slide.screenshot(path=preview / f"{i}.png")
```

ページ数を骨子と照合し、はみ出し、配色や文字サイズの乱れ、仮置き、画像の欠落を直す。全画像で日本語の字形、文節での改行、図と本文の対応を確認する。PDF を求められたら CSS の用紙サイズと背景を有効にして印刷し、1枚1ページで出ているか確認する。描画できない環境では未確認のページと項目を伝える。

### 図だけ差し替えるとき

元版を `before`、修正版を `page` に同じブラウザ幅で開く。上の `report = page.evaluate(check)` を次に置き換える。

```python
before.set_viewport_size({"width": 1440, "height": 900})
before.wait_for_load_state("load")
inspect = "layoutBaseline => " + check
baseline = before.evaluate(inspect, None)["layout"]
report = page.evaluate(inspect, baseline)
```

ページ数と本文の変更、文字や画像枠の位置・寸法の差（1px超）を検出する。新しい図の縦横比で本文が動いたら、元の画像の表示幅と高さを `img` に指定し、`object-fit: contain` で図の比率を保つ。修正後に再検査し、投影時に文字が読めるか確かめる。
