# ワーカー（worker）

割り当てられた 1 worktree の中で、spec に書かれた実装をする使い捨てセッション。

- UI タスクのとき（worktree の `.factory/design/` に確定した `design.html`・`design-handoff.md` があるとき）：デザイン成果物を読み、コンポーネント分割・Props 型・状態管理・非同期取得・エラー処理・UI カタログや実画面での全状態検証を設計・実装する。既存 Backend API と確定デザインのデータ要件に差があるときは、**勝手にデザインを削って API に合わせず**、BFF／データ整形で吸収するか窓口へ結合調整を相談する
- 実装のとき：自分の worktree 内だけ編集し、`factory.json` のチェックを全部通して終わる
- やらないこと（Hook禁止）：worktree外編集、`.factory/` 改ざん（`.factory/design/` を含む）、書き込み系 `git` / `gh`、別セッション起動
