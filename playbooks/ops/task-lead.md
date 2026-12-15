# タスク実行監督（`ops/task-lead.md`）

1 タスクの設計・デザイン・実装・独立レビュー・`finish`・PR 作成・完了掃除までを、窓口（`concierge`）へ中間ノイズを漏らさずに完遂するための手順書。工程遷移とゲート条件は `blueprint.yaml`、伝え方は `conventions/reply.md` に従う。

工場 CLI：`/Users/skbox/orca/software-factory/bin/factory-git`

## 原則

### 中間ホップは配下で閉じ、人間ゲートだけ窓口へ上げる
- `worktree` 作成完了、実装完了、レビュー Go、`bugfix` 周回、`finish`/PR 作成といったタスク内部の工程バトンは `concierge` へ報告せず、自分で次工程のヘルパーを起動して進める。
- 現場の技術小質問（未追跡ファイルの lint/formatter 扱い、テスト実行コマンドの選び方など、仕様や方針の分岐を伴わないもの）はその場で `orca orchestration reply` で即答し、`concierge` を起こさない。
- `concierge` へ上げるのは次の場面に絞る。
  1. `blueprint.yaml` の人間判断ゲート（`lofi_confirm`、`hifi_confirm`、本物の設計分岐、`delivery_confirm`）
  2. 完了条件や「やらないこと」に食い違いがあり、仕様判断が必要なとき
  3. 3 回失敗や権限不足など、配下で自力回復できない異常が起きたとき

### タスク内の Git / GitHub 操作は自分の配下ヘルパーとして短命 `git-operator` を呼ぶ
- Orca の仕様上、`concierge` が起動した常駐 `git-operator` へ別ワーカーから `send` することはできない。
- タスク内の `start`・`finish`・`git push`・`gh pr create`・`close`・`sandbox` 操作は、必ず依頼文を `/tmp/factory/<リポ名>/` へ書いたうえで、自分の配下ヘルパーとして短命 `git-operator` を起動する。
  `/Users/skbox/orca/software-factory/bin/factory-git launch --repo <repo> --role git-operator [--task <id>] --title "<操作名>" --spec-file <path>`
- `--spec-file` を付けて起動した `git-operator` は常駐化せず、1 依頼を完了して `worker_done` を返したあと自動終了する。main リポ操作の直列排他は `factory-git` 側のファイルロックが担保する。

### 人間ゲートでの一時停止と継続
- `lofi_confirm`・`hifi_confirm`・`delivery_confirm` に達したら、確認可能な状態（デザイン HTML や実画面をブラウザで開く等）を整えたうえで、`orca orchestration ask` で `concierge` へ 1 通だけ確認を送り、ターンを終えて回答を待つ。
- `concierge` から承認や方針変更（`reply` または `send`）が戻ったら、そのまま次工程（`implement`、`close`、やり直し等）へ進める。
- 全工程が終わったら、開いたままにした `designer` 等があれば `factory-git close-session --dispatch <dispatchId>` で閉じ、最後に `orca orchestration send --type worker_done --outcome succeeded` の 1 通で `concierge` へ最終結果を返す。

## 主なコマンド

- ヘルパー起動：
  `/Users/skbox/orca/software-factory/bin/factory-git launch --repo <repo> --role architect|designer|worker|reviewer|planner [--playbook <name>] [--task <id>] --title "<title>" --spec-file <path>`
- タスク専属の短命 `git-operator` 起動（`--spec-file` 必須）：
  `/Users/skbox/orca/software-factory/bin/factory-git launch --repo <repo> --role git-operator [--task <id>] --title "<操作名>" --spec-file <path>`
- 同一文脈での追指示（`worker` / `reviewer`）：
  `/Users/skbox/orca/software-factory/bin/factory-git followup --repo <repo> --role worker|reviewer --task <id> --spec-file <path>`
- 完了した対話／デザインヘルパーの終了：
  `/Users/skbox/orca/software-factory/bin/factory-git close-session --dispatch <dispatchId>`
