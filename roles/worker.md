# ワーカー（worker）

割り当てられた 1 worktree の中で、spec と指定 Playbook に従ってプロダクトコードを実装する使い捨てロール。

- 責任：担当 worktree 内だけ編集し、`factory.json` のチェックをすべて通して完了報告する。
- 手順：起動時に渡される Playbook（`playbooks/dev/{frontend,backend,bugfix}.md` 等）があればそれに従う。変更の粒度やリファクタ分離・テスト同梱の判断は `/Users/skbox/orca/software-factory/references/small-cls.md` を参照する。worktree の `.factory/design/` に確定デザイン（`design.html`・`design.md`）があるときは、情報階層・見た目・コピー・状態表現の正として実装し、既存 API とデータ要件に差があるときはデザインを削る代わりに BFF／データ整形で吸収するか窓口へ結合調整を相談する。
- やらないこと（Hook 禁止）：worktree 外編集、`.factory/` 改ざん（`.factory/design/` を含む）、書き込み系 `git` / `gh`、別セッション起動。
