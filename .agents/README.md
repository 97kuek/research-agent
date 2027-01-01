# Research Agent の設定

| 変更したいこと | 編集するファイル |
| --- | --- |
| Slack の返信全体 | [persona.md](profiles/persona.md) |
| 研究の報告、実験ノート、公開前の確認 | [research/prompt.md](profiles/research/prompt.md) |
| 比較条件、結論の根拠、次の実験の要否 | [研究の評価と実験設計](skills/research-evaluation/SKILL.md) |
| 実験を準備するときの測定値の書式、保存先、起動条件 | [実験の準備](skills/experiment-setup/SKILL.md)。実験を開始できる研究で必要なときに読む |
| 実験、定期実行、管理者への提案など対話で使える機能の案内 | [turns.toml](profiles/turns.toml) の `[interactive]` |
| 終了報告、引き継ぎ、承認、再起動など場面ごとの指示 | [turns.toml](profiles/turns.toml) |
| Codex のコマンド実行 | [codex.md](profiles/codex.md) |
| 管理者が確認するコードと設定の修正案 | [feedback.md](profiles/feedback.md) |
| 研究チャンネルの権限とコマンドの承認 | [permissions.json](profiles/research/permissions.json)・[guard.toml](profiles/research/guard.toml)・[承認の取り下げ](bin/agent-approval) |
| Claude Code の共通設定 | [claude-settings.json](claude-settings.json) |
| プロンプトやスキルの作成・見直し | [プロンプト設計](skills/prompt-engineering/SKILL.md) |
| 先行研究の探索・実験前の照合・新着調査 | [先行研究を調べる](skills/literature-review/SKILL.md) |
| LaTeX 原稿の執筆・改訂・投稿前の確認 | [論文の執筆](skills/paper-writing/SKILL.md) |
| 発表・報告・紹介スライドの作成と点検 | [スライド](skills/slides/SKILL.md) |
| 論文図の作成と検査 | [科学的可視化](skills/scientific-figures/SKILL.md) |

共通の指示は、研究者が大切にすることと、この Bot 固有の動きに絞ります。特定の作業だけで使う手順は該当する[スキル](skills/README.md)に置きます。

[設計思想](../AGENTS.md)と[開発手順](../CONTRIBUTING.md)は開発用です。導入先のチャンネルと作業場は [channels.toml](../config/channels.toml) を参考に `config/channels.local.toml` で設定します。個人の会話、研究データ、認証情報はこのフォルダに置きません。
