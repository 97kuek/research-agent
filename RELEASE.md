# Research Agent for Slack v0.4.1

- 定期実行の登録や変更が失敗したとき、成功のチェックを付けず、集計にも失敗として記録します。
- 保存済みの会話が見つからない場合、同じスレッドの直近の投稿と研究メモを使って一度だけ再開します。
- 会話の引き継ぎでは、この assistant の Bot ID を確認し、別のアプリの投稿を除外します。

設定の変更は不要です。[更新手順](https://github.com/97kuek/research-agent/blob/v0.4.1/SPEC.md#更新時の注意)
