# software-factory（最小構成）

```text
ユーザー ⇄ [窓口] ──(横道: 調査・相談)──▶ [横道セッション]  ※編集・Git禁止
              │
              └──(実装)──▶ [Git管理] ──▶ [ワーカー]         ※worktree内のみ編集・Git禁止
                           worktree作成
                           & commit/merge

裏側で縛る仕組みは1つだけ（bin/factory-hook）:
  1. 役割外のファイル編集・Git操作を弾く（代替ガイド付き）
  2. ワーカーが終わる前に factory.json の checks を通させる
  3. 窓口のコンテキストが溜まったら引き継ぎを促す
```

## 構成（コアは2ファイルだけ）

- [harness/hook.py](harness/hook.py) — 全イベント（PreToolUse / PostToolUse / PreInvocation / Stop）を1ファイルで処理
- [git_ops/factory_git.py](git_ops/factory_git.py) — 5コマンド（`init` / `start` / `finish` / `merge` / `status`）
- [bin/factory-hook](bin/factory-hook) / [bin/factory-git](bin/factory-git) — 対象リポから呼ぶ実行ラッパー

## 使い方

```bash
# 1) 対象リポに factory.json と薄い hooks.json を置く（観察から始めるなら --mode audit）
/Users/skbox/orca/software-factory/bin/factory-git init /path/to/repo --check "pytest -q"

# 2) Git管理層から worktree 作成（Orca経由なら --mode orca --agent codex）
/Users/skbox/orca/software-factory/bin/factory-git start \
  --repo /path/to/repo --task T-001 --title "Add feature" --mode orca

# 3) 独立レビュー後、チェック通過でブランチへコミット（worktree は確認用に残す）
FACTORY_ROLE=git /Users/skbox/orca/software-factory/bin/factory-git finish \
  --repo /path/to/repo --task T-001

# 4) 人間の OK 後、main へマージして worktree 掃除
FACTORY_ROLE=git /Users/skbox/orca/software-factory/bin/factory-git merge \
  --repo /path/to/repo --task T-001 --into main

# 5) テスト実行
python3 -m unittest discover -s /Users/skbox/orca/software-factory/tests -v
```
