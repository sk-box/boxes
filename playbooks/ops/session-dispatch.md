# セッション割り当て・起動（`ops/session-dispatch.md`）

工場 CLI を使って専門ロールのセッションを起動し、依頼・終了までを回すための手順書。

工場 CLI：`/Users/skbox/orca/software-factory/bin/factory-git`

## 役割の割り当て

- `planner`：要件整理・分解（`planning/task-breakdown`）・Issue 本文（`planning/issue`）・議論の席（`planning/discussion`）・一次資料調査・文章下書き
- `architect`：技術設計（`dev/architecture`）・コード／DB／環境調査・技術下書き
- `designer`：UI デザイン（既定：`design/ui-design`、成果物は worktree 内 `.factory/design/`）
- `worker`：実装（性質に応じて `dev/frontend`・`dev/backend`・`dev/bugfix`）
- `reviewer`：独立レビュー（既定：`dev/review`、内部実装および外部 PR）
- `git-operator`：Git・GitHub 操作（既定：`ops/git-ops`、常駐 1 本）

## 主なコマンド

- 専門セッションの起動（トークン付与・モデル選定・別ベンダーレビュー・Playbook 添付・議論の経緯付与は `launch` が担う）：
  `/Users/skbox/orca/software-factory/bin/factory-git launch --repo <repo> --role <role> [--playbook <name>] [--task <id>] --title "<title>" --spec-file <path>`
- 常駐 `git-operator` の確認と依頼送信：
  `/Users/skbox/orca/software-factory/bin/factory-git git-agent --repo <repo>` で返る `dispatchId` 宛てに `orca orchestration send` で送る（不在なら `factory-git launch --repo <repo> --role git-operator` で 1 本立てる）。
- 完了した対話／デザインセッションの終了：
  `/Users/skbox/orca/software-factory/bin/factory-git close-session --dispatch <dispatchId>`

## 依頼時の原則

- 渡す材料はゴール・対象スコープ・外せない制約・一次資料のパスに絞る（UI 構成・部品名・API 形は担当ロールの判断に委ねる）。
- コード・DB・環境調査は `architect`、要件・一次資料調査は `planner` へ任せ、完了報告と必要な節だけを受け取る。
- 外部ガイドや一般基準を Web 調査する前に `/Users/skbox/orca/software-factory/references/` を確認する。
