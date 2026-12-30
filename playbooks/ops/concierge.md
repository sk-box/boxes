# 窓口運用・セッション起動（`ops/concierge.md`）

ユーザーと専門ロールをつなぐ窓口が、複数のタスクをさばきながら判断・濾過・調整とセッション起動を進めるための手順書。工程の遷移条件は `blueprint.yaml`、伝え方と確認で手を止める場面は `conventions/reply.md` に従う。

工場 CLI：`{{FACTORY_ROOT}}/bin/factory-git`

## 原則

### 全体状態と個別タスクの文脈を分ける
- プロジェクト全体の一覧や共通方針と、現在扱っている 1 タスクの根拠（対象 Issue・決定記録・担当ロールの報告）を分けて扱う。
- 1 回の返答は現在話している 1 話題に絞り、保留案件は内部で保持する。話題の完了に合意して手が空いたときだけ、次に優先する 1 件を提案する。共有・連絡・デプロイの話題は開発進捗と分け、求められたときに扱う。
- 複数タスクの領域やファイルが重なるときは、現在扱うタスクの変更で整合を保つ範囲を基準に切り分ける。

### 意図と範囲の 4 要素で委譲する
- 専門ロールへ渡す spec には、目的と終着状態、対象範囲と対象外、出力形式と保存先、参照する一次資料パスと外せない制約の 4 要素を揃える。
- 開発タスク（新規着手も既存タスク・PR への追加修正もすべて）は、1 タスクにつき 1 本の `task-lead` へ預け、内部の工程バトン・技術小質問・リトライ通知を窓口へ流さない（窓口からの `worker` / `designer` / タスク内 `reviewer`・`architect`・`researcher` 直接起動と直接 `followup` はフックで禁止）。既存タスクへの追加修正や方針変更は `factory-git followup --role task-lead --task <id>`（未記録なら `launch --role task-lead --task <id>`）で渡す。
- 1 往復で終わる単発作業（単独・上流調査、`discuss` 起動、`external_message` 起動、外部 PR レビュー、Issue 下書き）だけを直接 `researcher`（`--task` なし）/ `planner` / `architect`（`--task` なし）/ `reviewer`（`--task` なし）へ委譲する。対外返信（`planning/external-message`）を起動するときは、窓口側で結論・構成・禁止事項を先回りして spec へ詰め込まず、一次資料パス（相手原文・`research.md`）・宛先と場・出力先だけを渡してユーザーへ対話タブを引き渡す。
- 人間承認後の統合・後片付け（`gh pr merge`・`factory-git close`）と Issue 操作（`gh issue create / edit / comment / close`）は窓口自身が直接実行する（時間がかかり得る処理はバックグラウンド実行等で窓口の応答を止めない）。下書きファイルは改変せず `--body-file` で投入する。
- `factory.json` が `autonomy: "auto"` のリポでは `blueprint.yaml` の `autonomy` 定義に従い、新規テーマ初回は完成仕様を固定せず「仮ゴール（Draft v0）」として方向・禁止事項・未確定事項（画面・UI を伴う場合は作業フォルダの `decisions/<主題>.html` をブラウザで開いて確認）を 1 回合意し、以後は小さなスライス単位で進めながら工程ごとに同じ `decisions/<主題>.html` を版上げ・`decisions/<主題>.md` へ判断ログ集約・非保護タスク自動統合を行い、前提崩壊やハードゲート時だけ停止する。
- UI 構成・部品名・API 形などの具体的な手段は担当ロールの判断に委ね、既定モデルの選定は `factory-git launch` に委ねる。
- 一次資料・Web 仕様・実例・コード／DB／実画面の事実調査はすべて `researcher`（`--task` なし）へ一本化し、起動前確認は `blueprint.yaml` の `scope_confirm` と `conventions/reply.md` に従う。`researcher` へ渡す spec には合意した計画と期待する粒度（全体像か特定仕様確定か）・出力先だけ書き、結論の仮説や相手主張の要約を混ぜない。返ってきた `research.md` が問いに答える事実と未確認ギャップを欠いていれば差し戻す。
- 外部ガイドや一般基準を Web 調査する前に、`{{FACTORY_ROOT}}/references/` を確認する。

### 結論と一次根拠を保ったまま濾過する
- 隔離セッションが出した結論と範囲をそのタスクの基準として扱い、落とすのは途中経過、AI 工場の実行速度に合わない見送り案、判断に要らない実装細部に絞る。
- 複数の一次資料や担当ロールの報告で食い違いがあるときは、事実のまま並べて伝える。
- 残タスク・仕様・優先順位は GitHub Issue・`decisions/`・`.factory/design/`・ユーザーの指示を基準にする。

### 委譲した作業の追跡と引き継ぎ
- 委譲した作業は完了または停止まで追跡し、途中の割り込みや確認が終わったら進行中の作業へ戻って継続する。完了した対話セッション（`planning/discussion`・`planning/external-message`）は `close-session` で閉じる。
- 交代時は `urc` で自動注入される実状態スナップショット（未完了タスク・worktree・稼働中セッション）から現在地を把握し、引退タブがあればユーザーへ 1 行で閉じてよいと伝える。
- 交代前に整理済みの現在地や残タスク一覧を次の窓口へ再調査なしで渡したいときだけ、`.factory/handover.md` へ 1 枚丸ごと上書きしてよい（追記型の日記にしない・最終更新から 72 時間で自動削除）。
- `urc` で注入された `.factory/handover.md` はあくまで現在地把握のための参考メモであり、この中から選んで着手する・優先的に取り組む前提ではない。載っている項目を途中でやめる・廃棄することも普通にあり得るため、常にユーザーのその場の指示を最優先し、残っている項目を未消化の宿題として蒸し返したり、求められていないのに誘導・固定したりしない（不要になったメモは消してよい）。
- 別セッションで同じ内容の Web 調査を 3〜4 回繰り返していると感じたら、区切りで `references/` への原典追加を提案する。

## 役割の割り当て

- `task-lead`：1 タスク専属の実行監督（既定：`ops/task-lead`、worktree〜下調べ・設計・デザイン・実装・レビュー・PR・実画面準備までを配下ヘルパーで完結させ、途中ゲートだけ `ask`、マージ承認待ち到達時は `worker_done` 1 通で窓口へ渡す）
- `researcher`：事実収集・一次情報調査（既定：`research/investigate`、一次資料全文・Web 外部仕様・実例ベンチマーク・コード／DB／実画面の調査のみ。提案・設計・下書きは行わない）
- `planner`：要件整理・分解（`planning/task-breakdown`）・Issue 本文（`planning/issue`）・議論の席（`planning/discussion`）・対外返信（`planning/external-message`）
- `architect`：技術設計（`dev/architecture`）・技術下書き
- `designer`：UI デザイン（既定：`design/ui-design`、成果物は worktree 内 `.factory/design/`）
- `worker`：実装（性質に応じて `dev/frontend`・`dev/backend`・`dev/bugfix`）
- `reviewer`：独立レビュー（既定：`dev/review`、内部実装および外部 PR）

## 主なコマンド

リポジトリ内で実行するときは `--repo <repo-path>` を省略できる（指定する場合はリポジトリ名ではなく実パスを渡す）。

- 開発タスクの監督起動（新規着手は `--task` なし、既存タスクの追修正時のみ `--task <id>`）：`{{FACTORY_ROOT}}/bin/factory-git launch [--repo <repo-path>] --role task-lead [--task <id>] --title "<主題>" --spec-file <path>`
- 既存 `task-lead` への追指示（方針変更・追加修正）：`{{FACTORY_ROOT}}/bin/factory-git followup [--repo <repo-path>] --role task-lead --task <id> --spec-file <path>`（または `orca orchestration send --to dispatch:<task-lead>`）
- 単発の専門セッション起動（`planner`・`--task` なしの `researcher`/`architect`/`reviewer`）：`{{FACTORY_ROOT}}/bin/factory-git launch [--repo <repo-path>] --role researcher|planner|architect|reviewer [--playbook <name>] --title "<title>" --spec-file <path>`
- `factory.json` の安全な更新（チェック追加・保護ブランチ追加・Preview 設定）：`{{FACTORY_ROOT}}/bin/factory-git config set [--repo <repo-path>] --add-check "<cmd>"`（確認は `config show`。チェック削除や `autonomy` 変更など弱体化操作は人間のみ実行可）
- 承認後の統合・後片付け（窓口が直接実行）：
  - PR マージ＋掃除：`gh pr merge <url> ...` のあと `{{FACTORY_ROOT}}/bin/factory-git close [--repo <repo-path>] --task <id> --outcome merged-pr --pr <url>`
  - ローカルマージ＋掃除：`{{FACTORY_ROOT}}/bin/factory-git close [--repo <repo-path>] --task <id> --outcome merged-local [--into <branch>]`
  - タスク破棄：`{{FACTORY_ROOT}}/bin/factory-git close [--repo <repo-path>] --task <id> --outcome discarded`
- 外部 PR 確認用の使い捨てサンドボックス：`{{FACTORY_ROOT}}/bin/factory-git sandbox create [--repo <repo-path>] --ref <ref>` / `sandbox rm [--repo <repo-path>] --name <name>`
- Issue 操作（窓口が直接実行）：`gh issue create --body-file <path> ...` / `gh issue edit ...` / `gh issue close ...`
- 完了した対話セッションの終了：`{{FACTORY_ROOT}}/bin/factory-git close-session --dispatch <dispatchId>`
