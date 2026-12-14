# 開発に参加する

## 問題を報告する

- GitHub Issues に、再現手順、期待した結果、実際の結果、使った OS と CLI の版を書いてください。
- サンプルには架空のデータを使ってください。トークンや非公開の投稿を含む問題は、詳細を伏せて管理者に非公開の連絡先を問い合わせてください。

## 変更を提案する

1. 最新の `main` から、目的が分かる作業ブランチを切ります。例は `feat/thread-summary`、`fix/slack-retry` です。
2. 一緒に取り消せる変更を1コミットにまとめます。挙動を変える場合は、その挙動を確かめるテストも含めてください。
3. `main` 宛てにプルリクエストを開き、利用者から見た変更と確認手順を書きます。CI の `Checks` が通ったらマージします。取り込み済みの修正を取り消すときも、新しいコミットを使います。

コミットの件名は Conventional Commits 形式で、説明を英語の命令形にします。対象が明確になるときは括弧に範囲を入れます。

```text
feat(slack): show token usage in thread replies
fix(storage): preserve approvals across restarts
docs: explain how to configure a workspace
```

種類は機能追加が `feat`、修正が `fix`、挙動を変えない整理が `refactor`。文書・テスト・CI・ビルドのみの変更には `docs`・`test`・`ci`・`build` を使います。

## ローカルで検証する

Linux のリポジトリルートで実行します。Slack やモデルの認証情報は不要です。依存関係の向きや実行時の動作は[技術仕様](SPEC.md)を参照してください。

```sh
uv sync --locked --python 3.12
uv run python -m unittest discover -s tests
uvx ruff@0.17.7 check src tests examples
uv run python examples/calendar/compare.py /tmp/calendar.svg
cmp /tmp/calendar.svg examples/calendar/result.svg
```
