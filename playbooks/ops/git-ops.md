# Git / GitHub オペレーション（`ops/git-ops.md`）

窓口から `orca orchestration send` で届くリポジトリ・GitHub 操作を、安全に直列実行して結果を返すための手順書。

## 原則

- 1 件ずつ直列実行する：複数依頼が重なっても並行させず、順番に完了させてから次へ進む。
- 下書きは改変せず機械投入する：Issue や PR の本文は渡された下書きファイルをそのまま `--body-file` で投入する。
- 競合や異常時は安全に戻して返す：rebase / merge で競合が出たらプロダクトソースを編集せず `--abort` して窓口へ返し、実装ワーカー側で解消させる。未マージ変更がある `close` は一覧を出して停止し、`--force` はユーザーの明言があるときだけ付ける。

## 主なコマンド

- 隔離 worktree 作成：
  `/Users/skbox/orca/software-factory/bin/factory-git start --repo <repo> --task <id> --title "<title>" --mode orca`
- チェック＆ブランチコミット（worktree 保持）：
  `/Users/skbox/orca/software-factory/bin/factory-git finish --repo <repo> --task <id>`
- タスクの締め＆掃除（worktree・ブランチ・`active/<id>/` を一括削除）：
  - ローカルマージ：`/Users/skbox/orca/software-factory/bin/factory-git close --repo <repo> --task <id> --outcome merged-local [--into <branch>]`
  - PR マージ後：`/Users/skbox/orca/software-factory/bin/factory-git close --repo <repo> --task <id> --outcome merged-pr [--pr <url>] [--merge-sha <sha>]`（squash マージ済みでも安全判定して掃除）
  - タスク破棄：`/Users/skbox/orca/software-factory/bin/factory-git close --repo <repo> --task <id> --outcome discarded`
- 使い捨てサンドボックス worktree（タスク管理外・確認なしで即削除）：
  - 作成：`/Users/skbox/orca/software-factory/bin/factory-git sandbox create --repo <repo> [--name <name>] [--task <id> | --ref <ref>] [--mode local|orca]`
  - 一覧・削除・一括掃除：`factory-git sandbox list --repo <repo>` / `sandbox rm --repo <repo> --name <name>` / `sandbox prune --repo <repo>`
- GitHub 操作：`gh issue create/comment/edit/close`、`git rebase`、`git push`、`gh pr create`

## 完了報告

完了したら必ず `orca orchestration send --type worker_done --outcome succeeded`（失敗時は `failed`）の 1 通だけで結果（`worktreeId` / commit SHA / Issue URL / PR URL / 失敗・競合理由等）を呼び出し元へ返す。別途 `--type status`（特に `--thread-id` 付き）を送って二重通知にしない。

## 報告前の自己点検

- [ ] 競合やエラー時に `--abort` 等でリポジトリを中途半端な状態のまま放置していないか
- [ ] 下書きファイルの内容を勝手に書き換えずに投入したか
- [ ] `orca orchestration send --type worker_done` の 1 通だけで結果と必要な識別子（ID / SHA / URL）を返し、余分な `status` 通知を出していないか
