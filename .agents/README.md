# Research Agent の設定

| 変更したいこと | 編集するファイル |
| --- | --- |
| Slack の返信全体 | [persona.md](profiles/persona.md) |
| 研究の報告、実験記録、承認 | [research/prompt.md](profiles/research/prompt.md) |
| 改善案と定期実行の提案 | [interactive.md](profiles/interactive.md) |
| 引き継ぎ、承認後、再起動、定期実行など場面ごとの指示 | [turns.toml](profiles/turns.toml) |
| CLI ごとの案内 | [Claude Code](profiles/claude.md)・[Codex](profiles/codex.md) |
| 管理者が GitHub に出す修正案 | [feedback.md](profiles/feedback.md) |
| 研究チャンネルの権限とコマンドの承認 | [permissions.json](profiles/research/permissions.json)・[guard.toml](profiles/research/guard.toml)・[承認の取り下げ](bin/agent-approval) |
| Claude Code の共通設定 | [claude-settings.json](claude-settings.json) |
| 論文やゼミで繰り返し使う手順 | [skills/](skills/README.md) |

共通の指示は、研究者が大切にすることと、この Bot 固有の動きに絞ります。特定の作業だけで使う手順は該当するスキルに置きます。

開発用の [AGENTS.md](../AGENTS.md) と [CLAUDE.md](../CLAUDE.md) はリポジトリ直下にあります。チャンネルと作業場の対応は [channels.toml](../config/channels.toml) で設定します。個人の会話、研究データ、認証情報はこのフォルダに置きません。
