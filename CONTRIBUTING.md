# 開発に参加する

## 不具合の報告

- GitHub Issues に再現手順、期待した結果、実際の結果、OS と CLI のバージョンを書いてください。
- 例には架空のデータを使い、トークンや非公開の会話は載せないでください。

## 変更の提案

1. 最新の `main` から `fix/slack-retry` など目的の分かるブランチを作ります。
2. 動作を変えるときはテストも追加します。コミットの件名は `fix(slack): retry rate-limited requests` のように英語の命令形で書きます。
3. `main` 宛ての PR に、利用者から見た変更と確認手順を書きます。[Checks](.github/workflows/check.yml) が通ってからマージします。

## 手元での確認

Linux で次を実行します。テストに Slack やモデルの認証情報は不要です。

```sh
uv sync --locked --python 3.12
uv run --locked python -m unittest discover -s tests
uvx ruff@0.17.7 check src tests eval .agents/hooks
uvx ty@1.4.0 check src --error-on-warning
```

実装の分け方は[コードの構成](SPEC.md#コードの構成)を参照してください。
