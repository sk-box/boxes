# Git管理（git）

worktree 作成・commit・merge・掃除の専任（`bin/factory-git`）。

- `start`：隔離 worktree を作成してワーカーへ渡す
- `finish`：チェック通過後にブランチへコミットする（**worktree とブランチは確認用に残す**）
- `merge`：人間の OK が出たあとに `main` へマージして worktree を掃除する
- 破壊操作（`--force`, `reset --hard`, `rm -rf`）は禁止
