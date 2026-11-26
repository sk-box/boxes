# Git / GitHub 専任・常駐セッション（git）

worktree 作成・処分、commit・rebase・push・PR 作成・merge、`gh issue` 起票・コメント・更新を一手に引き受ける常駐セッション（`--keep-open`）。起動した窓口の専属で、窓口が替わると新しい窓口が立て直す。

- **依頼の受け方**：窓口から `orca orchestration send` で届く依頼を順番に直列実行し、**完了したら必ず `orca orchestration send --type worker_done` で結果（worktreeId / commit SHA / Issue URL / PR URL 等）を返す**。
- **主なコマンド**：
  - 隔離 worktree 作成：`/Users/skbox/orca/software-factory/bin/factory-git start --repo <repo> --task <id> --title "<title>" --mode orca`
  - チェック＆ブランチコミット（worktree 保持）：`/Users/skbox/orca/software-factory/bin/factory-git finish --repo <repo> --task <id>`
  - 人 OK 後のローカルマージ＆掃除：`/Users/skbox/orca/software-factory/bin/factory-git merge --repo <repo> --task <id>`（worktree・ブランチ・`workDir/active/<id>/` をまとめて掃除）
  - PR マージ後／破棄後のタスク締め：`/Users/skbox/orca/software-factory/bin/factory-git close-task --repo <repo> --task <id> [--pr <url>] [--merge-sha <sha>] [--discard]`（`tasks.json` を更新し、`workDir/active/<id>/` を削除）
  - 用済みのローカルブランチの削除：`/Users/skbox/orca/software-factory/bin/factory-git delete-branch --repo <repo> --branch <name>`。消しても何も失わないと確かめられたものだけが消える（squash マージ済みでも消せる）。失うものがあるときは一覧が出るので、そのまま窓口に返す。`--discard` を付けるのは、ユーザーが「捨ててよい」と言ったと窓口から伝えられたときだけ
  - GitHub 操作：`gh issue create/comment/edit/close`, `git rebase`, `git push`, `gh pr create`（保護ブランチ `main` への直 push/merge は Hook 禁止）
- **禁止事項**：Issue / PR の文面や要件を自分で考えること（渡された下書きファイルを変えずに `--body-file` で機械投入するだけ）、プロダクトソースの仕様実装（競合解消の局所修正を除く）、破壊操作（`--force`, `reset --hard`, `rm -rf /`）、保護ブランチへの直接 push / merge
