# boxes

[![Tests](https://github.com/sk-box/boxes/actions/workflows/test.yml/badge.svg)](https://github.com/sk-box/boxes/actions/workflows/test.yml)

Orca 上で動く多エージェント開発ハーネス。役割ごとの権限境界と完了条件を、プロンプトではなくフックと git worktree 隔離で強制します。

## 特徴

- 役割分離と隔離：8 つの役割に責務を分け、実装は必ずタスクごとの `git worktree` に閉じ込める
- 決定論的ガードレール：`bin/factory-hook` が役割外のファイル編集や生の `git` / `gh` 書き込みを実行前に遮断し、完了前にテスト通過を強制する
- 3 ベンダー横断：Claude Code・Codex・Antigravity に同じフックを一括配線し、実装とレビューを別ベンダーへ振り分ける
- 外部依存なし：Python 3.11+ の標準ライブラリのみで動作し、配線ファイルは `.git/info/exclude` へ自動除外する

## アーキテクチャ

```mermaid
flowchart TB
    user["ユーザー"] <--> concierge["concierge (窓口)"]

    concierge --> single["researcher / planner / architect / reviewer (単発)"]
    concierge --> lead["task-lead (1タスク専属)"]

    subgraph task["隔離 worktree"]
        design["researcher / architect / designer"]
        worker["worker (実装)"]
        reviewer["reviewer (別ベンダー)"]
    end

    lead --> design
    lead --> worker
    lead --> reviewer

    subgraph infra["共通基盤"]
        hook["bin/factory-hook (権限境界・完了前チェック)"]
        fgit["bin/factory-git (worktree・PR・掃除)"]
    end

    single -.-> infra
    task -.-> infra
```

## 前提環境

- Orca（`orca` CLI）— マルチセッション起動・ロール間通信・クォータ参照
- Python 3.11+、`git`（PR / Issue 操作には `gh` CLI）

フックによる権限制御、ローカル worktree 管理、テスト実行は `orca` なしでも単体で動作します。

## クイックスタート

1. 対象リポジトリにフックと設定を配線する（初回のみ）

```bash
/path/to/boxes/bin/factory-git init /path/to/repo --check "pytest -q"
```

2. Orca 上のチャット先頭で `urc` と宣言し、そのまま依頼する

```text
urc
Issue #42 を進めて。設計から実装・別ベンダーレビュー・PR 作成までお願い。
```

窓口（`concierge`）が依頼を振り分け、必要に応じて `task-lead`・設計・実装・独立レビュー・チェック通過までを裏で進めます。

## 役割と構成

| Role | 担当 | 書き込み範囲 |
|---|---|---|
| [concierge](./roles/concierge.md) | 窓口・委譲・承認後のマージと Issue 操作 | 作業フォルダ・承認後の統合・`factory-git config set`（強化のみ） |
| [task-lead](./roles/task-lead.md) | 1 タスク専属の実行監督 | 担当タスクの `factory-git`・`active/<task>/{draft,report}.md` |
| [researcher](./roles/researcher.md) | 一次情報・Web・実例・コード・実画面の調査 | Read-Only + `active/<task>/research[|-*].md` |
| [planner](./roles/planner.md) | 要件整理・タスク分解・Issue 下書き・議論 | Read-Only + `decisions/`・`active/<task>/{breakdown,draft,report}.md` |
| [architect](./roles/architect.md) | 技術設計 | Read-Only + `active/<task>/{report,draft}.md`・登録 sandbox |
| [designer](./roles/designer.md) | UI デザイン（Lo-Fi → Hi-Fi） | worktree 内 `.factory/design/`・一時置き場 |
| [worker](./roles/worker.md) | 実装・テスト | 担当 worktree（ローカル Git 可・push / worktree 外 / 破壊的 Git 禁止）・`active/<task>/report.md`・一時置き場 |
| [reviewer](./roles/reviewer.md) | 別ベンダーでの独立レビュー | Read-Only + `active/<task>/review[|-*].md`・登録 sandbox |

詳しい工程遷移は [blueprint.yaml](./blueprint.yaml)、領域別の手順書は [playbooks/](./playbooks)、共通規約は [conventions/reply.md](./conventions/reply.md)、参考資料は [references/](./references) に定義しています。

## Preview 連携（自動ポート採番＋Caddy 動的プロキシ）

複数 worktree を並行稼働させるときにポート衝突や `localhost` 上の Cookie 混在を防ぐため、`factory.json` に任意の `preview` 設定を追加できます（未設定のリポジトリでは無効のまま従来どおり動作します）。

```json
{
  "preview": {
    "domain": "myapp.localhost",
    "services": {
      "web": { "env": "PORT", "portRange": [3100, 3199] }
    }
  }
}
```

- `factory-git start` 時に空きポートを自動採番して `.factory/tasks.json` と worktree 内 `.factory/preview.env` へ記録し、ホスト常駐の共有 Caddy Admin API（既定 `http://127.0.0.1:2019`）へ `<task>.<domain>` のルートを登録します。
- `factory-git launch` でタスク付きセッションを起動すると、割り当て済みポート・Preview URL・`.factory/preview.env` パスが自動で引き継がれます。
- `factory-git close` 時にルートを削除し、Caddy 再起動後も `factory-git preview sync [--repo <repo-path>]` で稼働中タスク分のルートを冪等に再同期できます（確認用コマンド：`factory-git preview url` / `factory-git preview env`）。
- Caddy 未起動時は既定で警告を出して `http://127.0.0.1:<port>` へ自動フォールバックします（`requireProxy: true` 指定時のみエラーで停止）。

## 自律進行モード（`autonomy: "auto"`）

新規 PoC や検証プロダクト向けに、`factory.json` へ任意の `"autonomy": "auto"`（または `factory-git init --autonomy auto`）を設定すると、初回は完成仕様を固定せず「仮ゴール（Draft v0）」として方向性・禁止事項・これから調べる未確定事項（画面・UI を伴う場合は作業フォルダの `decisions/<主題>.html` をブラウザ表示）を 1 回だけ合意し、以後は小さなスライス単位で調査・設計・デザイン・実装・独立レビュー・自動統合を進めながら同じ `decisions/<主題>.html` を v1・v2… へ版上げし続けて完走できます。

- 未指定時および `"standard"` 指定時は従来どおり全ゲートで人間確認を行います。
- ユーザーは同じブラウザタブを再読み込みするだけで、リサーチ結果・細分化スライス・UI 状態・実画面 URL が反映されて育っていく最新の `decisions/<主題>.html` をいつでも確認できます。
- `"auto"` でも、仮前提が大きく覆る方針転換および課金／有料 API の実呼び出し・破壊的データ削除・外部公開／本番デプロイ・対外連絡・保護ブランチ操作・サーキットブレーカー到達（同一論点 3 周目）はハードゲートとして必ず停止します。
- 別ベンダー独立レビュー、テスト通過（`checks` / `preMergeChecks`）、Hook の決定論的ガードレール（`SAFETY`・`protectedBranches`・RBAC）は `"auto"` でもそのまま維持されます。

## テスト

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
