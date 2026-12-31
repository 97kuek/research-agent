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

## コードの構成

変更する箇所は[処理ごとの担当コード](docs/architecture.md#どこを変更するか)で確認する。指示やスキルの変更で足りる場合は[エージェントの設定](.agents/README.md)を参照する。

## 研究の記録

研究者が扱うファイルの使い分けは[研究ごとの記録](docs/research-memory.md)、テーブルの定義や照合条件は[DB 設計書](docs/database.md)にまとめる。

## セッションと計測

モデルを変更するときは[引き継ぐ会話の範囲](docs/architecture.md#会話と記録の引き継ぎ)と[利用量の計測方法](docs/architecture.md#モデルの利用量)を確認する。

## 動作確認と更新

- 挙動を変えるときは、[要件と確認例](docs/requirements.md)、[担当コード](docs/architecture.md)、[保存形式](docs/database.md)、[使い方](docs/features.md)のうち影響する文書を更新する。実装途中の差は[既知の問題](docs/known-issues.md)に分ける。
- 本番の再起動は進行中の依頼や実験を中断し得る。稼働状況を確かめてから更新する。実行中の `scripts/run.sh` を変更する際は別ファイルを用意して `mv` で置き換える。
- 普段は変更した機能だけを試す。例えば招待から最初の会話までは `uv run python -m unittest discover -s tests -k test_onboarding -k test_invite_events`、定期実行は `-k test_jobs -k test_scheduler -k test_notion_schedule` で絞れる。
- 反映前は `uv run python -m unittest discover -s tests --durations 5` で全件を確認する。Slack とモデル API は呼ばない。ローカルソケットが使えない環境では連携の一部がスキップされる。CLI の更新時は再開、権限、利用量の形式も確認する。
- 同じ操作で入力だけが異なる場合は `subTest` で失敗した条件を示す。実際のファイル生成や通信はその動作を確かめるテストに絞り、権限、二重実行、中断後の復旧はそれぞれ失敗を再現できる形で残す。
- `src/`、`scripts/`、依存関係、環境変数の変更は再起動で反映する。`.agents/profiles/` とチャンネル設定の内容は依頼ごとに読む。旧形式の実験カードとセッション ID は[起動時に移行する](docs/operations.md#更新時の注意)。
- 再起動で停止した通常の依頼は、次回起動時に1回だけ続行を試みる。承認した操作の途中なら実行許可を失効させ、再実行せずに知らせる。定期実行は保存済みの配信待ちを引き継ぐ。実行中や送信中に停止して結果が不明な回は再試行しない。

## 機能ごとのテスト

**消すとどんな失敗を見逃すか**で残すテストを決める。同じ不具合を複数の場所で再現していたら、利用者の操作から結果まで追えるものを優先する。権限の取り違え、二重実行、記録の消失は、発生するタイミングが異なれば別々に確かめる。

自動テストは Slack、Notion、モデルの応答と GPU の状態を模擬する。実際の権限や表示、図の読みやすさは人が確認する。[過去の整理で減らした確認](docs/validation.md#テストを整理した記録)で不具合が起きたら、その事例を再現してから直す。

## 設計を見直すとき

[常駐型エージェントの利用者レビュー](docs/always-on-research.md#利用者レビューから学ぶ)で、何が楽になり、どこで手戻りが起きたかを調べる。自分たちの利用者が困った場面を架空の事例で再現し、[返信例と評価方法](docs/always-on-research.md#研究のスレッドで試す返答)を使って比較する。

[FreeHand](https://github.com/microsoft/FreeHand) と [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents) を設計の参考にしている。処理を増やす前に、既存の CLI、[スキル](.agents/skills/README.md)、ツールで解けるかを試す。モデルの更新時には、以前の弱点を補う指示や処理を外して同じ課題を試す。
