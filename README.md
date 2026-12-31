# Research Agent

Slack で実験を頼むと、**結果と次に試すこと**が届きます。Claude Code と Codex に対応しています。

[導入手順](docs/setup.md) · [使い方](docs/features.md) · [ドキュメント一覧](docs/README.md)

## 実験例　長文の中央に根拠があると、正答率は下がる？

2,468トークンの文章で Qwen に10問出すと、根拠が冒頭か末尾なら **全問正解**、中央なら **4問正解** でした。

<img src="docs/images/slack/experiment-result.png" width="478" alt="Slack の実験報告。文章の長さを6段階に変え、冒頭・中央・末尾の正答率を表で比較">
<img src="docs/images/slack/experiment-accuracy.png" width="350" alt="冒頭の正答率は全条件で100%。末尾は文章が長くなると下がり、11,268トークンでは10%">

<details>
<summary>実験前の提案を見る（旧画面）</summary>

前回は長文の測定が抜けていたため、入力の長さを6段階に分けて比べる実験を用意しました。

<img src="docs/images/slack/experiment-demo.png" width="672" alt="根拠の位置ごとに折れ線を描く提案と、実験スレッドへのリンク">

</details>

## 呼び出し方

研究チャンネルで `@Research Agent` を選んで話しかけます。続きは同じスレッドに返信してください。

| やりたいこと | Slack での頼み方 |
| --- | --- |
| 先行研究を探す | この問いに近い論文を3本選んで。どれから読むといい？ |
| 実験を計画する | 検索結果を5件から10件に増やすと、正答数と待ち時間はどう変わる？ |
| 結果を共有する | 前回の結果を図にして、ゼミ用のスライドにまとめて |
| 調査を繰り返す | 毎週月曜の朝9時に、新着論文を紹介して |

**1チャンネルに1研究、1スレッドに1実験。** 実験案の **開始** を押すと、専用スレッドに分析を含む報告見込みが届きます。

## 権限

実験は依頼者が承認し、Bot の Linux ユーザー権限で動きます。依頼・添付・返信はチャンネルの参加者に見えます。[承認が必要な操作](docs/operations.md#ボタンが必要な操作)

## 初回セットアップ

Linux サーバーと、Claude Code または Codex CLI を用意します。[導入ガイド](docs/setup.md) に沿って Slack アプリを作り、管理チャンネル、研究チャンネルの順に招待します。

[運用とトラブル対応](docs/operations.md) · [スキルを追加する](.agents/skills/README.md#スキルを追加するとき) · [開発に参加する](CONTRIBUTING.md)
