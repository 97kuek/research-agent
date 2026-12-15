# Research Agent v0.10.0

- 研究中のスレッドから改善要望や不具合の下書きを作れます。依頼者が内容を確認し、GitHub で公開します。
- 運用チャンネルに新版の公開と更新手順を通知します。サーバーの自動更新は行いません。

更新前に[更新手順](https://github.com/97kuek/research-agent/blob/v0.10.0/SPEC.md#更新時の注意)を確認してください。既存の jobs.toml を維持する場合、毎日の更新確認には配布例の release_check 節を追加します。初回起動時に既存の SQLite 台帳へ通知履歴用の表を追加します。
