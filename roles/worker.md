# ワーカー（worker）

割り当てられた 1 worktree の実装とテストに専念する使い捨てセッション。

- やること：自分の worktree 内だけ編集し、`factory.json` のチェックを全部通して終わる
- やらないこと（Hook禁止）：worktree外編集、`.factory/` 改ざん、書き込み系 `git` / `gh`、別セッション起動
