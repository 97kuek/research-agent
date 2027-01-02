# Research Agent の開発

[ドキュメント一覧](docs/README.md) · [要件定義書](docs/requirements.md) · [既知の問題](docs/known-issues.md)

[設計思想](AGENTS.md)は Claude Code と Codex で共通。`CLAUDE.md` は `AGENTS.md` を参照する。

## 公式版と研究室の使い分け

普段は[公式版をクローン](docs/setup.md)して使う。夜間の棚卸しで得た知識や設定は、各導入先に残る。

| 例 | 扱い |
| --- | --- |
| 水槽ごとの集計方法や研究室の手続き | 研究の `AGENTS.md` や共有メモリーに残す |
| どの研究室でも起こる開始ボタンの不具合 | 管理者が公開内容を選び、架空の再現例・期待する動作・実際の動作を公式版に報告する |
| 他の研究室でも役立つコードやスキルの修正 | 必要な場合だけフォークし、汎用的な差分と検証例をプルリクエストにまとめる |

導入先での変更承認と、公式版への提案は別の判断。Bot の[自動反映](docs/operations.md#bot-のコードを改善する)は設定したリポジトリだけを対象とする。

## 動作環境

- Linux、Python 3.12 以降、Git、uv、tmux を使う。[初回セットアップ](docs/setup.md)の `uv sync --locked` で Python の依存関係をそろえる。
- Claude Code は 2.1.295 以降。Codex CLI の動作確認版は 0.177.4。どちらか一方でも使える。
- [メモリー](docs/memory-design.md#起動時の確認)と[実験終了後の作図](docs/operations.md#実験の図を論文に使う)には bubblewrap、文書とスライドの PDF 変換には LibreOffice が必要。表計算の添付は原本を両 CLI に渡す。

## 変更するときの約束

- `config/.env` の値は読まない・表示しない。非公開の会話や研究記録、`runtime/` のログをテスト、デモ、Git に持ち込まない。外部への投稿や共有には利用者の明示的な許可が必要。
- Python コードは `src/` 直下に置く。CLI の処理から Slack の処理を呼ばない。変更は論理単位でコミットし、メッセージは英語の命令形で書く。
- コメント、docstring、利用者向けの説明は日本語で書く。[README](README.md) は実例、頼み方、権限、導入への案内に絞る。
- [Slack の設定](config/slack-manifest.yaml)を変えたら、[導入ガイド](docs/setup.md)末尾の `[slack-app]` の `manifest_json=` 以降を次の出力に置き換える。招待のテストで両方の設定を照合する。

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

| 作業 | コマンド |
| --- | --- |
| 招待と研究フォルダの確認 | `uv run python -m unittest discover -s tests -k test_onboarding -k test_registry` |
| 定期実行の確認 | `uv run python -m unittest discover -s tests -k test_jobs -k test_scheduler` |
| スキルの読み込み・スライドの出力・作図の確認 | `uv run python -m unittest discover -s tests -k guide -k skill -k slide -k figure` |
| 反映前の全件確認 | `uv run python -m unittest discover -s tests --durations 5` |

Slack、Notion、モデル、GPU はテスト用の応答を使う。実際の権限や表示、図の読みやすさは人が評価する。ローカルソケットが使えない環境では一部のテストがスキップされる。

### 機能ごとのテスト

- **テストを選ぶ**　[機能ごとの確認範囲](docs/validation.md#機能ごとの確認範囲)から、変更で起こりうる失敗を選ぶ。CLI 更新時は再開、権限、利用量を確認する。
- **統合する**　同じ会話やカードの続きは一度の実行で確かめる。表記の違いは入力の処理だけを `subTest` で比べる。権限の取り違え、二重実行、記録消失は発生時点ごとに確認する。
- **反映する**　[再起動と移行の手順](docs/operations.md#更新時の注意)を確認する。中断時は[実行と配信の記録](docs/operations.md#終了報告が届かないとき)を照合する。

## 設計を見直すとき

[常駐型エージェントの利用者レビュー](docs/always-on-research.md#利用者レビューから学ぶ)で、何が楽になり、どこで手戻りが起きたかを調べる。自分たちの利用者が困った場面を架空の事例で再現し、[返信例と評価方法](docs/always-on-research.md#研究のスレッドで試す返答)を使って比較する。

[FreeHand](https://github.com/microsoft/FreeHand) と [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents) を設計の参考にしている。処理を増やす前に、既存の CLI、[スキル](.agents/skills/README.md)、ツールで解けるかを試す。モデルの更新時には、以前の弱点を補う指示や処理を外して同じ課題を試す。

## 改善を共有する

| 目的 | 共有先 | 添えるもの |
| --- | --- | --- |
| 役に立った使い方を紹介 | Discussions の Show and tell（有効化後） | 公開できる入力、分野、モデル、判断できたこと |
| 不具合や改善の相談 | [Issue](https://github.com/97kuek/research-agent/issues/new/choose) | 困った場面、架空の再現例、実際と期待する結果、版 |
| 変更を提案 | Pull Request | 変更前後の試行、関連テスト、人が確認した範囲 |


公開できる架空の入力を使い、両 CLI で[変更前後を比較する](docs/release.md#分野の違う相談を試す)。新しいスキルには判断の根拠、保留する条件、出典と利用条件を添える。[GitHub Actions](.github/workflows/ci.yml) で初回診断と自動テストを実行し、[試用手順](docs/release.md)に沿って人が Slack で確かめる。
