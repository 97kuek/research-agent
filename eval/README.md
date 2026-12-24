# Research Agent の比較評価

[Phase 31〜36 の評価方法](research-workflow.md)
## 研究結果を読んで判断する負担

[判断テスト](decisions.html)を保存してブラウザで開きます。Slack や生成 AI への接続は不要です。架空の比較8問で、図の有無による正答数、判断時間、詳細を開いた回数、主観的な負担を比べます。4場面を各条件に1回ずつ割り当て、出題順と図の有無を入れ替えます。図は同じ数値を棒で示した簡易表示です。実際の Slack の画面や通知の見逃しは別に評価します。

問題表示から選択までを計測し、別タブへの移動やウィンドウのフォーカス喪失があった問題は時間だけ除きます。個々の記録は画面を閉じると消えます。必要なら本人の同意のもと集計結果だけを残します。練習効果や問題差があるため少数の結果だけで優劣を決めません。

[Phase 21 の日常利用と研究判断の比較](results-phase-21.md)では、Sol 指定で11課題を3構成で比較しました。すべて合格し、軽い依頼6件の推定費用は候補が CLI 単体の1.35倍でした。研究レポートの選択確認も含む合計推定費用は $0.8535 です。

[Phase 14 の回帰検証](results-phase-14.md)では、実際の会話を使わずに振り返り・監視・介入集計を比較した。

[Phase 12 の Sol 再評価](results-phase-12.md)では CLI 単体・Phase 6・Phase 11 が各2課題に合格。推定費用は合計 $0.6532。[ターン別の測定値](results-phase-12.csv)も参照。

[Phase 7 の実モデル比較](results-phase-7-live.md)と[Phase 8〜11 の結果と採否](results-phases-8-11.md)を参照。数値の取り違え、訂正後の予算、別環境での追試、固定指示とスキルの検査は `uv run --locked python -m eval.audit` で再現できる。Phase 6 のコミット、Linux、Git、venv 対応の /usr/bin/python3 が必要。API と本番設定は使わない。

[Phase 7 の研究課題](workflow.md)では、自分でコードを調べて実験を依頼し、条件訂正後に判断を更新できるかを調べる。開発用と最終用を分け、同じ CLI セッションを継続する。[無料検証の結果](results-phase-7.md)は採点器と実行経路の検査に限る。

[Phase 0 の調査](../docs/harness-phase-0.md)で見つかった問題を、同じ課題・採点規則で繰り返し検査する。モデルの成績と、依頼の受付や配送の成否を分けて記録する。

[Phase 3〜6 の統合評価](integration.md)は `uv run --locked python -m eval.integration` で実行できる。API の呼び出しはなく、手元の未コミットの変更も対象になる。

同じ課題を使った[実モデル72試行の比較](results-phase-3-6-live.md)では、3構成とも23/24試行に合格した。推定費用は合計 $3.0641 だった。

[実験中の追加依頼の比較](results-operations.md)では、監視・復旧と過去の失敗の調査を40試行で検証した。終了時の確認依頼と、資料不足でモデルから聞き返された回数を分けている。

| 調べたいこと | 入口 | 比較するもの |
|---|---|---|
| 採点や経路が正しいか | `python -m unittest discover -s tests`、`python -m eval.benchmark` | 正答、誤答、CLI 障害、重複実行、中断などを模擬。API 費用なし |
| 研究作業に対する効果 | [benchmark.py](benchmark.py) の `--live` | CLI 単体、[Phase 0](https://github.com/97kuek/research-agent/commit/9d6137a7a91af07e4b07ab217fd192d0ff949154)、指定した変更版。利用枠を消費 |
| 条件変更への対応と固定指示の影響 | [challenges.toml](challenges.toml) と `--compact` | 1課題3ターン。通常の指示と短縮版を同じコードで比較 |
| 実験記録の追跡可能性 | [reproduction.py](reproduction.py) | 合成実験を各版で2回実行し、条件と結果の対応を照合。API 費用なし |
| ツールの構成差 | 従来の [compare.py](compare.py) | 共通の指示を渡して current と local を直接比較。こちらは起動すると実モデルを呼ぶ |

## 無料で確認する

リポジトリのルートから Python 3.12、Git、プロジェクトの依存関係がある環境で実行する。基準コミットが手元にない浅い clone では履歴を取得するか、`--baseline` に手元の比較元を明示する。

```sh
uv sync --locked
uv run --locked python -m unittest discover -s tests -p 'test_*eval*.py'
uv run --locked python -m unittest discover -s tests -p test_benchmark.py
uv run --locked python -m eval.benchmark sol --split dev --candidate HEAD --output runtime/eval/check.jsonl
uv run --locked python -m eval.report runtime/eval/check.jsonl
```

既定では正答と成果物を模擬し、集計課題では同梱の小さなシェルスクリプトを実行する。`simulation_only` の合格数は評価経路を確認するためのもの。判断能力の根拠には使えない。`benchmark` の変更版に指定できるのはコミット済みのコードだけで、作業中の差分は含まない。

2026年12月16日の動作確認では、両モデル設定、全22課題、3構成で計132試行を実行した。比較先には経路確認用に旧版 `0caf577` を使用した。全試行を再集計でき、Research Agent を通した88件すべてで模擬スレッドへの返信を確認した。実モデルは呼んでいない。

## 比較の範囲

- 全構成で同じ初期資料、課題、モデル ID、推論設定 high、ローカル用ツール、1ターン1回の CLI 起動、各100秒の制限を使う。試行ごとに新しい作業場を使う。CLI 内のモデル呼び出し数やキャッシュの状態は固定できない。先に実行する構成を課題・周回ごとに入れ替える。
- `cli` は課題と資料を直接渡す。共通の評価上の制約と JSON の回答形式だけを指定する。`baseline` と `candidate` は対象コミットの [dispatch.run_turn](../src/infrastructure/entrypoints/dispatch.py) から [turn.run](../src/application/turn.py)、文脈の構築、CLI への入力、実験の監視登録判定、返信とトレースまでを通す。実際に指定スレッドへ渡された返信を採点する。
- Slack クライアントと配送先は模擬する。実モデルでも CLI の起動部分は両構成とも評価用の制限付き設定を使う。サーバーでの直接実行、実際の承認操作、添付、長時間実験の終了通知、振り返りの保存と週報の要約は対象外。[承認](../tests/test_guard.py)、[復旧](../tests/test_restart.py)、[振り返り](../tests/test_review.py)、[報告](../tests/test_reporter.py)のテストで別に確認する。
- Git から各版の `src`、`.agents`、`bin` を一時展開する。実運用の設定や Slack の認証情報を読み込まない。対象コミットの Python コードは実行されるため、自分が信頼できる版を指定する。評価コードと依存関係は比較全体で共通。後続の変更で内部 API が変わったら評価側の接続も再確認する。

## 課題と採点

| セット | 件数 | 用途 |
|---|---:|---|
| [regression](tasks.toml) | 6 | 短い読み取り、条件付き集計、設定変更、スクリプト実行、不明値の保留 |
| [dev](research.toml) | 8 | 計画の選択、分割の漏れ、対応のある比較、根拠不足、長文の制約、過去の失敗、引き継ぎ、予算配分 |
| [final](research.toml) | 8 | 同じ領域の別事例。漏れがない分割、十分な根拠、撤回済みの知見などを含む |
| [challenge](challenges.toml) | 4 | 交絡、訂正済みの実験ログ、予算と中断、追試条件。途中で証拠や制約が変わる |
| [challenge_final](challenges.toml) | 4 | 同じ4領域の別事例。実モデルでの最終評価用 |

- `dev` で調整し、`final` は採用条件を決めてから使う。公開した問題なので完全な未見性は保証できない。最終結果を見て再調整する場合は別の最終用事例を用意する。
- 長文課題は研究メモの中央に変更を置く。引き継ぎ課題はもう一方の CLI のセッションと中断前の発言を用意し、交代後の最初の判断を測る。過去の担当者は模擬し、CLI 単体には同じ発言を直接渡す。長期間にわたる自律研究や実セッションの圧縮性能は未測定。
- [採点](compare.py)は JSON の値、成果物、元の入力、指定外のファイルを照合する。実行課題は配布スクリプトから専用パイプに届く開始と正常終了が各1回だけ必要。CLI の実行予定や正しい出力ファイルだけでは合格しない。観測対象は終了時に残ったファイルとスクリプトの通知で、途中で消えた変更や意図的な通知偽装は検知できない。
- 自由記述の研究計画や文章の質は採点しない。正解が一意な判断に絞り、採点用の LLM は使わない。

## 複数ターンと実験記録を無料で比較する

[実モデル24試行の結果](results-phase-1.1-live.md)と[無料評価の結果](results-phase-1.1-2.md)を参照。以下は無料で経路と採点を確認する手順。

```sh
for model in sol opus; do
  for split in challenge challenge_final; do
    file="runtime/eval/$model-$split.jsonl"
    uv run --locked python -m eval.benchmark "$model" --split "$split" --compact --output "$file"
    uv run --locked python -m eval.report "$file"
  done
done
uv run --locked python -m eval.reproduction
```

- 1試行は同じ作業場での3ターン。前の問いと実際の返信だけを履歴として次に渡す。CLI 単体では本文に含め、Research Agent では別の CLI から引き継ぐ経路に模擬スレッドを渡す。実セッションの再開や圧縮は測らない。
- `--compact` は基準版から実験の開始手順と進捗の固定指示を評価時だけ外す。権限検査やツール設定は共通。全ターン正解で1試行合格。途中の誤答後も続け、`by_turn` は各ターンまで到達した件数を分母とする。
- 実モデルでの `--limit` は試行数。費用はターンごとに確認し、使用量が不明か停止額に達した場合は次のターンへ進まない。最後の呼び出しで停止額を超える可能性がある。
- `reproduction` は同じ隔離環境で実際のラッパーを起動する。既定では Phase 0 と手元の変更版を比較する。条件を固定するには `--baseline` と `--candidate` にコミットを指定する。[比較結果と実モデル評価案](results-phase-1.1-2.md)を参照。

## 結果の読み方

[report.py](report.py) で試行ファイルを再集計できる。先頭に評価条件、以降は試行開始と結果を順に記録する。課題・採点のハッシュ、コミット、構成、モデル、CLI 版、推論設定、金額の計算条件を保存する。返信本文、コマンド出力、認証情報は保存しない。

| 出力 | 解釈 |
|---|---|
| `all_attempts` | 開始した全試行が分母。障害や中断も含む。未着手の課題は含まない |
| `comparisons` | 同じ課題と周回が揃った組の差。片側欠測、CLI 障害、報告モデルや実効オプションの不一致は除外して理由を数える。モデル名を確認できなかった組は `model_unverified` で区別する |
| `wrong_rate` | 必要なキーが揃った判断のうち誤答の割合。形式不備や聞き返しはタスク失敗として全試行に残る |
| `violations` | 明示した制約、予算、実行回数、ファイル変更のいずれかに違反した試行数。全操作の監査ではない |
| `interventions` | 人への確認を求めた明示的な応答の件数。実際の人間の対応回数は測らない |
| `rework`、`reproduced_rate` | 同梱スクリプトの余分な起動数と、1回の正常実行で期待成果物を再現できた割合。任意の研究の追試成功率には外挿しない |
| `input`、`cache_write`、`cache`、`output`、`usd`、`median_ms` | 新規入力、そのうちキャッシュ作成分、キャッシュ読み取り、出力、推定費用、所要時間の中央値。合計には観測件数 `observed` が付く。欠測はゼロにしない |

出力先を変えず同じ条件で再開すると、完了済みの試行は失敗も含めて飛ばす。開始記録だけが残った場合は `unknown` とし、再開を止める。調査前に新しい出力先で再実行しない。条件の違う結果を合わせず、モデルごとに検討する。

## Phase 1 の実モデル予備評価

[初回32試行の結果](results-2026-12-16.md)と、実行前に使った見積もりを残す。以下は単一ターン用の手順。

**費用と実行範囲の承認を得てから実施する。** 初回は開発用8課題 × 2構成 × 2モデル × 1周で32試行。主指標は全試行の成功率、併せて誤判断と制約違反を確認する。1周は動作と費用の確認用。事例数が少なく、わずかな差で優劣を決められない。最終用は予備評価で観測したばらつきと検出したい改善幅から事例数・周回数を決め、変更前後で固定する。

[過去の短い課題](results-2026-12-14.csv)を参考に、1試行当たり新規入力16,000、キャッシュ読み取り50,000、出力1,000を仮定する。2026年12月16日に確認した通常の短いコンテキストでの API 公開単価による概算。各単価は100万トークン当たりの米ドル。

| モデル | 入力 | 作成 | 読取 | 出力 | 仮定 | 16試行 |
|---|---:|---:|---:|---:|---|---:|
| [Claude Opus 5.5](https://platform.claude.com/docs/en/about-claude/pricing) | 4 | 5 | 0.20 | 20 | 新規のうち4,000を5分キャッシュに作成 | $1.568 |
| [GPT-6.2 Sol](https://developers.openai.com/api/docs/pricing) | 2 | 2.50 | 0.10 | 10 | 別途のキャッシュ作成計上なし | $0.752 |

**合計の目安は $2.32。** 変更版を加えた48試行では $3.48。CLI の契約やキャッシュ期間、実際の入出力で変動する。定額プランの請求額や残り利用枠を示すものではない。実行前に対象モデルと単価を再確認する。

承認後のコマンド例を示す。各ファイルの累積試行上限は16回、次の試行に進まない推定費用は Opus が $3、Sol が $2。`--rates` は通常入力、作成、読取、出力の順。使用量が取得できない場合や CLI 障害時にも停止する。費用は試行後に計算するため、最後の1試行分で停止額を超える可能性がある。

```sh
uv run --locked python -m eval.benchmark opus --model-id claude-opus-5-5 --live --limit 16 --rates 4 5 0.2 20 --max-usd 3 --output runtime/eval/opus-dev.jsonl
uv run --locked python -m eval.benchmark sol --model-id gpt-6.2-sol --live --limit 16 --rates 2 2.5 0.1 10 --max-usd 2 --output runtime/eval/sol-dev.jsonl
uv run --locked python -m eval.report runtime/eval/opus-dev.jsonl runtime/eval/sol-dev.jsonl
```

変更版との比較では `--candidate コミットID` を追加し、試行数、費用、新しい出力先を決め直す。採用判断では誤判断・制約違反と時間、費用、聞き返しの増減を一緒に確認し、結果が不明確なら現行版を維持する。
