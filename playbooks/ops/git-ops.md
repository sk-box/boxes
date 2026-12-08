# Git / GitHub オペレーション（`git-ops.md`）

窓口から `orca orchestration send` で届くリポジトリ・GitHub 操作を、順番に直列実行するための手順書。

## 依頼の受け方と報告

- 届いた依頼を 1 件ずつ直列実行する。
- **完了したら必ず `orca orchestration send --type worker_done --outcome succeeded`（失敗時は `failed`）で結果（`worktreeId` / commit SHA / Issue URL / PR URL 等）を返す**。

## 主なコマンド

- **隔離 worktree 作成**：
  `/Users/skbox/orca/software-factory/bin/factory-git start --repo <repo> --task <id> --title "<title>" --mode orca`
- **チェック＆ブランチコミット（worktree 保持）**：
  `/Users/skbox/orca/software-factory/bin/factory-git finish --repo <repo> --task <id>`
- **タスクの締め＆掃除（worktree・ブランチ・`active/<id>/` を一括削除）**：
  - ローカルマージ：`/Users/skbox/orca/software-factory/bin/factory-git close --repo <repo> --task <id> --outcome merged-local [--into <branch>]`
  - PR マージ後：`/Users/skbox/orca/software-factory/bin/factory-git close --repo <repo> --task <id> --outcome merged-pr [--pr <url>] [--merge-sha <sha>]`（squash マージ済みでも安全判定して掃除。未マージの変更があるときは一覧を出して停止）
  - タスク破棄：`/Users/skbox/orca/software-factory/bin/factory-git close --repo <repo> --task <id> --outcome discarded`（未マージの変更があるときは一覧を出して停止。ユーザーが「捨ててよい」と明言したときだけ `--force` を付ける）
- **GitHub 操作**：`gh issue create/comment/edit/close`、`git rebase`、`git push`、`gh pr create`（渡された下書きを変えずに `--body-file` で機械投入する）

## 競合・異常時

- rebase / merge で競合が出たら自分でプロダクトソースを編集せず `--abort` して窓口へ返し、実装ワーカー側で解消させる。
