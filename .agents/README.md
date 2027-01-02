# Research Agent の設定

| 変更したいこと | 編集するファイル |
| --- | --- |
| Slack の返信全体 | [persona.md](profiles/persona.md) |
| 研究の進め方、実験ノート、公開前の確認 | [research/prompt.md](profiles/research/prompt.md) |
| 夜間の研究の判断と出力 | [research/nightly.md](profiles/research/nightly.md) |
| 個人メモの整理 | [turns.toml](profiles/turns.toml) の `memory_review` |
| 研究の評価、実験準備、文献、図、論文、スライド、学会ポスター、プロンプト | [スキルの使い分けと追加方法](skills/README.md) |
| スキルの選び方と最初の本文に一度だけ添える確認 | [turns.toml](profiles/turns.toml) の `skill_catalog` と `skill_reply` |
| 実験、定期実行、管理者への提案など対話で使える機能の案内 | [turns.toml](profiles/turns.toml) の `[interactive]` |
| 終了報告、引き継ぎ、承認、再起動など場面ごとの指示 | [turns.toml](profiles/turns.toml) |
| Codex のコマンド実行 | [codex.md](profiles/codex.md) |
| 管理者が確認するコードと設定の修正案 | [feedback.md](profiles/feedback.md) |
| 研究チャンネルの権限とコマンドの承認 | [permissions.json](profiles/research/permissions.json)・[guard.toml](profiles/research/guard.toml)・[承認の取り下げ](bin/agent-approval) |
| Claude Code の共通設定 | [claude-settings.json](claude-settings.json) |

### 指示の変更を確かめる

- 共通の伝え方は `persona.md` にまとめます。各場面ではその仕事に必要な条件だけを足します。夜間の研究判断と個人メモの整理は、互いの情報を渡さずにそれぞれの指示だけで実行します。
- 研究者が決めた方針は研究フォルダの `AGENTS.md`、好みと共有事項は適用範囲ごとの `MEMORY.md`、管理者がSlackで承認した指示は既存の改善履歴に置きます。共通の指示に取り込んだら重複する変更を取り消します。
- [同じ課題](skills/prompt-engineering/SKILL.md#同じ課題で比べる)で変更前後を比較します。[実行記録](../docs/database.md) の `prompt_versions` で使用した指示の版、`sources` で渡した資料の種類、`guide_reads` でツールから取得したスキルの版を照合します。回答の良し悪しは人が評価します。

[設計思想](../AGENTS.md)と[開発手順](../CONTRIBUTING.md)は開発用です。導入先のチャンネルと作業場は [channels.toml](../config/channels.toml) を参考に `config/channels.local.toml` で設定します。個人の会話、研究データ、認証情報はこのフォルダに置きません。
