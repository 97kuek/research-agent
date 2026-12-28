# Research Agent の設定

| 変更したいこと | 編集するファイル |
| --- | --- |
| Slack の返信全体 | [persona.md](profiles/persona.md) |
| 研究の報告、実験ノート、承認 | [research/prompt.md](profiles/research/prompt.md) |
| 定期実行の提案 | [interactive.md](profiles/interactive.md) |
| 実験の開始と終了報告、管理者への改善提案、引き継ぎ、承認、再起動など場面ごとの指示 | [turns.toml](profiles/turns.toml) |
| CLI ごとの案内 | [Claude Code](profiles/claude.md)・[Codex](profiles/codex.md) |
| 管理者が確認するコードと設定の修正案 | [feedback.md](profiles/feedback.md) |
| 研究チャンネルの権限とコマンドの承認 | [permissions.json](profiles/research/permissions.json)・[guard.toml](profiles/research/guard.toml)・[承認の取り下げ](bin/agent-approval) |
| Claude Code の共通設定 | [claude-settings.json](claude-settings.json) |
| 論文図の作成と検査 | [skills/](skills/README.md) |
| 研究報告書の内容と見た目 | [使いどころと原稿](skills/research-report/SKILL.md)・[共通テンプレート](skills/research-report/assets/report.html) |

共通の指示は、研究者が大切にすることと、この Bot 固有の動きに絞ります。特定の作業だけで使う手順は該当するスキルに置きます。

[設計思想](../AGENTS.md)と[開発手順](../CONTRIBUTING.md)は開発用です。チャンネルと作業場の対応は [channels.toml](../config/channels.toml) で設定します。個人の会話、研究データ、認証情報はこのフォルダに置きません。
