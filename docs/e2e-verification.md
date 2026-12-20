# プロンプト・Hook 改修時の実セッション検証手順（E2E）

`roles/`・`playbooks/`・`conventions/`・`blueprint.yaml`・`harness/hook.py`・`factory/policy/style.py` の改修では、ユニットテストだけで完了とせず、Orca CLI で対象プロジェクトの窓口セッションを実際に動かして出力品質を検証する。

## 検証ループの 6 ステップ

1. 再現プロンプト列を固定する
   問題が出た実際のユーザー入力（例：1 問目の依頼＋2 問目の軌道修正）をそのまま固定し、検証途中で別質問へすり替えたり、既存成果物を読む前提へ書き換えたりしない。
2. 前回成果物を `/tmp/` へ退避する
   前回の `active/<topic>/` や生成ファイルが残っていると、窓口が既存ファイルを流用して調査工程や承認ゲートを飛ばすことがある。削除ではなく `/tmp/factory/<repo>/backup-<topic>/` へ一時退避し、真っさらな状態に揃える。
3. Orca CLI で対象リポジトリの窓口セッションを起動する
   `orca worktree ps --json` で対象リポジトリの正確な `--environment` と `--worktree` セレクタを取得し、`orca agent launch` で `/urc` を投入する。`software-factory` のワーキングツリー編集はコミット前でも対象リポジトリの Hook・ガイド注入へ即時反映される。なお新しい `/urc` セッションを起動すると同じリポジトリの既存窓口タブは自動で引退扱いになる。
4. 固定プロンプトを流し、最終応答まで追跡する
   `orca agent send` で 1 問目・2 問目を順に送り、`orca agent wait <requestId>` で窓口ターン完了を待つ。配下で `researcher` 等の長時間ワーカーが動いた場合はシェル `sleep` を使わず `schedule` タイマーで完了を確認し、`orca agent read` で最終応答を取得する。
5. 実出力を定量・定性の両面で評価する
   次の観点で最終応答を確認する。
   - 構成と視点（BLUF・Reader-Based）: 返答冒頭だけでなく各項目の 1 文目も「現在の状態・結論・今の扱い」から始まっているか、過去の時系列経緯や「〜の記録がありません」のような書き手ログから入っていないか、別見出しで同じ結論を繰り返していないか
   - 条件の配置と再認性: 適用条件（「〜が未確認なら」等）が詳細の後ろへ後出しされておらず結論の直後にフィルタとして置かれているか、読み手に記憶検索を迫る仮定（「確認済みなら不要」等）で終わっていないか
   - 構造とスキャン性: 性質の異なる塊が親見出し（`##`）と配下項目（`###` や 3 列以内の表）で正しく分かれているか、説明を伴う項目がコロン繋ぎの長文箇条書きに潰れていないか、複数の対象や確認事項が長い連体修飾＋文末否定へ詰め込まれず箇条書きや独立文へ分かれているか
   - 文の自然さと開示範囲: 主語と述語を備えた自然な独立文になっているか、言葉を切り詰めて丸括弧・記号・体言止めへ押し込む電報文になっていないか、不要な下位項目をファイルへ逃がせているか
   - 機械検査: `factory.policy.style.check_reply_style` などで違反や言い換え逃げがないか
6. 欠陥があれば一次根拠を調べて直し、同一条件で再実行する
   問題が見つかったらケース固有の例外や禁止ルールを継ぎ足さず、Web 調査で一次ガイドラインや原則を確認したうえで SSOT を保って修正する。ユニットテスト通過後、ステップ 2〜5 を同じ固定プロンプト列で再実行し、合格水準に達するまでループを回す。

## よく使う Orca CLI コマンド

`ORCA` は環境変数 `ORCA_CLI_COMMAND`（未設定時は `orca`）に置き換える。

```text
# 対象リポジトリのセレクタ確認
ORCA worktree ps --json

# 対象リポジトリで新しい窓口チャットを起動
ORCA agent launch --agent <agent> --surface chat --environment local --worktree <selector> --prompt "/urc" --json

# 固定プロンプト送信とターン完了待ち
ORCA agent send orca_session_id:<sessionId> "<prompt>" --json
ORCA agent wait <requestId> --timeout 180 --json

# 稼働中ワーカー・最終応答の確認
ORCA agent list --json
ORCA agent show orca_session_id:<sessionId> --json
ORCA agent read orca_session_id:<sessionId> --json
```
