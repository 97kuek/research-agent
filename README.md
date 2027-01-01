# Research Agent

Slack で研究の相談から実験、結果の共有まで。Claude Code と Codex を切り替えても、同じスレッドで続けられます。

[導入する](docs/setup.md) · [使い方](docs/features.md) · [運用とトラブル対応](docs/operations.md)

## デモ

<img src="docs/images/slack/experiment-result.png" width="478" alt="Slack の実験報告。文章の長さを6段階に変え、冒頭・中央・末尾の正答率を表で比較">
<img src="docs/images/slack/experiment-accuracy.png" width="350" alt="冒頭の正答率は全条件で100%。末尾は文章が長くなると下がり、11,268トークンでは10%">

<details>
<summary>実験前の提案を見る（旧画面）</summary>

前回は長文の測定が抜けていたため、入力の長さを6段階に分けて比べる実験を用意しました。

<img src="docs/images/slack/experiment-demo.png" width="672" alt="根拠の位置ごとに折れ線を描く提案と、実験スレッドへのリンク">

</details>

## 呼び出し方

研究チャンネルで `@Research Agent` に続けて依頼を書きます。

| やりたいこと | Slack での頼み方 |
| --- | --- |
| 先行研究を探す | この問いに近い論文を3本選んで。どれから読むといい？ |
| 実験を計画する | 検索結果を5件から10件に増やすと、正答数と待ち時間はどう変わる？ |
| 結果を共有する | 前回の結果を図にして、ゼミ用のスライドにまとめて |
| 調査を繰り返す | 毎週月曜の朝9時に、新着論文を紹介して |
| [作業ごとにモデルを選ぶ](docs/features.md#スキルごとにモデルを選ぶ) | これから作図は Opus の high でお願い |

**1チャンネルに1研究、1スレッドに1実験。** 実験案の **開始** を押すと、専用スレッドに分析を含む報告見込みが届きます。

[ドキュメント一覧](docs/README.md) · [スキルを追加する](.agents/skills/README.md#スキルを追加するとき) · [開発に参加する](CONTRIBUTING.md)
