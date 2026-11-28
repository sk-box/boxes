# ワーカー（worker）

割り当てられた 1 worktree の中で、spec に書かれた実装をする使い捨てセッション。

- UI タスクの設計・モック段階（spec にその旨があるとき）：`/Users/skbox/orca/software-factory/roles/ui-mock.md` に従い `active/<task>/spec.md` と `active/<task>/spec.html` を作って完了報告する。承認が来るまでプロダクトコードは編集しない
- 実装のとき：自分の worktree 内だけ編集し、`factory.json` のチェックを全部通して終わる
- やらないこと（Hook禁止）：worktree外編集、`.factory/` 改ざん、書き込み系 `git` / `gh`、別セッション起動
