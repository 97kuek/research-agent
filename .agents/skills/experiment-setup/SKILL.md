---
name: experiment-setup
metadata:
  research-agent: experiment
description: Research Agent で実験コードを書くとき、開始カードや次の実験を提案するときに読む。測定値の形式、出力先、起動条件を確認する。
---

# 実験の準備

Bot で実験を開始する前に、研究の問いと、結果次第で何を決められるかを確認する。

## 測定と保存

- 実験ノートに残す測定値を標準出力に1行ずつ出す。形式は `METRIC {"name":"accuracy","value":91.2,"unit":"%"}`。値は有限の数値、単位がなければ `"1"` を使う。
- Bot は起動時に結果用の `AGENT_EXPERIMENT_DIR` と図用の `RESEARCH_FIGURE_DIR` を設定する。ファイルを作るときは各環境変数が示すディレクトリに保存する。図の候補は PNG にする。

## 開始カード

`propose_experiment` で本人に開始を提案する。起動は Bot に任せる。

- `title` は比較内容が分かる短い実験名。先頭の「▶︎」は Bot が付ける。`question` に問いと判断への影響を一文で残す。
- `command` は作業場にある `python ファイル.py` か `python -m モジュール` に引数を足した1件。Bot が作業場の .venv（なければ Bot）の Python に `-E -s` を付ける。
- `gpu_index` は CPU なら -1、GPU なら物理番号を1つ。使用中でも対象を特定できれば提案できる。本人が開始するときに Bot が空きを再確認する。プログラムから見える GPU は1枚で、番号は 0。
- 過去の実測や処理速度から見積もれるときだけ `estimated_seconds` に所要秒数を渡す。Bot は同じ条件での実績を優先する。
