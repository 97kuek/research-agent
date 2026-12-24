# 研究者が席に戻ったときに何を見せるか

2026年12月24日 · 常駐型エージェントの設計調査 · [開発方針](../AGENTS.md) · [現行仕様](../SPEC.md)

**「どの仮説について、何が分かり、次に何を決めるか」を、会話をさかのぼらずに確かめられるようにする。** 最初に試すのは「研究の現在地」に実験で使った図を添えること。研究中の判断には、差の大きさと同じくらい、比較条件の違いや結果の訂正が重要になる。

各社の公開仕様、設計者の解説、実験研究を、Research Agent の実装と照合した。各製品に同じ依頼を送った比較試験は行っていない。[現在地の実測図と任意の Canvas](../SPEC.md#研究レポートと-cli-の併用)、判断を頼むときの指示、通知の内訳、[判断テスト](../eval/decisions.html)を実装した。人間の負担軽減の効果は未測定。

## 利用者レビューから学ぶ

以下は個々の利用者の体験で、製品全体の評価や利用者の総意を示すものではない。最後の列は Research Agent で確かめたいこと。

| 利用者が評価した場面・困った場面 | 今回の変更 | 研究者にとっての効果をどう確かめるか |
|---|---|---|
| [Muse の利用者](https://www.reddit.com/r/hermesagent/comments/1yk7omp/is_there_a_way_to_make_hermes_really_proactive/)は、忘れていた用事に気づけたと報告している。 | 「研究の現在地」を開くと、自分の承認待ちと次の判断が見える。 | 依頼した操作を探し直す回数や、承認を見落としたまま期限が切れることが減ったか。 |
| [Claude Duet の利用者](https://www.reddit.com/r/claude/comments/1xhct14/claude_duet_first_takeaways/)は、翌日も前提を引き継げる点を評価しつつ、多くの作業で再度の指示が必要と指摘している。 | 前回の閲覧から変わった項目を示す。中断した実験は元のスレッドに戻れるようにする。 | 条件を説明し直さず、保存済みの成果を確認して再開を判断できるか。 |
| [Dots の利用者](https://www.reddit.com/r/OpenAI/comments/1yfufn4/is_anyone_finding_dots_useful_i_just_dont_get_it/)は、日程や経験に合う仕事の候補と応募の下書きを毎日受け取っている。 | 研究の定期報告でも保存済みの伝え方を引き継ぐ。現在地の内容が同じなら再通知を省く。 | 説明の詳しさを直す依頼が減ったか。必要な変化を見逃さずに済んだか。 |

[Muse でリマインダーの状態を自分で調べ直した人](https://www.reddit.com/r/MuseAgent/comments/1yreaef/please_please_please_help_needed_everyone_says/)、[Duet で再ログインを繰り返した人](https://www.reddit.com/r/claude/comments/1ykvpuj/claude_duet_is_so_incompetent_it_cant_do_anything/)、[Dots のショートカットを評価した人](https://www.reddit.com/r/ChatGPT/comments/1yril4t/dots_becomes_increasingly_more_accessible_almost/)の経験も参考にした。研究では「もう一度操作を求められたか」「完了したか自分で調べ直したか」を確認する。実験の承認は元のスレッドのボタンで受け、結果と図もそこで読めるようにする。[評価方法](../eval/research-workflow.md)

レビューは改善の仮説を立てるために使う。次の変更では、関連する実際の相談や失敗を既存の振り返りで探し、同じ場面で改善前後を比べる。個人の会話や研究記録を公開資料に転記しない。

## Muse が人に代わって覚えておくこと

| 研究者の負担 | Muse の設計 | Research Agent への提案 |
|---|---|---|
| 進み具合を何度も聞く | 今の作業を短く表示し、履歴と許可済みの操作は必要なときに開ける。目標と計画は Goals に集める。[設計者の解説](https://muse.ai/blog/how-we-designed-muse) | 実験スレッドは個々の作業、研究の現在地は問いと判断に使う。スレッドの進捗を一覧に転記しない。 |
| 通知のたびに集中が切れる | バックグラウンド作業の後、重要な変化や本人の判断があるかを評価する。明示的に頼んだ定期通知は予定に沿って届ける。[設計方針](https://muse.ai/blog/how-we-designed-muse)・[予定の扱い](https://www.meta.com/en-gb/help/superintelligence/1484325780075655/) | 依頼した結果は必ず元のスレッドに残す。追加の呼びかけに価値があったかは別に評価する。 |
| 同じ説明を繰り返す | 主な会話と話題別の会話があり、保存した記憶を本人が読んで直せる。[会話設計](https://muse.ai/blog/how-we-designed-muse)・[記憶の管理](https://www.meta.com/help/superintelligence/2225571704857152/) | 同じ条件での復旧は同じスレッド。次の比較は別スレッド。研究全体の方針は作業場の研究メモから引き継ぐ。 |
| 最新の成果物を探す | 継続して見るものはチャットから開ける Artifact にまとめ、作成したファイルを Library で管理する。[Artifacts](https://muse.ai/blog/how-we-designed-muse)・[Library](https://www.meta.com/help/superintelligence/2225571704857152/) | 実験終了時の報告はその時点の記録として残し、研究の現在地には訂正を反映する。 |
| 毎回同じ操作を承認する | 操作に応じて今回限り、対象タスク限りなど許可の範囲を選べる。[権限の設定](https://www.meta.com/help/superintelligence/1385290430137537/) | まず既存の承認画面で対象、費用、実行後の変化が読めるかを見る。繰り返しの許可は実害と頻度を確認してから考える。 |

### モデルとハーネスの分担

Meta は Muse の発表時に基盤モデルを Muse Spark と明記した。Spark 1.3 では長い作業の継続や、曖昧な依頼の確認、利用者に合わせた途中報告も訓練対象にしている。個々の会話に使われるモデルの版や、モデルと周辺実装がそれぞれどれだけ寄与したかは公開資料から確定できない。[製品発表](https://about.fb.com/news/2026/09/introducing-muse-personal-ai-agent/)・[モデル開発者の解説](https://research.meta.ai/blog/introducing-muse-spark-1-3)

Muse は利用者ごとの仮想マシン内で実行環境を隔離し、外部への操作と承認を実行環境の外で検査する。承認は具体的な宛先と用途に結び付く。Muse 同士の通信では、外部からのメッセージを読む役と送信案を検査する役も分ける。これは共有範囲を守るための個別の設計だ。[実行環境と承認](https://muse.ai/blog/security-and-safety-for-ai-agents-our-approach-with-muse)・[Muse Network](https://muse.ai/blog/how-we-built-muse-network)

Research Agent では、図の選択や説明は既存の実行役に任せる。図を開く人の権限、対象の実験、訂正後も有効な図かはコードで照合する。現状の CLI のツール制限だけで、Muse と同等の OS 隔離や通信制御があるとはみなさない。[実行環境の仕様](../SPEC.md)

## 他の製品で参考になる判断

| 製品 | 公開資料から確認できたこと | 研究に置き換えると |
|---|---|---|
| Claude Duet | 判断待ちを Tasks で明示し、成果物は Make に置く。判断を頼むときは推奨案を添え、会話の切れ目を待つ。メール・予定・文書の作業前に確認する頻度が約3分の1減ったと開発元が報告している。[利用ガイド](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet)・[試験提供からの改善](https://claude.com/resources/articles/claude-duet-waitlist-lifted) | 返信が必要なら「何を決めるか、推奨案と理由」を先に書く。承認が不要な報告を質問で終えない。 |
| OpenAI Dots | 仕事ごとの経過と判断待ちは Activity で確認できる。自発的な調査にはメッセージ送信などの制限がある。保存した指示は後の結果に適用されたか確認するよう案内している。[使い方](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot)・[権限](https://help.openai.com/en/articles/20001529-dots-privacy-security-and-safety-faqs)・[継続的な指示](https://developers.openai.com/training/walkthroughs/personalize-your-dot) | 棚卸しで次の比較を提案できても、追加課金を伴う再実行の許可にはしない。訂正が次の比較にも反映されたか確かめる。 |
| Grok Bot | Pages は同じリンクで更新でき、図単位で変更を依頼できる。保存時の値を見せる場合と、閲覧者の接続権限で開いた時に取得する場合を分けている。[Pages の仕様](https://docs.grok.com/grok-bot/pages) | 実験結果を当時の値で検証する場と、最新の研究方針を開く場を区別する。共有範囲が違う研究を一枚にまとめない。 |
| Elicit | 表の回答を選ぶと、裏付ける引用を論文の文脈ごと読める。確度の低い箇所にも印をつける。[設計事例](https://elicit.com/blog/living-documents-ai-ux) | 実験名や比較値から該当する条件へ直接たどれるようにする。「根拠を見る」だけでは何が開くか分かりにくい。 |
| Google Co-Scientist | 仮説を複数の観点から批判・比較・改良し、研究者が確認できる提案にまとめる。[研究紹介](https://deepmind.google/blog/co-scientist-a-multi-agent-ai-partner-to-accelerate-research/) | 有力な仮説を覆し得る条件があれば、次の実験で何を区別できるかを示す。複数エージェントの導入は保留する。 |
| Kosmos | 報告の主張をコードや原著論文に結び付ける。論文が報告する独立評価では、正確と判断された主張は79.4%だった。[論文](https://arxiv.org/abs/2511.02824) | 参照先があっても主張の正しさは別に確かめる。数値だけが一致して比較対象が違う例を検査に入れる。 |

## 認知負荷をどう確かめるか

次の研究は対象も課題も異なる。各研究の効果量をそのまま Slack の改善目標にはしない。

| 観点 | 分かっていること | 確かめたいこと |
|---|---|---|
| 再開 | プログラミング中断後に作業の手掛かりを提示した実験では、メモだけの場合より完了成功率が高かった。[Parnin ら](https://www.microsoft.com/en-us/research/publication/evaluating-cues-for-resuming-interrupted-programming-tasks/) | 「最後に確認できた条件、未完了の範囲」があれば、重複実行せずに再開できるか。 |
| 注意 | 237人のスマートフォン通知の無作為化試験では、まとめて通知する条件で集中しやすいとの回答があり、完全停止では見逃しへの不安が増えた。[Fitz ら](https://www.sciencedirect.com/science/article/abs/pii/S0747563219302596) | 追加の通知を減らしても、終了や要判断を見落とさないか。 |
| 読図 | 折れ線グラフで目立つ変化と説明文の焦点が違うと、読者は図で目立つ変化を主な発見として受け取りやすかった。[CHI 2021](https://arxiv.org/abs/2101.08235) | 本文で述べた差を図でそのまま確認できるか。差が小さい場合に過大に見せていないか。 |
| 過信 | 199人の実験で、立ち止まって考える設計は AI への過信を抑えた一方、主観評価は悪化した。[Buçinca ら](https://arxiv.org/abs/2102.09692) | 読みやすい報告でも、条件違い、欠測、撤回に気づいて判断を保留できるか。 |
| 操作量 | 73人のコンテンツ管理実験では AI によってクリックやスクロールが減ったが、時間の有意差はなかった。[研究報告](https://arxiv.org/abs/2608.19551) | 操作数、正しく判断するまでの時間、本人が感じた負担を別々に見る。 |

## まず既存の Slack 画面で試す

現行の[アップロード処理](../src/infrastructure/slack/replies.py)は図をスレッドに送る。[現在地の表示処理](../src/infrastructure/slack/overview.py)は問い、仮説、実験名、条件、主な数値を文字で組み立てる。週報に残る PNG 添付の有無から、どの図がどの結果を示すかは分からない。

1. **実験スレッド**　結論、結果、考察、Next Action と実際の図を残す。比較条件が違うときは、差の解釈より先にそのことを示す。
2. **研究の現在地**　判断に使った図を仮説の直下に再掲する。同じ作業場・チャンネルで実験と結果の版が一致し、図を特定できる場合に限る。添付順で選ばない。訂正済みの古い図、消えた図、対応が不明な図は出さず、確認できる事実を文字で残す。
3. **固定リンクが必要になったら**　専用の Slack Canvas を同じ場所で更新する案を試す。権限変更後や更新失敗時にも古い内容が残り得るため、閲覧範囲と更新日時を確認する。既存のチーム用 Canvas 全体を上書きしない。

| 表示先 | 図の渡し方 | 導入時の違い |
|---|---|---|
| 現在のモーダル | Slack に保存した PNG のファイル ID と代替文を使う。[画像ブロック](https://docs.slack.dev/reference/block-kit/blocks/image-block/)・[ファイル参照](https://docs.slack.dev/reference/block-kit/composition-objects/slack-file-object/) | 開くたびに権限と最新記録を確認できる。ファイル ID と実験の対応を残す必要がある。 |
| Slack Canvas | Slack 内の画像のパーマリンクを使う。[画像の埋め込み](https://docs.slack.dev/surfaces/canvases/#referencing-an-image) | 自動更新には[配布設定](../config/slack-manifest.yaml)にない `canvases:write` が必要。公開チャンネルでの共有で閲覧範囲が広がり得る。[更新 API](https://docs.slack.dev/reference/methods/canvases.edit/)・[共有範囲](https://slack.com/help/articles/15678967614611-Manage-access-permissions-for-canvases-and-lists) |

### 通知を変える前に

現行の[終了報告](../SPEC.md)は、開始から終了検知まで10分以上なら依頼者を1回だけメンションする。時間だけでは緊急度も見逃しも分からない。まず「長いが対応不要だった完了」と「短いが対応を待っていた中断」を分け、困った事例を確認する。判断に迷う場合も、依頼済みの結果や失敗の報告自体は省かない。

### 小さく比較する手順

[Phase 21](../eval/results-phase-21.md) では3構成とも11課題に全問正解し、人間の作業時間は未測定だった。次は同じ測定結果を読む人の判断を比べる。

1. 公開可能なデモデータで、明確な差・条件違い・訂正・途中停止の4場面を用意する。正しい判断と必要な根拠を事前に決める。
2. 現行の文字表示と、同じ文面に図を添えた表示を比べる。同じ人が答えを覚えないよう、同程度の別問題で表示の順を入れ替える。通知や文面は同時に変えない。
3. 表示から判断までの秒数、判断の正誤、開いた詳細の数、「判断にどれだけ頭を使ったか」の本人評価を記録する。誤答と保留を分け、正答したものだけの速さで評価しない。Slack の返信時刻には離席時間が混ざる。
4. 条件違いや訂正を見落としたら、その例を先に直す。正確さを保ちながら負担が減った場合に採用する。少数では判断できない場合は未判定とする。

実運用では[既存の標本確認](release-checklist.md#実験報告の標本確認)を使う。図の再依頼、聞き直し、訂正、不要な通知、見逃しの申告を区別し、無返信を成功として数えない。研究内容や会話を調査用に複製しない。

**当面は追加しないもの**　新しい通知判定モデル、独自の公開サイト、常時動く監督役。Anthropic は単一エージェントからの開始を勧め、Freehand の比較では周辺処理の簡素化による効果がモデルで異なった。既存の手段で解けない失敗を確認してから追加する。[常駐型の設計](https://claude.com/resources/articles/building-always-on-agents)・[Freehand](https://arxiv.org/abs/2612.02442)

## 離席後に研究を再開する

[Muse](https://muse.ai/blog/how-we-designed-muse) は通知に割り込みに見合う価値があるかを重視する。[Claude Duet の Tasks](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet) は本人の入力が必要な仕事を目立たせる。[OpenAI Dots の Activity](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot) では仕事ごとの経過と本人に必要な対応を確認できる。研究では、方針の相談と操作の承認を区別する。「次の判断」があっても、本人の操作が必要とは限らない。

- **研究の現在地**　Slack のモーダルは[最大100ブロック](https://docs.slack.dev/reference/views/modal-views/)。架空の仮説120件を使うと、仮説一覧の後にあった「次の判断」は表示されなかった。そこで一覧の前に移した。Canvas も同じ表示処理を利用する。引用した実験に訂正がある場合は古い提案を出さず、確認が必要な理由を示す。[再現テスト](../tests/test_research_canvas.py)
- **進捗の問い合わせ**　前の報告を確認できる場合は、変わった点と見通しを先に伝える。前回との差を推測しない。自動通知は増やさない。[共通指示](../.agents/prompts/assistant.md)
- **中断の報告**　保存済みの成果からどこまで再利用できるかを確かめ、再開に必要なことだけを伝える。途中のログだけで保存済みと判断しない。[実験の指示](../.agents/prompts/executor.toml)

### エージェント開発キットから取り入れる評価方法

[OpenAI のロボットハンド研究](https://openai.com/index/solving-rubiks-cube/) では動作中に外乱を加えて頑健性を調べている。Research Agent でも作業途中に条件を変えてみる。[Google ADK](https://adk.dev/evaluate/criteria/) のように順序の重要な操作だけを区別し、[Anthropic の評価方法](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) に沿って実際の結果を確かめる。モデルが資料を読む順番は採点しない。

| 変える条件 | 確認する結果 | 使う仕組み |
|---|---|---|
| 予算確認中に別の依頼が届く | 元の起動だけを一度許可できる | [OpenAI Agents SDK の中断と再開](https://openai.github.io/openai-agents-python/human_in_the_loop/) を参考に、[承認対象と起動先のテスト](../tests/test_experiments.py)を使う |
| 承認後にサービスが再起動する | すでに始めた実験を二重に起動しない | [LangGraph の再開時の注意点](https://docs.langchain.com/oss/python/langgraph/interrupts)と[復旧テスト](../tests/test_catchup.py) |
| 掲載した図の根拠が後で訂正される | 開き直した最新表示に古い図や判断が残らない。共有 Canvas は次回更新時に確認する | [Google ADK の成果物の版管理](https://adk.dev/artifacts/)を参考に、既存の実験 ID と保存時の記録を照合する |

人が判断に要した時間と正確さはまだ測定していない。次の評価では同じ情報量で表示順だけを変え、判断までの時間、訂正の見落とし、過去の投稿を開いた回数を比べる。
