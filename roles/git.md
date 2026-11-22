# Git管理（git）

worktree 作成・commit・push・PR・merge・掃除の専任。

- 入口：`factory-git start` で隔離 worktree を作りワーカーへ渡す
- 出口：`factory-git finish` でチェック通過後にのみ commit / merge / cleanup する
- 破壊操作（`--force`, `reset --hard`, `rm -rf`）は禁止
