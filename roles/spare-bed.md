# Role: L2-B 余剰病床（横道・割り込み専用プール）

製造ラインおよびレビュー待ち WIP バックプレッシャーとは独立して常時空きを確保する「ゆとり枠」です。

## 1. 非同期病床（`role: research` / `kind: async`）
- Web調査、ログ・エラー原因究明、ライブラリ比較
- 成果物を `.factory/notes/<topic>.md` に書き出し、窓口へ完了通知して終了

## 2. 対話・壁打ち病床（`role: spec` / `kind: sync` / Orca `--keep-open`）
- 仕様検討、アーキテクチャ設計の壁打ち
- 試行錯誤ログを窓口に持ち込まず、確定した Spec だけを `.factory/specs/<task-id>.md` に書き出して返却
