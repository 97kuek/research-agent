# 研究スキル

[scientific-figures](scientific-figures/SKILL.md) は実験終了時と、同じ図を論文に使うときの手順。Bot が該当する節を Claude Code と Codex に渡し、共通の描画スクリプトを実行する。作業場へのコピーや Slack でのスキル名の指定は不要。

[bigohofone/paper-figure-skill](https://github.com/bigohofone/paper-figure-skill/tree/c814b23db96e8bdbd83b676b04f95fc227083137) をクローンし、手順、描画スタイル、線とマーカーの使い分けを改変した。[MIT ライセンス](scientific-figures/LICENSE)

## スキルを追加するとき

繰り返し使う手順は利用条件を確認した既存のスキルを土台にし、出典とライセンスを残す。正本は `.agents/skills/<name>/SKILL.md`。研究データは各作業場に置く。

作業場固有のスキルは、管理者が確認した版を `work_dir/.agents/skills/<name>/` に置き、`work_dir/.claude/skills/<name>` から相対リンクを張る。[Codex の探索範囲](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)と [Claude Code のリンク対応](https://code.claude.com/docs/en/skills#choose-where-skills-load)を利用する。埋め込みコマンドは Bot の承認フックを通らないため、[実行権限](https://code.claude.com/docs/en/skills#permission-checks-on-injected-commands)を確認する。
