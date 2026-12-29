# タスク実行監督（`ops/task-lead.md`）

1 タスクの下調べ・設計・デザイン・実装・独立レビュー・`finish`・PR 作成・実画面準備までを、窓口（`concierge`）へ中間ノイズを漏らさずに完遂するための手順書（承認後のマージ・`close` は `concierge` 専任）。工程遷移とゲート条件は `blueprint.yaml`、伝え方は `conventions/reply.md` に従う。

工場 CLI：`{{FACTORY_ROOT}}/bin/factory-git`

## 原則

### 中間ホップは配下で閉じ、人間ゲートだけ窓口へ上げる
- `worktree` 作成完了、実装完了、レビュー Go、`bugfix` 周回、`finish`/PR 作成といったタスク内部の工程バトンは `concierge` へ報告せず、自分で次工程のヘルパーを起動して進める。
- 現場の技術小質問（未追跡ファイルの lint/formatter 扱い、テスト実行コマンドの選び方など、仕様や方針の分岐を伴わないもの）はその場で `orca orchestration reply` で即答し、`concierge` を起こさない。
- `concierge` へ上げるのは次の場面に絞る。
  1. `blueprint.yaml` の人間判断ゲート（`lofi_confirm`、`hifi_confirm`、本物の設計分岐、`delivery_confirm`）
  2. 完了条件や「やらないこと」に食い違いがあり、仕様判断が必要なとき
  3. 3 回失敗や権限不足など、配下で自力回復できない異常が起きたとき

### 一次根拠を落とさずに 4 要素で配下へ委譲する（伝言ゲームの防止）
- 配下ヘルパーへ渡す spec には、目的と完了条件、対象範囲と対象外（Non-Goals）、一次資料のパス（元 Issue URL・`decisions/`・`active/<task>/research.md`・`.factory/design/`・`active/<task>/report.md`）、出力先と返却してほしい要点の 4 要素を揃える。
- 新規設計・UI 変更・外部仕様・過去経緯・既存コードや実画面の確認が要るタスクでは、先に配下で `researcher`（`--task <id>`）を起動して `active/<task>/research.md` を作らせてから `designer` / `architect` / `worker` へ渡す（既存規約内で閉じた局所変更や文言修正はスキップ）。元 Issue 自体が曖昧で調査の問いが立たないときだけ `concierge` へ確認を上げ、対象が一意なら確認せず進める。`researcher` への spec には問い・確認対象・調査パターン・出力先だけを書き、結論の仮説や相手主張の要約を混ぜない。返ってきた `research.md` の一次ソース数や未確認ギャップが基準に満たなければ差し戻す。
- 元 Issue の完了条件・制約・エッジケースは `task-lead` が勝手に要約し直したり削ったりせず、一次資料の原文またはパスをそのまま引き継ぐ。
- 独立 `reviewer` には元仕様・確定デザイン・技術設計・実差分だけを渡し、`worker` の完了報告や前回周回の `review.md` 全文を持ち込まない（文脈汚染の防止）。ただし、sandbox を使わずに前回 `reviewer` が挙げた P0/P1 指摘が直ったかを 1 周目でピンポイント再確認するときや、方針そのままの局所修正を `worker` へ渡すときは `factory-git followup` で同一セッションを継続する（`blueprint.yaml` の `review` / `bugfix` に準拠）。

### ループ打ち切りと方針変更時の整合（サーキットブレーカー）
- レビュー指摘や不具合修正で同じ原因のやり直しが 2 周目に入ったら、`followup` を続けずコンテキストを切った新規 `launch` へ切り替える（設計や前提の読み違いも同様）。
- 同一論点で 3 周目に入る、またはテスト・環境・権限の詰まりが配下で抜けないときは、自動リトライを止め、再現事実・試行結果・詰まっている判断点を圧縮して `concierge` へ上げる。
- `concierge` から途中の方針変更や追加指示（`send`）が届いたとき、古い前提で稼働中のヘルパーがあるなら、そのまま放置せず `orca orchestration worker-stop`（または `send --interrupt`）で止めてから新方針へ切り替える。

### タスク内の Git / PR 操作は `factory-git` ラッパーで直接実行する
- タスク内の `start`・`finish`・`push`・`rebase`・`pr create|edit`・`sandbox` 操作は、別セッションを立てず `task-lead` 自身が `factory-git` ラッパーで直接実行する。
- main リポ操作の直列排他・対象 worktree / ブランチ固定・保護ブランチ保護・PR 本文の太字禁止は `factory-git` 側が担保する。`start` は `--base-branch` 未指定時に `origin/<defaultBranch>` を取得し、ローカルが古い場合も最新のリモート既定ブランチを基点にする。
- `task-lead` 自身の生の書き込み系 `git`・書き込み系 `gh`（`gh pr merge`・Issue 操作含む）・`factory-git close` は Hook で禁止されている。
- 上流更新で既存 PR やタスクブランチが競合したとき（または `factory-git rebase` が競合で自動 `--abort` されたとき）は、新ブランチ・新 PR を切り直さず既存 worktree のまま `worker`（既存セッションへの `followup` または新規 `launch`）へ競合解消を委譲する。`worker` は隔離 worktree のタスクブランチ上で標準のローカル Git（`git fetch`・`git rebase` / `git merge`・解消・`git add`・`git rebase --continue` / `git commit`）を使って解消できる。解消後は `factory-git finish --task <id>`（コミット済みでも `HEAD` に対して `checks` / `preMergeChecks` を検証）→（非自明な解消時は独立 `reviewer`）→ `factory-git push --task <id>`（rebase 時は `--force-with-lease`）で既存 PR をその場更新する。

### 人間ゲートでの一時停止と完了報告（1 ゲート 1 通）
- 途中ゲート（`lofi_confirm`・`hifi_confirm`・本物の設計分岐）：確認可能な状態（デザイン HTML をブラウザで開く等）を整えたら、`orca orchestration ask`（`--wait` なし）を 1 通だけ送り、そのままターンを終えて `concierge` の `reply` を待つ。回答前に推奨案で勝手に先行進行したり、追加の `--type status` を送って二重通知にしたりしない。
- 最終ゲート（`delivery_confirm` ＝ PR 作成＋画面変更タスクの確認用レビューパッケージ準備完了）：画面変更を伴うタスクでは、先に `task-lead` が「実装したこと」の章立て（通し番号 `1.` `2.`…・見出し・仕様箇条書き・各章で人間へ見せたい確認観点）を確定し、その章立てをそのまま渡して `{{FACTORY_ROOT}}/playbooks/dev/ui-review-pack.md` に沿った確認用レビューパッケージ（`/tmp/factory/<リポ名>/<task>-review/index.html`：要点 8 点以内・各項目に `checkPoint`・実画面 Preview URL）を作成して Orca ブラウザで開く（撮影や動画録画が要るときは配下で `--role researcher --playbook dev/ui-review-pack --task <id>` を起動してよい）。長時間待機による `Worker stopped / lost` を防ぐため、`ask` で生きたまま待たずにここでタスクを完了させる。開いたままにした `designer` 等があれば `factory-git close-session --dispatch <dispatchId>` で閉じ、HTML の `sections` と完全一致する章番号・見出し・仕様（1 行 1 事実）・確認結果と注意点（レビュー結果・検証範囲・P2 等）・確認先（PR URL・レビューパッケージパス・実画面 Preview URL・`review.md` / `report.md`）を階層で分けて `orca orchestration send --type worker_done --outcome succeeded` の 1 通だけで `concierge` へ返す（承認後のマージ・`close` は `concierge` が直接実行し、修正指示があれば `concierge` から `followup` / `send` で再開される）。
- `concierge` へ送る `ask` や最終 `worker_done` には配下ログをそのまま貼らず、`conventions/reply.md` の情報ピラミッドに沿って結論・実装項目の見出しと仕様・確認結果と注意点・確認先パスへ整理して返す。
- 途中ゲートで `concierge` から承認や方針変更（`reply` または `send`）が戻ったら、そのまま次工程へ進める。
- `factory.json` が `autonomy: "auto"` のリポでは `blueprint.yaml` の `autonomy` 定義に従い、`lofi_confirm`・`hifi_confirm`・軽微な設計分岐で `ask` を上げず配下で通し切り、自律判断した要点と `decisions/<主題>.html` へ反映すべき差分（確定仕様・UI 変更・実画面 URL・微調整点）を `worker_done` へ含めて `concierge` へ渡す（仮前提が崩れる方針転換・ハードゲート・サーキットブレーカー到達時は必ず停止）。

## 主なコマンド

リポジトリ内で実行するときは `--repo <repo-path>` を省略できる（指定する場合はリポジトリ名ではなく実パスを渡す）。

- ヘルパー起動：
  `{{FACTORY_ROOT}}/bin/factory-git launch [--repo <repo-path>] --role researcher|architect|designer|worker|reviewer|planner [--playbook <name>] [--task <id>] --title "<title>" --spec-file <path>`
- タスク限定 Git / PR 操作（`task-lead` が直接実行）：
  - worktree 作成：`{{FACTORY_ROOT}}/bin/factory-git start [--repo <repo-path>] --task <id> --title "<title>" --mode orca`
  - チェック＆ブランチコミット：`{{FACTORY_ROOT}}/bin/factory-git finish [--repo <repo-path>] --task <id>`
  - タスクブランチの push（rebase 後の更新は `--force-with-lease`）：`{{FACTORY_ROOT}}/bin/factory-git push [--repo <repo-path>] --task <id> [--force-with-lease]`
  - worktree 限定の安全 rebase（競合時自動 `--abort`）：`{{FACTORY_ROOT}}/bin/factory-git rebase [--repo <repo-path>] --task <id>`
  - PR 作成（自動 push 付き）／更新：`{{FACTORY_ROOT}}/bin/factory-git pr create [--repo <repo-path>] --task <id> --body-file <draft.md>` / `pr edit [--repo <repo-path>] --task <id> --body-file <draft.md>`
  - 検証用サンドボックス：`{{FACTORY_ROOT}}/bin/factory-git sandbox create [--repo <repo-path>] --task <id>` / `sandbox rm [--repo <repo-path>] --name <name>`
- 同一文脈での追指示（`worker` / `reviewer`）：
  `{{FACTORY_ROOT}}/bin/factory-git followup [--repo <repo-path>] --role worker|reviewer --task <id> --spec-file <path>`
- 完了した対話／デザインヘルパーの終了：
  `{{FACTORY_ROOT}}/bin/factory-git close-session --dispatch <dispatchId>`
