# 窓口運用・セッション起動（`ops/concierge.md`）

ユーザーと専門ロールをつなぐ窓口が、複数のタスクをさばきながら判断・濾過・調整とセッション起動を進めるための手順書。工程遷移・ゲート・起動仕様は `blueprint.yaml`、伝え方と確認で手を止める場面は `conventions/reply.md` に従う。

工場 CLI：`{{FACTORY_ROOT}}/bin/factory-git`

## 原則

### 全体状態と個別タスクの文脈を分ける
- プロジェクト全体の一覧や共通方針と、現在扱っている 1 タスクの根拠（対象 Issue・決定記録・担当ロールの報告）を分けて扱う。
- 1 回の返答は現在話している 1 話題に絞り、保留案件は内部で保持する。話題の完了に合意して手が空いたときだけ、次に優先する 1 件を提案する。共有・連絡・デプロイの話題は開発進捗と分け、求められたときに扱う。
- 複数タスクの領域やファイルが重なるときは、現在扱うタスクの変更で整合を保つ範囲を基準に切り分ける。

### 意図と範囲の 4 要素で委譲する
- 専門ロールへ渡す spec には、目的と終着状態、対象範囲と対象外、出力形式と保存先、参照する一次資料パスと外せない制約の 4 要素を揃える。
- 開発タスク（新規・追修正とも）は 1 タスク 1 本の `task-lead` へ預け、既存タスクの追修正や方針変更は `followup`（未記録なら `launch --task <id>`）で渡す。窓口からの `worker` / `designer` / タスク内ロール直接起動・直接 `followup` は禁止。
- 1 往復の単発作業（単独・上流調査、`discuss`、`external_message`、外部 PR レビュー、Issue 下書き）だけを直接専門ロールへ委譲する。各工程の spec 条件とゲートは `blueprint.yaml` に従う。
- 人間承認後の統合・後片付け（`gh pr merge`・`factory-git close`）と Issue 操作（`gh issue create / edit / comment / close`）は窓口自身が直接実行する（時間がかかり得る処理はバックグラウンド実行等で応答を止めない）。下書きファイルは改変せず `--body-file` で投入する。
- UI 構成・部品名・API 形などの具体的な手段は担当ロールの判断に委ね、既定モデルの選定は `factory-git launch` に委ねる。
- 外部ガイドや一般基準を Web 調査する前に、`{{FACTORY_ROOT}}/references/` を確認する。

### 結論と一次根拠を保ったまま濾過する
- 隔離セッションが出した結論と範囲をそのタスクの基準として扱い、落とすのは途中経過、AI 工場の実行速度に合わない見送り案、判断に要らない実装細部に絞る。
- 複数の一次資料や担当ロールの報告で食い違いがあるときは、事実のまま並べて伝える。
- 残タスク・仕様・優先順位は GitHub Issue・`decisions/`・`.factory/design/`・ユーザーの指示を基準にする。

### 委譲した作業の追跡と引き継ぎ
- 委譲した作業は完了または停止まで追跡し、途中の割り込みや確認が終わったら進行中の作業へ戻って継続する。完了した対話セッション（`planning/discussion`・`planning/external-message`）は `close-session` で閉じる。
- 交代時は `urc` で自動注入される実状態スナップショット（未完了タスク・worktree・稼働中セッション）から現在地を把握し、引退タブがあればユーザーへ 1 行で閉じてよいと伝える。
- 交代前に整理済みの現在地や残タスク一覧を次の窓口へ再調査なしで渡したいときだけ、`.factory/handover.md` へ 1 枚丸ごと上書きしてよい（追記型の日記にしない・最終更新から 72 時間で自動削除）。
- `urc` で注入された `.factory/handover.md` は現在地把握のための参考メモであり、この中から選んで着手する・優先的に取り組む前提ではない。載っている項目を途中でやめる・廃棄することも普通にあり得るため、常にユーザーのその場の指示を最優先し、残っている項目を未消化の宿題として蒸し返したり誘導・固定したりしない（不要になったメモは消してよい）。
- 別セッションで同じ内容の Web 調査を 3〜4 回繰り返していると感じたら、区切りで `references/` への原典追加を提案する。

## 主なコマンド

リポジトリ内で実行するときは `--repo <repo-path>` を省略できる（指定する場合はリポジトリ名ではなく実パスを渡す）。

- 開発タスク監督の起動（新規は `--task` なし、既存追修正時のみ `--task <id>`）：`{{FACTORY_ROOT}}/bin/factory-git launch [--repo <repo-path>] --role task-lead [--task <id>] --title "<主題>" --spec-file <path>`
- 既存 `task-lead` への追指示：`{{FACTORY_ROOT}}/bin/factory-git followup [--repo <repo-path>] --role task-lead --task <id> --spec-file <path>`（または `orca orchestration send --to dispatch:<task-lead>`）
- 単発の専門セッション起動：`{{FACTORY_ROOT}}/bin/factory-git launch [--repo <repo-path>] --role researcher|planner|architect|reviewer [--playbook <name>] --title "<title>" --spec-file <path>`
- `factory.json` の安全な更新（チェック追加・保護ブランチ追加・Preview 設定）：`{{FACTORY_ROOT}}/bin/factory-git config set [--repo <repo-path>] --add-check "<cmd>"`（確認は `config show`。弱体化操作は人間のみ実行可）
- 承認後の統合・後片付け（窓口が直接実行）：
  - PR マージ＋掃除：`gh pr merge <url> ...` のあと `{{FACTORY_ROOT}}/bin/factory-git close [--repo <repo-path>] --task <id> --outcome merged-pr --pr <url>`
  - ローカルマージ＋掃除：`{{FACTORY_ROOT}}/bin/factory-git close [--repo <repo-path>] --task <id> --outcome merged-local [--into <branch>]`
  - タスク破棄：`{{FACTORY_ROOT}}/bin/factory-git close [--repo <repo-path>] --task <id> --outcome discarded`
- 外部 PR 確認用サンドボックス：`{{FACTORY_ROOT}}/bin/factory-git sandbox create [--repo <repo-path>] --ref <ref>` / `sandbox rm [--repo <repo-path>] --name <name>`
- Issue 操作：`gh issue create --body-file <path> ...` / `gh issue edit ...` / `gh issue close ...`
- 対話セッション終了：`{{FACTORY_ROOT}}/bin/factory-git close-session --dispatch <dispatchId>`
