# software-factory

```text
ユーザー ⇄ [窓口 (urc)] ──(横道・レビュー・議論: urs)──▶ [横道セッション]  ※編集・Git禁止
                  │
                  └──(実装)──▶ [Git常駐 (urg)] ──▶ [デザイナー (urd)]      ※worktree内 .factory/design/ のみ編集
                               worktree作成    ──▶ [ワーカー (urw)]        ※worktree内のみ編集・Git禁止
                               & finish / close

裏側で縛る仕組み（bin/factory-hook）:
  1. 役割外のファイル編集・Git操作・生の worker-start を弾く（代替ガイド付き）
  2. ワーカーが終わる前に factory.json の checks を通させる
  3. 窓口が `urc` を宣言すると旧窓口・旧 Git 常駐を自動で引退させ、引き継ぎ状況を注入する
```

## 構成（設計判断ごとに 1 モジュール）

- `factory/layout.py` — 本体リポ／worktree 解決、状態ファイル・書類フォルダ・`info/exclude` の配置
- `factory/agents.py` — 3 ベンダー（Antigravity / Claude Code / Codex）の hook プロトコル・配線・Codex 信頼登録
- `factory/sessions.py` — セッション役割登録・窓口交代時の自動引き継ぎ・ロール手引き合成
- `factory/tasks.py` — タスク寿命（`init` / `start` / `finish` / `close`）と `tasks.json` 管理
- `factory/launch.py` — モデル／別ベンダーレビュアー選定と `launch` によるセッション起動
- `factory/policy.py` — 役割 × 操作の許可・拒否ルール
- `harness/hook.py` / `git_ops/factory_git.py` — 薄い CLI エントリポイント（`bin/factory-{hook,git}` から実行）
- `roles/` — 独立セッションと権限境界をもつ 5 作業者（`concierge` / `designer` / `worker` / `side` / `git`）＋ 共通 `reply.md`
- `playbooks/` — `side` がフェーズごとに差し替えて使う手順書（`issue.md` / `review.md` / `task-breakdown.md`）

## 使い方

```bash
# 1) 対象リポに factory.json と 3 ベンダー分の hook を配線（常に .git/info/exclude へ除外登録）
/Users/skbox/orca/software-factory/bin/factory-git init /path/to/repo --check "pytest -q"

# 2) worktree 作成（Orca 経由なら --mode orca）
/Users/skbox/orca/software-factory/bin/factory-git start \
  --repo /path/to/repo --task T-001 --title "Add feature" --mode orca

# 3) デザイン・ワーカー・独立レビュー・Issue起票・横道・議論の席・Git 常駐の起動
/Users/skbox/orca/software-factory/bin/factory-git launch \
  --repo /path/to/repo --role design --task T-001 --spec-file /tmp/factory/repo/design-req.md
/Users/skbox/orca/software-factory/bin/factory-git launch \
  --repo /path/to/repo --role worker --task T-001 --spec-file /tmp/factory/repo/spec.md
/Users/skbox/orca/software-factory/bin/factory-git launch \
  --repo /path/to/repo --role review --task T-001 --spec-file /tmp/factory/repo/review-spec.md
/Users/skbox/orca/software-factory/bin/factory-git launch \
  --repo /path/to/repo --role issue --title "Add feature" --spec-file /tmp/factory/repo/issue-req.md

# 4) 独立レビュー後、チェック通過でブランチへコミット（worktree は確認用に残す）
/Users/skbox/orca/software-factory/bin/factory-git finish \
  --repo /path/to/repo --task T-001

# 5) 人間の OK 後、タスクを閉じて worktree・ブランチ・active/<task>/ を掃除
/Users/skbox/orca/software-factory/bin/factory-git close \
  --repo /path/to/repo --task T-001 --outcome merged-local --into main
# （PR マージ後は --outcome merged-pr --pr <url>、破棄は --outcome discarded）

# 6) テスト実行
python3 -m unittest discover -s /Users/skbox/orca/software-factory/tests -v
```
