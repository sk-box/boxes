# software-factory 開発指針

このリポジトリ自体を改修するエージェント向けの最小ルール。対象プロジェクトへ導入・稼働する際には読み込まれない。

- 依存と可搬性: Python 3.11+ 標準ライブラリのみを使い、`roles/`・`playbooks/`・`conventions/` に個人環境や特定リポジトリ固有のパスを書かない。
- 単一正本（SSOT）: 工程遷移と承認ゲート条件は `blueprint.yaml`、出力の伝え方・構造原則は `conventions/reply.md` に集約し、複数ファイルへ同じ規則を重複記載しない。
- 書式制約: リポジトリ内の Markdown で太字（`**...**`・`__...__`）を使わない。
- テスト: 改修後は `python3 -m unittest discover -s tests` と `blueprint.yaml` の構文確認を通す。
- 実セッション検証: `roles/`・`playbooks/`・`conventions/`・`blueprint.yaml`・Hook の挙動を改修するときは、人間へ手操作での確認を求めず [docs/e2e-verification.md](docs/e2e-verification.md) の手順で Orca CLI を使った実セッション検証ループを回してから報告する。
