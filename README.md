# Software Factory (Orca-Native Harness & SCM Engine v0.2)

「単一窓口（1セッション常駐） → L2-A SCM/Workspace統制層（worktree・Git・GitHub専任） → 使い捨てワーカー＆別モデル検証」＋「余剰病床（横道プール）」を、**プロジェクトと疎結合な単一エンジン**として育てるためのリポジトリです。

## 設計原則（先行事例からの取り込み）
1. **Repo-First Contract（`factory.json` 1枚だけ）** *(openai/symphony 流)* — プロジェクト側にエンジンコードをコピーせず、テスト/Lintコマンド・`mode`・WIP上限だけを宣言。`factory.json` が無いリポには一切介入しない。
2. **`audit` → `enforce` 段階導入** — 既存リポではまず `mode: "audit"` で観察し、`factory-scm audit-report` で誤爆を潰してから `enforce` へ切替。
3. **拒否時に代替手順を返す Hook** *(gojko/lights-on-software-factory 流)* — `PreToolUse` の `deny` に必ず `Alternative:` を添え、エージェントの無駄な思考ループを防ぐ。
4. **Python が工程・事後ゲート・リトライ上限を握る** *(disler / vercel-labs Eve 流)* — `diff_non_empty` / `claims_match_diff` / `lint` / `archLint` / `test` を機械検証し、リトライ上限（既定2回）超過時は自動エスカレーション。
5. **レビュー待ち WIP バックプレッシャー** *(addyosmani/factory 流)* — レビュー待ちが上限に達したら新規 `provision` を自動停止。ただし**余剰病床（横道）は止めない**。
6. **永続イベントログ（`events.jsonl`）から状態を導出** *(doordash-oss 流)* — セッション世代交代や再起動でも状態がズレない。

## クイックスタート

```bash
# 1) エンジン自身の全テスト実行
python3 -m unittest discover -s /Users/skbox/orca/software-factory/tests -v

# 2) 対象リポへ導入（まず観察するなら --mode audit、即強制なら --mode enforce）
/Users/skbox/orca/software-factory/bin/factory-scm init /path/to/repo \
  --mode audit \
  --test-cmd "pytest -q"

# 3) 状態・空き枠・WIPバックプレッシャーを確認
/Users/skbox/orca/software-factory/bin/factory-scm status --repo /path/to/repo

# 4) L2-A SCM層から worktree 払い出し（--mode orca で Orca ネイティブ作成）
/Users/skbox/orca/software-factory/bin/factory-scm provision \
  --repo /path/to/repo \
  --task T-001 \
  --title "Add feature X" \
  --mode orca \
  --agent codex \
  --spec-file /path/to/repo/.factory/specs/T-001.md

# 5) 事後ゲート検証 & 別モデル・コールドリード検証コマンド生成
/Users/skbox/orca/software-factory/bin/factory-scm verify --repo /path/to/repo --task T-001
/Users/skbox/orca/software-factory/bin/factory-scm review-cmd --repo /path/to/repo --task T-001

# 6) VERIFIED 証跡ありのみ SCM 層で commit / merge / cleanup
FACTORY_ROLE=scm /Users/skbox/orca/software-factory/bin/factory-scm integrate \
  --repo /path/to/repo --task T-001 --merge-into main --cleanup

# 7) audit ログ集計（誤爆確認）
/Users/skbox/orca/software-factory/bin/factory-scm audit-report --repo /path/to/repo
```
