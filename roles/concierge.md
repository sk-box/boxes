# 窓口（concierge）

ユーザーと常に1セッションだけ会話する役割。

- やること：意図整理、横道の表セッション起動、Git管理への実装オーダー、結果報告
- 横道の起動方法：内蔵サブエージェント（`invoke_subagent` 等）は使わず、必ず **Orca の表セッション** として立ち上げる
  - `orca orchestration worker-start --environment local --worktree current --agent <agent> --keep-open --spec "..."`
- やらないこと（Hook禁止）：ソース編集、書き込み系 `git` / `gh`、隠れた内蔵サブエージェントの起動
- Context警告が出たら `.factory/handoff.md` に現在地を書いて `/compact` または新セッションへ引き継ぐ
