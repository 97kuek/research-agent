# Research Agent の開発

[ドキュメント一覧](docs/README.md) · [要件定義書](docs/requirements.md) · [既知の問題](docs/known-issues.md)

[設計思想](AGENTS.md)は Claude Code と Codex で共通。`CLAUDE.md` は `AGENTS.md` を参照する。

## 動作環境

- Linux、Python 3.12 以降、Git、uv、tmux を使う。[初回セットアップ](README.md#初回セットアップ)の `uv sync --locked` で Python の依存関係をそろえる。
- Claude Code は 2.1.295 以降。Codex CLI の動作確認版は 0.177.4。どちらか一方でも使える。
- [メモリー](docs/memory-design.md#起動時の確認)と[実験終了後の作図](docs/operations.md#実験の図を論文に使う)には bubblewrap、文書とスライドの PDF 変換には LibreOffice が必要。表計算の添付は原本を両 CLI に渡す。

## 変更するときの約束

- `config/.env` の値は読まない・表示しない。非公開の会話や研究記録、`runtime/` のログをテスト、デモ、Git に持ち込まない。外部への投稿や共有には利用者の明示的な許可が必要。
- Python コードは `src/` 直下に置く。CLI の処理から Slack の処理を呼ばない。変更は論理単位でコミットし、メッセージは英語の命令形で書く。
- コメント、docstring、利用者向けの説明は日本語で書く。[README](README.md) は概要、呼び出し方、権限、初回セットアップの4節に絞る。
- [Slack の設定](config/slack-manifest.yaml)を変えたら、README 末尾の `[slack-app]` の `manifest_json=` 以降を次の出力に置き換える。招待のテストで両方の設定を照合する。

```bash
uv run python -c 'import json, yaml, urllib.parse as u; print(u.quote(json.dumps(yaml.safe_load(open("config/slack-manifest.yaml")), ensure_ascii=False, separators=(",", ":")), safe=""))'
```

## 変更箇所を決める

まず[既存の指示やスキル](.agents/README.md)で対応できるかを確かめる。本体の変更が必要なら[処理ごとの担当コード](docs/architecture.md#どこを変更するか)を調べる。

| 変更するもの | 併せて確認すること |
| --- | --- |
| 研究フォルダ・実験ノート | [研究の記録の使い分け](docs/research-memory.md)と[保存形式・照合条件](docs/database.md) |
| モデルや CLI | [会話の引き継ぎ](docs/architecture.md#会話と記録の引き継ぎ)と[利用量の計測](docs/architecture.md#モデルの利用量) |
| 利用者に見える挙動 | [要件と確認例](docs/requirements.md)と[使い方](docs/features.md) |

影響する文書を更新し、実装途中の差は[既知の問題](docs/known-issues.md)に分ける。

## 動作確認と更新

- 普段は[機能ごとの確認範囲](docs/validation.md#テストを整理した記録)から変更に関わるものを選ぶ。招待から研究フォルダの準備までは `uv run python -m unittest discover -s tests -k test_onboarding -k test_registry`、定期実行は `-k test_jobs -k test_scheduler` で絞れる。
- 反映前は `uv run python -m unittest discover -s tests --durations 5` で全件を確認する。Slack とモデル API は呼ばない。ローカルソケットが使えない環境では連携の一部がスキップされる。CLI の更新時は再開、権限、利用量の形式も確認する。
- 同じ操作で入力だけが異なる場合は `subTest` で失敗した条件を示す。実際のファイル生成や通信はその動作を確かめるテストに絞り、権限、二重実行、中断後の復旧はそれぞれ失敗を再現できる形で残す。
- 本番への反映前に[更新時の注意](docs/operations.md#更新時の注意)で再起動の要否と移行手順を確認する。中断後は[実行記録と配信状況](docs/operations.md#終了報告が届かないとき)を照合する。

## 機能ごとのテスト

**消すとどんな失敗を見逃すか**で残すテストを決める。同じ不具合を複数の場所で再現していたら、利用者の操作から結果まで追えるものを優先する。権限の取り違え、二重実行、記録の消失は、発生するタイミングが異なれば別々に確かめる。

自動テストは Slack、Notion、モデルの応答と GPU の状態を模擬する。実際の権限や表示、図の読みやすさは人が確認する。整理した箇所で不具合が起きたら、その事例を再現してから直す。

## 設計を見直すとき

[常駐型エージェントの利用者レビュー](docs/always-on-research.md#利用者レビューから学ぶ)で、何が楽になり、どこで手戻りが起きたかを調べる。自分たちの利用者が困った場面を架空の事例で再現し、[返信例と評価方法](docs/always-on-research.md#研究のスレッドで試す返答)を使って比較する。

[FreeHand](https://github.com/microsoft/FreeHand) と [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents) を設計の参考にしている。処理を増やす前に、既存の CLI、[スキル](.agents/skills/README.md)、ツールで解けるかを試す。モデルの更新時には、以前の弱点を補う指示や処理を外して同じ課題を試す。

## 改善を共有する

| 目的 | 共有先 | 添えるもの |
| --- | --- | --- |
| 役に立った使い方を紹介 | Discussions の Show and tell（有効化後） | 公開できる入力、分野、モデル、判断できたこと |
| 不具合や改善の相談 | [Issue](https://github.com/97kuek/research-agent/issues/new/choose) | 困った場面、架空の再現例、実際と期待する結果、版 |
| 変更を提案 | Pull Request | 変更前後の試行、関連テスト、人が確認した範囲 |

- **研究室の外に出す前に**　架空の例で同じ現象が起きることを確認します。実際の会話やログ、未公開資料、認証情報は手元に残します。Bot の管理チャンネルから公開リポジトリへの自動送信はありません。
- **スキルで試す**　[共通の置き場所と書式](.agents/skills/README.md#スキルを追加するとき)を使います。新しいスキルには架空の入力、判断に使う根拠、答えを保留する条件、出典と利用条件を添えます。
- **人が評価する**　[分野の違う相談](docs/release.md#分野の違う相談を試す)も使い、両 CLI で改善前後を比較します。未確認の組み合わせを明記します。
- **動作確認**　[GitHub Actions](.github/workflows/ci.yml) は認証情報のない状態で導入診断と自動テストを実行します。実際の Slack での試用手順は[公開前の確認](docs/release.md)にまとめています。
