# 常駐型エージェントから学ぶ返信の設計

**研究者がスレッドを一度読んで、次の実験を決められるようにする。** まず結論と比較した数値を示し、手順や経緯は必要なときにたどれるようにする。

[返信例](#研究のスレッドで試す返答) · [改善の測り方](#改善の測り方) · [現在の仕様](requirements.md)

## 利用者レビューから学ぶ

2026年12月28日調査。公式資料と、依頼から結果の確認までを追える日英の利用記録を比較した。製品名から詳しい事例を読める。

| 製品と詳しい調査 | どこで手間が減り、どこで増えたか | 研究の場面で試すこと |
| --- | --- | --- |
| [Meta Muse](meta-muse.md) | 調べた範囲を明示すると、本人が結果を照合できた。[Slack と予定の検証](https://visk.co.jp/blog/meta-muse-review)　過去の依頼に関連した発見を喜ぶ人も、関係の薄い通知に困る人もいる。[利用者同士のやりとり](https://www.reddit.com/r/MuseAgent/comments/1yfgzua/did_your_muse_get_extremely_proactive_lately/) | 論文の探索では検索範囲と除外条件を添える。継続監視は合意したテーマと期間だけに限る。 |
| [Claude Duet](claude-duet.md) | 中止連絡の発見、返信案、別途必要な予定変更の確認まで続いた。[社内検証](https://visk.co.jp/blog/claude-duet-japan-gmail-slack)　送信を許可したのに送信済み一覧で確認できなかった例もある。[大学研究者による3日間の記録](https://note.com/wildriver/n/n6e89c66c6abc) | 追試案と判断理由を用意する。承認後にジョブの登録を照合し、開始できたかを別に確かめる。 |
| [OpenAI Dots](openai-dots.md) | 実験と資料を照合し、記事を作る負担が減った。[実験から公開までの記録](https://qiita.com/daikubo/items/6542ba39a91e0abf7aa6)　委任先の承認待ちが元の会話へ届かず、夜間に待機した例もある。[2週間の利用記録](https://note.com/amon_1995/n/n24a7aa103721) | 判断が要る箇所を元のスレッドに戻し、止まった条件と続けられる条件を分ける。 |


## 呼び名と研究室の知識をどう分けるか

2026年12月30日に確認した公式資料を、[Research Agent のメモリー設計](memory-design.md)の参考にした。

| 製品 | 記憶の範囲と訂正方法 |
| --- | --- |
| [Muse](https://muse.ai/security-and-privacy) | 本人が `MEMORY.md` を開ける。特定の人や話題を忘れるよう頼むと、関連ファイルも可能な範囲で探す。[会話を消しても記憶が残る場合がある](https://www.meta.com/help/superintelligence/2225571704857152/)。 |
| [Claude Duet](https://support.claude.com/en/articles/11817273-use-claude-s-chat-search-and-memory-to-build-on-previous-context) | 本人の Claude の記憶を読み書きする。設定で確認できる記憶のほかに、Duet の作業メモがある。保存ファイル名は未確認。 |
| [Claude Tag](https://claude.com/docs/claude-tag/users/memory) | 担当や決定はチャンネルごとに記録する。公開チャンネルから全体のノートに書ける。非公開チャンネルからは全体のノートを読めるが、書き込み先はそのチャンネルに限る。 |

- **個人**　呼び名や話し方は Slack のワークスペースと本人の ID に結び付ける。[本人が確認・訂正・削除できる](memory-design.md)。
- **研究室**　「私の先輩」は話し手によって変わる。担当者を共有するときは出所、確認日、共有先を残す。
- **研究**　条件と測定値は[実験ノート](research-memory.md)に残す。個人の相談は夜間の共有候補から外す。

## 返答を場面ごとに比べる

| 場面 | 参考になる振る舞い | Slack での設計 |
| --- | --- | --- |
| 引き受ける | Dots は比較の観点を先に置き、後から届いた上限を反映する。[会話例](https://learn.chatgpt.com/docs/dots#message-or-call-your-dot) | すぐ答えられる質問は直接返す。長い比較では、何と何をどの指標で比べるかを進捗に出す。 |
| 途中で条件が変わる | Muse は進行中も依頼を受け、簡潔な状況と詳細な活動履歴を分ける。[設計の解説](https://muse.ai/blog/how-we-designed-muse) | 変更前に開始した実験と、新しい条件で走る実験を明示する。同じスレッドの依頼は順に処理する。 |
| 判断を戻す | Duet は対象と内容を見せて許可を扱う。[操作の確認](https://claude.com/resources/articles/claude-duet-safety-privacy-and-security) | 理由、未実行の操作、所要資源を短く書く。実験案には開始と取り消しのボタンを付ける。 |
| 結果を返す | Dots は変更した箇所、確認できる成果物、残った調査を分ける。[作業の委任](https://learn.chatgpt.com/docs/dots/tasks-and-memory) | まず前回との差。比較対象が一致しない場合は順位を保留する。表・図と数値を同じ実験にひも付ける。 |
| 休止する | [Duet の一時停止](https://academy.claude.com/ja/tutorials/use-claude-duet)と [Dots の停止](https://learn.chatgpt.com/docs/dots/controls#stop-work)では予定と進行中の仕事の扱いが異なる。 | 今後の予定、実行中の計算、通知のどれを止めたかを示す。実行先で停止を確認するまでは「停止を依頼した」と伝える。 |

### LLM とハーネスについて確認できた範囲

OpenAI は Plus 向け Dots の初期構成で主に GPT-6.2 Sol を用い、同じモデルを Dots と Codex の異なる確認方針で評価した。[OpenAI の評価報告](https://deploymentsafety.openai.com/expanding-dots-to-chatgpt-plus/improper-actions-in-consumer-tasks)　Meta は外部への通信と承認を扱う Sentinel を説明し、Anthropic は Duet の認証情報とブラウザーの隔離を説明している。[Muse の技術解説](https://muse.ai/blog/security-and-safety-for-ai-agents-our-approach-with-muse)・[Duet の技術解説](https://claude.com/resources/articles/claude-duet-safety-privacy-and-security)


## 研究のスレッドで試す返答

- [Muse の表示例](https://muse.ai/blog/how-we-designed-muse)のように、変化はグラフ、予定は時刻順に示す。[確認済みの6件を次の通知から外した例](https://visk.co.jp/blog/meta-muse-review)も参考になる。
- [Duet の朝の報告](https://claude.com/product/claude-duet)のように優先順を示し、[残った判断だけを聞く](https://visk.co.jp/blog/claude-duet-japan-gmail-slack)。
- [短すぎて意図を読み取れなかった例](https://www.reddit.com/r/MuseAgent/comments/1yt7lbw/recent_changes_in_conversation_have_me_stumped/)もある。比較対象、単位、試行数、結論を変える条件を残す。

### 架空の実験での返信例

**「昨日の実験、何件終わった？」**

> 12件すべて完了し、結果も確認済みです。

**「写真を増やしたから見落としが減ったの？」**

> 写真の枚数と明るさを同時に変えたため、どちらが効いたかは分かりません。
>
> - 変更前の見落としは100件中9件。
> - 変更後は同じ100件中4件。
>
> 次は明るさをそろえて、写真の枚数だけ変えて比べます。

**「目標は正解率90%。40条件のうち、次に一つだけ試すならどれ？」**

> **次は A を勧めます。**
>
> | 条件 | 同じ100問での正解数 |
> | --- | --- |
> | A | 92問 |
> | B | 87問 |
> | 残り38条件 | それぞれ85問以下 |
>
> **考察**　目標の90%に届いたのは A だけです。
>
> **次の一手**　同じ設定で別の100問を試し、正解率が90%に届くか確かめます。
>
> 40条件すべての結果と手順は実験ノートにあります。

**「どこで止まってる？」**

> C はメモリ不足で停止。A と B は完了です。
>
> C のメモリを倍にして再実行する場合、GPU 1台を約30分使う見込みです。

長い報告は [Slack の表](https://docs.slack.dev/reference/block-kit/blocks/markdown-block/)に判断に必要な値を残し、全件の CSV や詳しい手順を[同じスレッドに添える](../src/workspace.py)。

## Slack で確認すること

| 場面 | 確認すること | 実装と参考資料 |
| --- | --- | --- |
| 途中でモデルを替える | 問いと数値は引き継ぎ、承認は実行先ごとに確認 | [セッション](../src/sessions.py)・[会話](../src/threadstate.py)・[承認](../src/approvals.py) |
| 返信の直前に再起動する | 保存した結果だけを届け、二重実行を防ぐ | [配信の復旧](architecture.md#実行と配信の境界)・[受信確認](https://docs.slack.dev/apis/events-api/using-socket-mode/#acknowledge-events) |
| 結果や添付が一部欠ける | 終了記録、実測値、届いたファイルを照合し、不足分を特定 | [実験ノート](research-memory.md)・[常駐の設計](https://claude.com/resources/articles/building-always-on-agents)・[本文](https://docs.slack.dev/reference/methods/chat.postMessage/)・[添付](https://docs.slack.dev/reference/methods/files.completeUploadExternal/) |
| 依頼が重なる | 進捗の重複と承認の見落としを確認 | [進捗表示](../src/status.py)・[投稿制限](https://docs.slack.dev/apis/web-api/rate-limits/)・[ステータス API](https://docs.slack.dev/reference/methods/assistant.threads.setStatus/) |
| 定期実行の結果を探す | 実行時刻、配信状況、使用量を元のスレッドで確認 | [運用手順](operations.md)・[予定](../src/jobs.py)・[実行記録](../src/usage.py) |

## 改善の測り方

1. 両 CLI で同じ課題を試す。正常終了、条件の不一致、出力欠落、承認待ち、配信失敗、途中変更を含める。
2. 返信の順を入れ替え、本人に「使える結果」「止まった作業」「次の一手」を選んでもらう。
3. 正答率と誤承認件数を先に比べる。正確さが保てた案で、正答までの時間の中央値、聞き直し、開いた画面、不要な通知の数を比べる。
