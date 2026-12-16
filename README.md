# software-factory

[![Tests](https://github.com/sk-box/software-factory/actions/workflows/test.yml/badge.svg)](https://github.com/sk-box/software-factory/actions/workflows/test.yml)

---

複数のコーディングエージェントを素のまま 1 リポジトリで動かすと、だいたい同じところで壊れます。メインブランチや別タスクの作業ファイルを上書きする、生の `git` や `gh` で事故を起こす、テストを通さないまま「直しました」と言い切る、書いた本人と同じモデルがレビューして見落とす。

プロンプトで「気をつけて」と書くだけでは、会話が長くなるほど守られなくなります。

`software-factory` は Potato Stack（`pstack`）の考え方をベースにした、多エージェント開発のための工場です。役割（Role）と手順書（Playbook）で仕事を分けつつ、権限境界と完了条件をプロンプトではなくフック（`bin/factory-hook`）と worktree 隔離で強制します。

Orca 上で Claude Code・Codex・Antigravity の 3 ベンダーに同じルールを一括で配線し、実装とレビューは必ず別ベンダーへ振り分けます。Python 側の外部パッケージ依存はなく、Python 3.11+ の標準ライブラリだけで動きます。

## アーキテクチャ

```mermaid
flowchart TB
    user["ユーザー"] <--> concierge["concierge (窓口・承認ゲート)"]

    concierge --> single["単発セッション: planner / architect / reviewer"]
    concierge --> lead["task-lead (1タスク専属)"]

    subgraph task["タスク実行 (隔離 worktree)"]
        design["architect / designer"]
        worker["worker (実装・Git禁止)"]
        reviewer["reviewer (別ベンダー独立レビュー)"]
    end

    lead --> design
    lead --> worker
    lead --> reviewer

    subgraph infra["裏側で強制する基盤"]
        hook["bin/factory-hook (役割境界・生Git遮断・完了前チェック)"]
        fgit["bin/factory-git (worktree隔離・PR・完了掃除)"]
    end

    single -.-> infra
    task -.-> infra
```

## はじめる

前提環境は Orca（`orca` CLI）、Python 3.11+、`git` です（PR・Issue 操作には `gh` CLI を使います）。複数セッションの自動起動・ロール間の通信・クォータ参照は Orca に依存しており、フックによる権限制御とローカル worktree 管理・テスト実行のみ単体でも動作します。

1. 対象リポジトリにフックを配線する（初回 1 回だけ。設定ファイルはすべて `.git/info/exclude` へ自動除外されます）

```bash
/path/to/software-factory/bin/factory-git init /path/to/repo --check "pytest -q"
```

2. チャットセッションの先頭で `urc` と打って、やりたいことをそのまま頼む

必要な準備はこれだけです。worktree の作成、専門ロールの起動、テスト通過チェック、PR 作成、後片付けはすべて窓口（`concierge`）と配下の役割が裏で回します。

## 使い方

### 基本は `urc` だけでいい

人間が話す相手はいつも窓口（`concierge`）の 1 セッションだけです。先頭に `urc` を付けて、普段どおりに依頼します。

```text
urc
ログイン画面のトークン期限切れで無限リダイレクトする不具合がある。再現テストを作って直して。
```

```text
urc
Issue #42 を進めて。設計と UI 案を出してもらってから実装・レビュー・PR 作成までお願い。
```

窓口が受け取ると、裏側で次の流れが動きます。

1. 依頼の性質を見て、調査・分解・議論などの単発作業は専門ロールへ、複数工程をまたぐ実装タスクは 1 タスク専属の監督（`task-lead`）へ渡す
2. `task-lead` が隔離 worktree を切り、必要に応じて設計・UI デザイン・実装・別ベンダーでの独立レビューまでを回してチェックを通す
3. 仕様の判断やマージなど、人間が決めるべき場面だけを窓口へ戻す

<details>
<summary>11 の Playbook</summary>

| Playbook | 用途 |
|---|---|
| [task-breakdown](./playbooks/planning/task-breakdown.md) | 大きい要望を単体で検証できる粒度へ切り分ける |
| [issue](./playbooks/planning/issue.md) | 完了条件と背景を揃えた Issue 本文を下書きする |
| [discussion](./playbooks/planning/discussion.md) | ユーザーと直接対話して方針を決め `decisions/` に残す |
| [ui-design](./playbooks/design/ui-design.md) | Lo-Fi → Hi-Fi の 2 段階で UI デザインを固める |
| [architecture](./playbooks/dev/architecture.md) | 実装前にデータ構造・責務境界・破綻経路を整理する |
| [frontend](./playbooks/dev/frontend.md) | 確定デザインをもとに状態破綻や a11y 欠落のない UI を組む |
| [backend](./playbooks/dev/backend.md) | ドメイン能力・API・データ処理を整合性を保って実装する |
| [bugfix](./playbooks/dev/bugfix.md) | 再現テスト先行で根本原因を突き止めて直す |
| [review](./playbooks/dev/review.md) | 実装者の報告を鵜呑みにせず、差分と仕様から不具合を実証する |
| [concierge](./playbooks/ops/concierge.md) | 窓口の判断・濾過・委譲と統合の運用手順 |
| [task-lead](./playbooks/ops/task-lead.md) | 1 タスクの設計〜実装〜独立レビュー〜PR までの監督手順 |

</details>

<details>
<summary>依頼の例</summary>

```text
要件整理・分解:
  urc
  通知機能を入れたい。まず論点を整理して、実装単位に分けられるか見立てて。

設計の相談:
  urc
  今の認証まわりの構成を調べて、マルチテナント化するならどこが壊れるか教えて。

議論の席:
  urc
  料金プランの設計で迷っている。直接壁打ちして方針を決めたい。

バグ修正:
  urc
  CSV 出力で文字化けする報告が来ている。再現させて直して、レビューまで回して。

外部 PR のレビュー:
  urc
  PR #128 を別ベンダーのレビュアーで見てほしい。設計とエッジケース中心で。

マージと掃除:
  urc
  PR #42 を確認した。マージして worktree とブランチを片付けて。
```

</details>

## 役割

仕事の種類ごとに 7 つの独立セッションへ分けています。それぞれの責任と触れる範囲は、フックが強制します。

| Role | 役割 | 触れる範囲 |
|---|---|---|
| [concierge](./roles/concierge.md) | ユーザー窓口・判断と委譲・承認後のマージと Issue 操作 | 作業メモ・承認後の統合と Issue |
| [task-lead](./roles/task-lead.md) | 1 タスク専属の実行監督・工程バトンと中間エラー吸収 | 担当タスクの worktree と PR 操作のみ |
| [planner](./roles/planner.md) | 要件整理・タスク分解・Issue 下書き・議論の席 | Read-Only + `decisions/`・下書き |
| [architect](./roles/architect.md) | コード調査・データ構造と責務境界の技術設計 | Read-Only + 調査・設計レポート |
| [designer](./roles/designer.md) | 体験・情報階層・UI 設計（Lo-Fi → Hi-Fi） | 隔離 worktree の `.factory/design/` のみ |
| [worker](./roles/worker.md) | 担当 worktree 内の実装とテスト | 担当 worktree のソースのみ（Git 禁止） |
| [reviewer](./roles/reviewer.md) | 実装者と別ベンダーで起動する独立レビュー | Read-Only + レビュー結果 |

## 裏側で縛る仕組み

ルールをプロンプト任せにせず、`bin/factory-hook` がツール実行の前後で 3 つのゲートを掛けます。

- 役割の自動適用：セッション冒頭の宣言トークン（`urc` など）から役割を確定し、手引きと権限制約を自動で注入する。新しい窓口が立ち上がると旧窓口は自動で引退し、引き継ぎ状況が渡る
- 権限外の操作を遮断：役割外のファイル編集、生の `git` 書き込み、権限外の `gh` 操作、生のワーカー起動などを実行前に弾き、正しい代替手段を返す
- 完了前チェック：`worker` が作業を終えようとしたタイミングで `factory.json` のチェックコマンドを自動実行し、通るまで終わらせない

## 開発者向けリファレンス

通常は窓口経由で裏側から実行されますが、手動操作や仕組みの確認が必要な場合はこちらを開いてください。

<details>
<summary>リポジトリ構成とテスト</summary>

- [blueprint.yaml](./blueprint.yaml) — 工程の遷移条件・呼び出し方・承認ゲート
- [roles/](./roles) — 7 つの役割定義（責任と権限境界）
- [playbooks/](./playbooks) — 領域別の手順書（`planning` / `design` / `dev` / `ops`）
- [conventions/](./conventions) — 全ロール共通の伝え方規約（[reply.md](./conventions/reply.md)）
- [references/](./references) — 繰り返し参照する一次仕様・ガイド（[README.md](./references/README.md)）
- [factory/](./factory) — 設計判断ごとの 6 モジュール（`layout.py` / `agents.py` / `sessions.py` / `tasks.py` / `launch.py` / `policy/`）
- [harness/hook.py](./harness/hook.py) ・ [git_ops/factory_git.py](./git_ops/factory_git.py) — `bin/factory-{hook,git}` のエントリポイント
- [tests/](./tests) — 外部依存ゼロの `unittest` スイート

```bash
python3 -m unittest discover -s tests -v
```

</details>

<details>
<summary>内部 CLI（factory-git）コマンド一覧</summary>

```bash
export FACTORY_ROOT=/path/to/software-factory

# 初期化・worktree 作成
"$FACTORY_ROOT/bin/factory-git" init /path/to/repo --check "pytest -q"
"$FACTORY_ROOT/bin/factory-git" start --repo /path/to/repo --task T-001 --title "Add feature" --mode orca

# Role × Playbook の起動・追指示
"$FACTORY_ROOT/bin/factory-git" launch --repo /path/to/repo --role worker --playbook dev/frontend --task T-001 --spec-file /tmp/factory/repo/spec.md
"$FACTORY_ROOT/bin/factory-git" launch --repo /path/to/repo --role reviewer --task T-001 --spec-file /tmp/factory/repo/review.md
"$FACTORY_ROOT/bin/factory-git" followup --repo /path/to/repo --role worker --task T-001 --spec-file /tmp/factory/repo/fix.md

# チェック＆コミット・push・rebase・PR 作成・完了掃除
"$FACTORY_ROOT/bin/factory-git" finish --repo /path/to/repo --task T-001
"$FACTORY_ROOT/bin/factory-git" push --repo /path/to/repo --task T-001
"$FACTORY_ROOT/bin/factory-git" rebase --repo /path/to/repo --task T-001
"$FACTORY_ROOT/bin/factory-git" pr create --repo /path/to/repo --task T-001 --body-file /path/to/draft.md
"$FACTORY_ROOT/bin/factory-git" close --repo /path/to/repo --task T-001 --outcome merged-local --into main

# 外部 PR 確認・再現検証用の使い捨てサンドボックス
"$FACTORY_ROOT/bin/factory-git" sandbox create --repo /path/to/repo --name repro-1 --ref <ref>
"$FACTORY_ROOT/bin/factory-git" sandbox rm --repo /path/to/repo --name repro-1
```

</details>

## License

[MIT](./LICENSE)
