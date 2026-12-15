# Research Agent for Slack の設計思想

Slack で研究を頼んだ人が、実験中は席を離れ、戻ったら同じスレッドで結果と次の判断に必要なことを読めるようにする。

## 変更に迷ったとき

- **会話はスレッドごと、研究は作業場ごとに続ける。** 実験の条件と結果は `EXPERIMENTS.md`、今の方針と理由は `RESEARCH.md`、繰り返し守る原則は作業場の `AGENTS.md` に残す。原則の追加と研究間の共有は本人が選ぶ。テーマ固有の資料はこのリポジトリに置かない。
- **意図と文章はモデルに任せ、実行の可否はコードで決める。** 「毎朝まとめて」なら時刻を聞き返す。権限、承認の消費、投稿先、重複実行はサーバーが検査する。進捗は Slack 標準の状態とプラン、承認は操作ごとのボタンを使う。
- **モデルを替えても作業を続けられるようにする。** 同じ研究用の作業場では Claude Code と Codex が同じ Linux ユーザー、環境、承認規則を使う。CLI 固有の差はアダプターで吸収する。
- **実験と定期実行は会話が終わっても続く。** 実験の開始と終了を記録し、結果不明のまま再実行しない。棚卸しや週次レポートは共通の定期実行に登録する。運用チャンネルへ渡すのは集計値だけ。

## このリポジトリで守ること

- このファイルと `CLAUDE.md` は開発用。Slack の共通指示は [.agents/prompts/assistant.md](.agents/prompts/assistant.md)、研究の共通原則は [executor.toml](.agents/prompts/executor.toml) の `[research].instructions` に置く。モデル向けの定型文は用途別 TOML、Slack の表示文は表示するモジュールに置く。
- `src/` の依存は `infrastructure → application → domain`。入出力の契約は使う側で定義する。Slack と CLI は相互に import しない。[依存方向のテスト](tests/test_architecture.py)を保つ。
- アプリは `assistant`、会話は `thread`、1回の依頼は `turn`。コメントと文書は日本語で書く。README は概要・デモ・初回セットアップの3節に保つ。仕組みは [SPEC.md](SPEC.md)、開発手順は [CONTRIBUTING.md](CONTRIBUTING.md) を参照する。

## 稼働中の環境を扱うとき

- `config/.env` の値は読まない・表示しない。非公開の会話や研究記録をテスト、デモ、Git に持ち込まない。
- [更新手順](SPEC.md#更新時の注意)を確認する。Python の再読み込みでも進行中の依頼が中断する。サービス全体の停止・再起動は実験も止める。
- `run.sh` は実行中の Bash が少しずつ読む。別ファイルを用意して `mv` で置き換える。作業場の移動は既存の CLI セッションの再開に影響する。
