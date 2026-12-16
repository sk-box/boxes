# software-factory

Role（人＝独立セッション・責任・権限境界） × Playbook（手順・ナレッジ・スキル） × Convention（共通規約） × Reference（原典の参考ドキュメント）の 4 層で構成するエージェント開発工場。

## 背景

複数のコーディングエージェントを素のまま 1 リポジトリで動かすと、作業領域の衝突（メインチェックアウトや別タスクへの誤書き込み）、生の Git/PR 操作による事故、テスト未通過のままの完了報告、実装者とレビュワーの同化、作業用設定ファイルの誤コミットが起きやすい。

`software-factory` はプロンプトでのお願いだけに頼らず、ツール実行前後の決定論的フック（`bin/factory-hook`）とタスク単位の Git/worktree ラッパ（`bin/factory-git`）で、役割ごとの権限境界と完了条件を構造的に強制する。

## 前提環境と用語

- 必須：Python 3.10+（標準ライブラリのみ、外部依存なし）、`git`
- 対象エージェント（3 ベンダー）：Claude Code・Codex・Antigravity。`factory-git init` で 3 ベンダー分のフック（`.claude/settings.local.json` / `.codex/hooks.json` / `.agents/hooks.json`）を一括配線し、`.git/info/exclude` へ除外登録する。実装と独立レビューを別ベンダーに分けるクロスベンダー運用にも対応
- 任意：`gh` CLI（PR 作成・更新・マージ時）、`orca` CLI（`--mode orca` での worktree 連携や `launch` / `followup` によるセッション自動起動・追指示を行うオーケストレーション基盤。フック検証や `git` 単独の worktree 管理自体は `orca` なしでも動作する）
- ロール宣言トークン：`urc`（`concierge`）/ `urt`（`task-lead`）/ `urp`（`planner`）/ `ura`（`architect`）/ `urd`（`designer`）/ `urw`（`worker`）/ `urr`（`reviewer`）。セッション冒頭で宣言すると、フックが役割ごとの手引き（`roles/*.md`・`playbooks/**/*.md` 内の `{{FACTORY_ROOT}}` はこのリポジトリの実パスへ自動展開）と権限制約を注入する

## 全体像

```text
ユーザー ⇄ [窓口: concierge (urc)] ──(単発: 計画・分解・Issue・議論: urp)──▶ [planner]   ※Read-Only＋decisions/report/draft
                      │            ──(単発: 技術調査: ura)────────────────▶ [architect] ※Read-Only＋report/draft
                      │            ──(単発: 外部レビュー: urr)────────────▶ [reviewer]  ※Read-Only＋review/report（別ベンダー）
                      │            ※承認後の factory-git close・gh pr merge・Issue 操作は窓口が直接実行
                      │
                      └──(開発タスク: urt)──▶ [task-lead (1タスク専属)] ※中間ホップ吸収・タスク限定 factory-git 直接実行
                                                ├──▶ [architect (ura)] / [designer (urd)]
                                                ├──▶ [worker (urw)]    ※worktree内ソースのみ編集・Git禁止
                                                └──▶ [reviewer (urr)]  ※別ベンダー独立レビュー

裏側で縛る仕組み（bin/factory-hook）:
  1. 役割外のファイル編集・生Git書き込み・ロール外のfactory-git/gh操作・生の worker-start・task-lead 再帰起動を弾く（代替ガイド付き）
  2. ワーカーが終わる前に factory.json の checks を通させる
  3. 窓口が `urc` を宣言すると旧窓口を自動で引退させ、引き継ぎ状況を注入する
```

## 構成

- `roles/` — 独立セッション・責任・権限境界をもつ 7 人の作業者（`concierge` / `task-lead` / `planner` / `architect` / `designer` / `worker` / `reviewer`）
- `playbooks/` — 領域別に分類した疎結合な手順書・スキル（`--playbook dev/frontend` でも短縮名 `frontend` でも指定可、`launch` 時に `<playbook>` タグで注入）
  - `planning/`：`task-breakdown.md` / `issue.md` / `discussion.md`
  - `design/`：`ui-design.md`
  - `dev/`：`architecture.md` / `frontend.md` / `backend.md` / `bugfix.md` / `review.md`
  - `ops/`：`concierge.md` / `task-lead.md`
- `blueprint.yaml` — 工場の工程図（`stages`・呼び出し方・`gates`・`to`/`when` の遷移条件）
- `conventions/` — 全 Role 共通の規約（`reply.md`）
- `references/` — 繰り返し参照する外部ガイド・一次仕様の原典（`README.md` に一覧と昇格基準）
- `factory/` — 設計判断ごとの 6 モジュール（`layout.py` / `agents.py` / `sessions.py` / `tasks.py` / `launch.py` / `policy/`）
- `harness/hook.py` / `git_ops/factory_git.py` — 薄い CLI エントリポイント（`bin/factory-{hook,git}` から実行）

## 使い方

```bash
export FACTORY_ROOT=/path/to/software-factory

# 1) 対象リポに factory.json と 3 ベンダー分の hook を配線（常に .git/info/exclude へ除外登録）
"$FACTORY_ROOT/bin/factory-git" init /path/to/repo --check "pytest -q"

# 2) worktree 作成（Orca 経由なら --mode orca）
"$FACTORY_ROOT/bin/factory-git" start \
  --repo /path/to/repo --task T-001 --title "Add feature" --mode orca

# 3) Role × Playbook で作業者を起動
"$FACTORY_ROOT/bin/factory-git" launch \
  --repo /path/to/repo --role planner --playbook planning/task-breakdown --spec-file /tmp/factory/repo/req.md
"$FACTORY_ROOT/bin/factory-git" launch \
  --repo /path/to/repo --role architect --playbook dev/architecture --spec-file /tmp/factory/repo/arch-req.md
"$FACTORY_ROOT/bin/factory-git" launch \
  --repo /path/to/repo --role designer --task T-001 --spec-file /tmp/factory/repo/design-req.md
"$FACTORY_ROOT/bin/factory-git" launch \
  --repo /path/to/repo --role worker --playbook dev/frontend --task T-001 --spec-file /tmp/factory/repo/spec.md
"$FACTORY_ROOT/bin/factory-git" launch \
  --repo /path/to/repo --role reviewer --task T-001 --spec-file /tmp/factory/repo/review-spec.md
# 3b) 軽微修正や前回指摘の再確認だけコンテキスト継続で追指示（新規でやり直すときは再度 launch）
"$FACTORY_ROOT/bin/factory-git" followup \
  --repo /path/to/repo --role worker --task T-001 --spec-file /tmp/factory/repo/fix-spec.md

# 4) 独立レビュー後、チェック通過でブランチへコミットし、必要なら push・PR 作成（worktree は確認用に残す）
"$FACTORY_ROOT/bin/factory-git" finish \
  --repo /path/to/repo --task T-001
"$FACTORY_ROOT/bin/factory-git" pr create \
  --repo /path/to/repo --task T-001 --body-file /path/to/draft.md
# （単独 push は `factory-git push`、worktree 限定の安全 rebase は `factory-git rebase`）

# 5) 人間の OK 後、タスクを閉じて worktree・ブランチ・active/<task>/ を掃除
"$FACTORY_ROOT/bin/factory-git" close \
  --repo /path/to/repo --task T-001 --outcome merged-local --into main
# （PR マージ後は --outcome merged-pr --pr <url>、破棄は --outcome discarded）

# 5b) 任意：レビュー・外部 PR 確認用の使い捨てサンドボックス（tasks.json とは独立・即削除）
"$FACTORY_ROOT/bin/factory-git" sandbox create \
  --repo /path/to/repo --name repro-1 --task T-001   # または --ref <ref>（Orca 経由なら --mode orca）
"$FACTORY_ROOT/bin/factory-git" launch \
  --repo /path/to/repo --role reviewer --task T-001 --sandbox repro-1 --spec-file /tmp/factory/repo/review-spec.md
"$FACTORY_ROOT/bin/factory-git" sandbox rm --repo /path/to/repo --name repro-1

# 6) テスト実行
python3 -m unittest discover -s "$FACTORY_ROOT/tests" -v
```
