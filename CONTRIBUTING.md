# 開発に参加する

## 改善の提案

どのチャンネルでも「この改善を開発者に提案したい」と頼めます。本人用の下書きから GitHub を開き、[既存の提案](https://github.com/97kuek/research-agent/issues)を確認して送信します。公開前に個人名や研究内容を取り除いてください。

## 不具合の報告

- [GitHub Issues](https://github.com/97kuek/research-agent/issues) に再現手順、期待した結果、実際の結果、OS と CLI のバージョンを書いてください。
- 例には架空のデータを使い、トークンや非公開の会話は載せないでください。

- 脆弱性は [非公開報告の手順](SECURITY.md) に従ってください。
- 相手を尊重し、事実と推測を分けてください。個人への攻撃や差別的な発言は認めません。

## 対応版を知らせる

保守者は実際に対応を含む版の `RELEASE.md` に、解決した公式 Issue ごとに `Fixes #123` の形式で独立した1行を記載します。番号は実際のもので置き換えてください。検討中や見送りの番号、PR 番号には使いません。利用者は Slack で「#123 の導入を知らせて」と頼めます。

## 変更の提案

1. 最新の `main` から `fix/slack-retry` など目的の分かるブランチを作ります。
2. 動作を変えるときはテストも追加します。コミットの件名は `fix(slack): retry rate-limited requests` のように英語の命令形で書きます。
3. `main` 宛ての PR に、利用者から見た変更と確認手順を書きます。[Checks](.github/workflows/check.yml) が通ってからマージします。
4. マージ後は未反映の変更がないことを確認し、使い終えたブランチと作業ツリーを削除します。

## 手元での確認

Linux の新しい checkout で次を実行します。テストに Slack やモデルの認証情報は不要です。

```sh
uv sync --locked --python 3.12
uv run --locked python -m unittest discover -s tests
uvx ruff@0.17.7 check src tests eval .agents/hooks
checks=$(mktemp -d)
ln -s "$PWD/src" "$checks/research_agent"
uvx ty@1.4.0 check src eval --extra-search-path "$checks" --error-on-warning
uv audit --locked --python-platform linux
```

対象は Linux、Python 3.12、Slack 1ワークスペースです。保守者がリリース前に依存監査、Slack 権限の差分、上流と両 CLI の変更を確認します。

実装の分け方は[コードの構成](SPEC.md#コードの構成)を参照してください。
