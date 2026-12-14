# 開発に参加する

バグ報告には OS、Python と CLI の版、再現手順、期待した結果を記載してください。実際の Slack 投稿や研究ファイルはサンプルに置き換えてください。機密情報の報告先は [SECURITY.md](SECURITY.md) にあります。

## ブランチとプルリクエスト

`main` はそのまま起動できる状態に保ちます。変更は最新の `main` から短い作業ブランチを切り、`main` 宛てにプルリクエストを開いてください。ブランチ名は英小文字とハイフンで目的を表します（例 `feat/thread-summary`、`fix/slack-retry`）。

プルリクエストは一つの目的に絞り、利用者から見た変更と確認手順を書いてください。CI の `Checks` が通ったらマージし、取り込み済みの作業ブランチは削除できます。公開後の `main` は履歴を共有するため、修正や取り消しも新しいコミットで行います。

## コミット

一つのコミットには、一緒に取り込むか取り消すことができる変更をまとめます。挙動を変えるときは、その挙動を確かめるテストも同じコミットに含めてください。

件名は Conventional Commits の `type(scope): description` 形式にします。`scope` は対象が明確になるときに付け、説明は英語の命令形で短く書きます。新機能は `feat`、不具合修正は `fix`、挙動を変えない整理は `refactor`、文書・テスト・CI・ビルドだけの変更はそれぞれ `docs`・`test`・`ci`・`build` を使います。

```text
feat(slack): show token usage in thread replies
fix(storage): preserve approvals across restarts
docs: explain how to configure a workspace
```

## ローカルでの検証

Linux で以下を実行すると、Slack ワークスペースやモデルの認証情報を用意せずに変更を検証できます。

```sh
uv sync --locked --python 3.12
uv run python -m unittest discover -s tests
uvx ruff@0.17.7 check src tests examples
uv run python examples/calendar/compare.py /tmp/calendar.svg
cmp /tmp/calendar.svg examples/calendar/result.svg
```

依存方向と実装規約は [AGENTS.md](AGENTS.md)、起動・承認・復旧の仕様は [SPEC.md](SPEC.md) を参照してください。
