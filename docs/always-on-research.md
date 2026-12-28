# 研究者が席に戻ったときのための常駐型エージェント

2026年12月28日調査。Meta Muse、Claude Duet、OpenAI Dots の公式資料と日英の利用記録を、依頼から離席、途中変更、承認、結果の確認、終了まで追った。ここでの Muse は Meta の個人向け製品を指す。

**最初に改善したいのは、結果を見て次の実験を決めるまでの手間だ。** 計算が終了しても、対象が一つ欠けていれば比較できない。比較できても図が届かなければ、研究者はサーバーを開き直す。元のスレッドだけでこの違いが分かるようにする。

## 利用者レビューから学ぶ

製品名のリンク先に、公式の返答例と操作の順序、好評だった点、失敗した例、調査の限界をまとめた。中央の列は当事者の記録、右列は Research Agent で試す案。

| 製品と詳しい調査 | どこで手間が減り、どこで増えたか | 研究の場面で試すこと |
| --- | --- | --- |
| [Meta Muse](meta-muse.md) | 調べた範囲を明示すると、本人が結果を照合できた。[Slack と予定の検証](https://visk.co.jp/blog/meta-muse-review)　過去の依頼に関連した発見を喜ぶ人も、関係の薄い通知に困る人もいる。[利用者同士のやりとり](https://www.reddit.com/r/MuseAgent/comments/1yfgzua/did_your_muse_get_extremely_proactive_lately/) | 論文の探索では検索範囲と除外条件を添える。継続監視は合意したテーマと期間だけに限る。 |
| [Claude Duet](claude-duet.md) | 中止連絡の発見、返信案、別途必要な予定変更の確認まで続いた。[社内検証](https://visk.co.jp/blog/claude-duet-japan-gmail-slack)　送信を許可したのに送信済み一覧で確認できなかった例もある。[大学研究者による3日間の記録](https://note.com/wildriver/n/n6e89c66c6abc) | 追試案と判断理由を用意する。承認後にジョブの登録を照合し、開始できたかを別に確かめる。 |
| [OpenAI Dots](openai-dots.md) | 実験と資料を照合し、記事を作る負担が減った。[実験から公開までの記録](https://qiita.com/daikubo/items/6542ba39a91e0abf7aa6)　委任先の承認待ちが元の会話へ届かず、夜間に待機した例もある。[2週間の利用記録](https://note.com/amon_1995/n/n24a7aa103721) | 判断が要る箇所を元のスレッドに戻し、止まった条件と続けられる条件を分ける。 |

使った機能、返答後に本人が行った確認、手戻りを具体的に読める記録を選んだ。自己申告の少数例で、公開時期も利用環境も異なる。製品全体の成功率や順位は算出できない。3製品を同じ環境で実行した比較試験は行っていない。

## 返答を場面ごとに比べる

| 場面 | 参考になる振る舞い | Slack での設計 |
| --- | --- | --- |
| 引き受ける | Dots は比較の観点を先に置き、後から届いた上限を反映する。[会話例](https://learn.chatgpt.com/docs/dots#message-or-call-your-dot) | すぐ答えられる質問は直接返す。長い比較では、何と何をどの指標で比べるかを進捗に出す。 |
| 途中で条件が変わる | Muse は進行中も依頼を受け、簡潔な状況と詳細な活動履歴を分ける。[設計の解説](https://muse.ai/blog/how-we-designed-muse) | 変更前に開始した実験と、新しい条件で走る実験を明示する。現在は同じスレッドで直列に処理するため、即時に割り込めると約束しない。 |
| 判断を戻す | Duet は対象と内容を見せて許可を扱う。[操作の確認](https://claude.com/resources/articles/claude-duet-safety-privacy-and-security) | 理由、未実行の操作、所要資源を短く書く。実行コマンドとボタンは Bot が付ける。 |
| 結果を返す | Dots は変更した箇所、確認できる成果物、残った調査を分ける。[作業の委任](https://learn.chatgpt.com/docs/dots/tasks-and-memory) | まず前回との差。比較対象が一致しない場合は順位を保留する。表・図と数値を同じ実験にひも付ける。 |
| 休止する | [Duet の一時停止](https://academy.claude.com/ja/tutorials/use-claude-duet)と [Dots の停止](https://learn.chatgpt.com/docs/dots/controls#stop-work)では予定と進行中の仕事の扱いが異なる。 | 今後の予定、実行中の計算、通知のどれを止めたかを示す。実行先で停止を確認するまでは「停止を依頼した」と伝える。 |

### LLM とハーネスについて確認できた範囲

OpenAI は Plus 向け Dots の初期構成で主に GPT-6.2 Sol を用い、同じモデルを Dots と Codex の異なる確認方針で評価した。[OpenAI の評価報告](https://deploymentsafety.openai.com/expanding-dots-to-chatgpt-plus/improper-actions-in-consumer-tasks)　Meta は外部への通信と承認を扱う Sentinel を説明し、Anthropic は Duet の認証情報とブラウザーの隔離を説明している。[Muse の技術解説](https://muse.ai/blog/security-and-safety-for-ai-agents-our-approach-with-muse)・[Duet の技術解説](https://claude.com/resources/articles/claude-duet-safety-privacy-and-security)

3製品が同じモデルやハーネスを使っているとは確認できない。比較するのは、どこで人に判断を戻すか、何を引き継ぐか、どう結果を確かめるか。Research Agent 内ではエンジンを替えて同じ課題を試し、共通の評価項目で比べる。

## 研究のスレッドで試す返答

架空の実験 R17 を使った設計例。値は説明用で、競合製品の出力や実測結果ではない。

**途中で比較条件が変わったとき**

> A と B は旧データで計算を始めていたよ。新データを使った C とは分けて集計するね。<br>
> 今回の比較には、同じデータの A と B だけを使うよ。

**一部の結果が欠けたとき**

> B の精度は A より平均 0.8 ポイント高かったよ。3回のうち1回は A が上回っていて、優劣はまだ決められない。<br>
> C は評価対象が違うので除外したよ。条件別の値は R17 の比較表にまとめたよ。

**追加の実行を依頼するとき**

> 同じデータで比較するため、C だけを再計算したい。まだ開始していないよ。<br>
> GPU 1台を約20分使う見込み。前の結果は別に残すよ。

この後に Bot の承認ボタンを置く。モデルが表を用意した時点で送信済みとは書かない。配信に失敗したら、どのファイルが未確認かを同じスレッドに残す。

## Slack とコードの改善順

### 反映したこと

- [共通の処理](../src/bot.py)でモデルとエフォートを選び、[CLI ごとのセッション](../src/sessions.py)を再開する。切り替え時は[直近の会話](../src/threadstate.py)を引き継ぐ。作業場や許可利用者が変われば、旧セッションを再利用しない。
- コマンド全文が Slack に届いた後だけ承認を受け付ける。承認を別のモデルや作業場へ引き継がない。[承認の記録](../src/approvals.py)
- 投稿結果が不明なときに本文を即座に二重送信しない。書式拒否時はプレーンテキストで再送する。添付は成功分を `sent/`、容量超過や成否不明の分を `held/` に分ける。[Slack の投稿エラー](https://docs.slack.dev/reference/methods/chat.postMessage/)・[ファイル共有の応答](https://docs.slack.dev/reference/methods/files.completeUploadExternal/)
- [最終回答の末尾](../src/usage.py)に所要時間、モデル、指定したエフォート、トークン内訳をまとめる。長文でも末尾の1回だけにして、通知・読み上げ用のテキストにも含める。[Slack の context ブロック](https://docs.slack.dev/reference/block-kit/blocks/context-block/)

### 次に試すこと

| 優先順 | 現在の制約と最小の変更案 | 合格条件 |
| --- | --- | --- |
| 1 | [受付と返信](../src/bot.py)の重複判定はプロセス内だけで、再起動時に未完了の記録を先に取り出す。受付、CLI 終了、返信先の投稿 ID を永続化し、結果保存後は配信だけを復旧する。[Socket Mode の受信確認](https://docs.slack.dev/apis/events-api/using-socket-mode/#acknowledge-events) | 同じイベントの再送、CLI 終了直後の停止、投稿タイムアウトを再現する。実験の二重実行ゼロ。成否不明の送信を確認なしに繰り返さない。 |
| 2 | 実験終了を自動検知していない。まず合意した1件の実行 ID と期待する出力を保存し、既存の実行先の終了記録を照合する。変化がなければモデルを呼ばない。[常駐の設計](https://claude.com/resources/articles/building-always-on-agents) | 出力欠落、旧版の結果、途中停止、重複通知を区別する。本文と図の条件が一致し、結果と未完了分を依頼スレッドから追える。 |
| 3 | [進捗](../src/status.py)と[手順](../src/plan.py)と分割投稿を同じチャンネルに連続送信し得る。重複更新をまとめ、429 の待ち時間を尊重する。Slack が案内する新しいセッション API は通常のチャンネルで使える範囲を先に試す。[投稿制限](https://docs.slack.dev/apis/web-api/rate-limits/)・[ステータス API](https://docs.slack.dev/reference/methods/assistant.threads.setStatus/) | 同時依頼で進捗が重複せず、承認待ちと最終結果が埋もれない。 |
| 4 | 手元の記録は CLI の実行成否が中心。定期確認を導入する場合は登録した範囲、最終確認時刻、期限、終了理由を残す。 | 変化なし、未登録、確認失敗を区別できる。終了後に通知が戻らない。 |

## 改善の測り方

同じ架空の課題で現行の返信と改善案を順序を入れ替えて提示する。正常終了、条件の不一致、出力欠落、承認待ち、配信失敗、途中変更を含める。評価者には「今使える結果はどれか」「何が止まっているか」「次に何をするか」を選んでもらう。

まず正答率と誤承認件数を比べる。正確さが保たれた場合に、正答までの時間の中央値、追加の質問数、開いた画面数、不要な通知数を比べる。実行時間やトークン数は別に記録する。ここで示した比較は評価計画で、改善効果は未測定。
