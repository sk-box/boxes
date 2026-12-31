#!/usr/bin/env python3
"""Executable specifications for output style policies (Markdown bold and Orca inline visuals)."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    clean_factory_env,
    cleanup_factory_tmp,
    edit_tool_event,
    init_factory_repo,
    make_policy_context,
    make_temp_repo_root,
    patch_tool_event,
    read_tool_event,
    shell_tool_event,
    write_tool_event,
)

from factory import policy, tasks

ORCA_INLINE_VISUAL_SKILL = "/Applications/Orca.app/Contents/Resources/native-chat-visuals/skills/orca-chat-visuals/SKILL.md"
ORCA_CHAT_SCRATCH_HTML = os.path.expanduser("~/Library/Application Support/orca/chat-scratch/sess-1/report.html")


class _SharedStyleRepoMixin(unittest.TestCase):
    """Provides a shared factory repo and worktree for style policy specifications."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp, cls.base, repo_path = make_temp_repo_root()
        cls.repo = init_factory_repo(repo_path)
        with clean_factory_env():
            t = tasks.start_task(cls.repo, task_id="T-STY", title="Style Rules")
        cls.wt = Path(t["worktreePath"]).resolve()

    @classmethod
    def tearDownClass(cls) -> None:
        cleanup_factory_tmp(cls.repo)
        cls._tmp.cleanup()


class MarkdownBoldPolicyTests(_SharedStyleRepoMixin):
    """Markdown bold syntax is prohibited in documents, patches, heredocs, and GitHub bodies."""

    def test_markdown_bold_markers_are_blocked_in_document_writes(self) -> None:
        planner = make_policy_context("planner", self.repo)
        doc_path = self.repo / ".factory" / "work" / "active" / "T-STY" / "draft.md"

        for bad_markdown in (
            "- **結論**：修正した\n",
            "ここは ***最重要*** です\n",
            "これは __強調__ です\n",
        ):
            with self.subTest(content=bad_markdown):
                verdict = policy.decide_pre_tool_use(write_tool_event(doc_path, content=bad_markdown), planner)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "STYLE")
                self.assertIn("[STYLE:", verdict.reason)

    def test_non_bold_markdown_constructs_and_code_blocks_are_allowed(self) -> None:
        planner = make_policy_context("planner", self.repo)
        doc_path = self.repo / ".factory" / "work" / "active" / "T-STY" / "draft.md"
        safe_markdown = (
            "# タイトル\n\n"
            "- 項目: `**inline**` と `__inline__`\n"
            "- 対象パス: src/**/*.ts と *italic* と __init__\n"
            "- 数式: a ** b ** c\n\n"
            "***\n\n"
            "```python\n"
            "def f(**kwargs):\n"
            "    return 2 ** 3\n"
            "```\n"
        )

        verdict = policy.decide_pre_tool_use(write_tool_event(doc_path, content=safe_markdown), planner)

        self.assertTrue(verdict.allow, verdict.reason)

    def test_non_markdown_source_files_are_unaffected_by_bold_rule(self) -> None:
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt)

        verdict = policy.decide_pre_tool_use(
            write_tool_event(self.wt / "app.py", content='s = "**not markdown**"\n'),
            worker,
        )

        self.assertTrue(verdict.allow, verdict.reason)

    def test_partial_edit_allows_unchanged_bold_in_context_and_blocks_newly_added_bold(self) -> None:
        planner = make_policy_context("planner", self.repo)
        doc_path = self.repo / ".factory" / "work" / "active" / "T-STY" / "draft.md"

        keep_existing = policy.decide_pre_tool_use(
            edit_tool_event(doc_path, old_string="**既存**\n古い文", new_string="**既存**\n新しい文"),
            planner,
        )
        add_new = policy.decide_pre_tool_use(
            edit_tool_event(doc_path, old_string="古い文", new_string="**新規太字**の文"),
            planner,
        )

        self.assertTrue(keep_existing.allow, keep_existing.reason)
        self.assertFalse(add_new.allow)
        self.assertEqual(add_new.code, "STYLE")

    def test_apply_patch_and_heredoc_block_markdown_bold_while_allowing_plain_text(self) -> None:
        planner = make_policy_context("planner", self.repo)
        doc_path = self.repo / ".factory" / "work" / "active" / "T-STY" / "draft.md"

        patch_with_bold = f"*** Begin Patch\n*** Add File: {doc_path}\n+# 見出し\n+- **NG**: 太字\n*** End Patch\n"
        patch_plain = f"*** Begin Patch\n*** Add File: {doc_path}\n+# 見出し\n+- OK: プレーン\n*** End Patch\n"
        heredoc_with_bold = f"cat <<'EOF' > {doc_path}\n**だめ**\nEOF"

        self.assertFalse(policy.decide_pre_tool_use(patch_tool_event(patch_with_bold), planner).allow)
        self.assertTrue(policy.decide_pre_tool_use(patch_tool_event(patch_plain), planner).allow)
        self.assertFalse(policy.decide_pre_tool_use(shell_tool_event(heredoc_with_bold, cwd=self.repo), planner).allow)

    def test_gh_pr_and_issue_bodies_block_markdown_bold_for_concierge(self) -> None:
        concierge = make_policy_context("concierge", self.repo)
        bad_body_file = self.base / "pr-bad.md"
        ok_body_file = self.base / "pr-ok.md"
        bad_body_file.write_text("## 背景\n**太字あり**\n", encoding="utf-8")
        ok_body_file.write_text("## 背景\n太字なし\n", encoding="utf-8")

        cases = [
            ("gh pr create --body with bold", 'gh pr create --title "t" --body "## 概要\n- **変更点**: A"', False),
            ("gh pr create --body plain", 'gh pr create --title "t" --body "## 概要\n- 変更点: A"', True),
            ("gh issue create --body-file with bold", f'gh issue create --title "t" --body-file "{bad_body_file}"', False),
            ("gh issue create --body-file plain", f'gh issue create --title "t" --body-file "{ok_body_file}"', True),
        ]

        for label, cmd, expected_allow in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), concierge)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)
                if not expected_allow:
                    self.assertEqual(verdict.code, "STYLE")
                    self.assertIn("[STYLE:", verdict.reason)


class InlineVisualPolicyTests(_SharedStyleRepoMixin):
    """Orca inline chat visuals are blocked across all roles; standalone HTML files stay allowed."""

    def test_reading_orca_inline_visual_skill_is_blocked_for_all_roles(self) -> None:
        role_contexts = [
            ("concierge", make_policy_context("concierge", self.repo)),
            ("planner", make_policy_context("planner", self.repo)),
            ("worker", make_policy_context("worker", self.repo, worktree_root=self.wt)),
            ("undeclared", make_policy_context(None, self.repo)),
        ]

        for label, ctx in role_contexts:
            with self.subTest(role=label):
                verdict = policy.decide_pre_tool_use(read_tool_event(ORCA_INLINE_VISUAL_SKILL), ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "STYLE")
                self.assertIn("[STYLE:", verdict.reason)

    def test_writing_to_orca_chat_scratch_is_blocked_via_write_patch_and_shell(self) -> None:
        role_contexts = [
            ("concierge", make_policy_context("concierge", self.repo)),
            ("planner", make_policy_context("planner", self.repo)),
            ("worker", make_policy_context("worker", self.repo, worktree_root=self.wt)),
            ("undeclared", make_policy_context(None, self.repo)),
        ]

        for label, ctx in role_contexts:
            with self.subTest(via="write_file", role=label):
                verdict = policy.decide_pre_tool_use(
                    write_tool_event(ORCA_CHAT_SCRATCH_HTML, content="<h1>x</h1>"),
                    ctx,
                )
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "STYLE")
                self.assertIn("[STYLE:", verdict.reason)

        concierge = make_policy_context("concierge", self.repo)
        patch_bad = f"*** Begin Patch\n*** Add File: {ORCA_CHAT_SCRATCH_HTML}\n+<h1>x</h1>\n*** End Patch\n"
        patch_verdict = policy.decide_pre_tool_use(patch_tool_event(patch_bad), concierge)
        self.assertFalse(patch_verdict.allow)
        self.assertEqual(patch_verdict.code, "STYLE")

        forbidden_shell_cmds = [
            f'cat "{ORCA_INLINE_VISUAL_SKILL}"',
            "printenv ORCA_CHAT_SCRATCH_DIR",
            'cat <<EOF > "$ORCA_CHAT_SCRATCH_DIR/report.html"\n<h1>x</h1>\nEOF',
            f'cp /tmp/a.html "{ORCA_CHAT_SCRATCH_HTML}"',
            'python3 -c \'import os; open(os.environ["ORCA_CHAT_SCRATCH_DIR"] + "/a.html", "w").write("x")\'',
        ]
        for cmd in forbidden_shell_cmds:
            with self.subTest(via="shell", cmd=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), concierge)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "STYLE")
                self.assertIn("[STYLE:", verdict.reason)

    def test_standalone_html_in_factory_tmp_dir_remains_allowed(self) -> None:
        planner = make_policy_context("planner", self.repo)
        tmp_html = planner.tmp_dir / "comparison.html"

        verdict = policy.decide_pre_tool_use(write_tool_event(tmp_html, content="<h1>ok</h1>"), planner)

        self.assertTrue(verdict.allow, verdict.reason)

    def test_non_visual_chat_scratch_operations_do_not_trigger_inline_visual_style_error(self) -> None:
        scratch_dir = os.path.realpath(os.path.expanduser("~/Library/Application Support/orca/chat-scratch/sess-audio"))
        base_worker = make_policy_context("worker", self.repo, worktree_root=self.wt)
        worker = make_policy_context(
            "worker",
            self.repo,
            worktree_root=self.wt,
            scratch_dirs=(scratch_dir, *base_worker.scratch_dirs),
        )
        ok_cases = [
            ("mkdir chat-scratch dir", shell_tool_event(f'mkdir -p "{scratch_dir}"', cwd=self.wt)),
            ("write wav file to own chat-scratch", write_tool_event(Path(scratch_dir) / "sample.wav", content="RIFF")),
            ("python audio helper in chat-scratch", shell_tool_event('python3 -c \'import os; print(os.environ.get("ORCA_CHAT_SCRATCH_DIR", "") + "/a.wav")\'', cwd=self.wt)),
        ]
        for label, ev in ok_cases:
            with self.subTest(ok=label):
                verdict = policy.decide_pre_tool_use(ev, worker)
                self.assertTrue(verdict.allow, verdict.reason)

        for ext in ("report.html", "chart.htm", "diagram.svg"):
            with self.subTest(blocked_visual=ext):
                verdict = policy.decide_pre_tool_use(write_tool_event(Path(scratch_dir) / ext, content="<svg/>"), worker)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "STYLE")


class ReplyStylePolicyTests(unittest.TestCase):
    """Reply style checks enforce the 7 deterministic rules while avoiding code and report-frame false positives."""

    def test_three_standard_reply_frames_and_code_blocks_pass(self) -> None:
        pattern_a = (
            "#742 連携設定画面の2カラム化（PR作成・実画面準備済み）\n\n"
            "- 連携設定画面を2カラム化した\n"
            "- フォントサイズを管理画面基準へ統一した\n"
            "- 自動テスト通過済み\n"
            "- 独立レビュー通過済み（P0/P1 0件）\n"
            "- PR: https://github.com/example/repo/pull/745\n"
            "- 確認画面: http://localhost:3329/admin/integrations\n\n"
            "承認対象: PR #745 の dev マージ"
        )
        pattern_b = (
            "判断対象: 外部ツール連携（#726）での連携IDの登録場所\n\n"
            "### 案A（推奨）: 自社側の連携設定画面に外部IDを登録する\n"
            "既存の他連携と同じ設定画面で管理できるため、運用の手順が揃います。"
            "一方で、初回だけは管理者が外部IDを手動で登録する必要があります。\n\n"
            "### 案B: 外部ツール側に自社店舗IDを登録する\n"
            "外部ツール側だけで設定を完結できます。"
            "一方で、連携の設定箇所が2つの画面に分かれて管理しにくくなります。\n\n"
            "推奨理由: 既存の他連携と同じ設定画面へ統一でき、運用ルールがぶれにくいためです。"
        )
        pattern_c = (
            "### 結論\n"
            "画面表示は `<div>` ではなく既存のカード部品へ統一済みです。\n\n"
            "```html\n"
            "<div class=\"card\">**example**</div>\n"
            "### まとめ\n"
            "どうでしょうか？\n"
            "```\n\n"
            "確認結果は以上です。"
        )

        pattern_d = (
            "調査計画: 残タスク優先度判断マップ\n\n"
            "オープンIssue・PRと直近のMTGやDiscordの未起票事項を突き合わせ、「今すぐ着手できるもの・方針や外部待ち・クローズ候補」に切り分けて優先順を判断できる全体マップを作ります。\n\n"
            "- 対象: オープンIssue 68件、オープンPR 2件、直近のMTG議事録・Discord・decisions（クローズ済みの網羅調査や個別詳細設計は除く）\n"
            "- 判断軸: すぐ自走できるか（着手可否）、Tplusとの約束や運用リスク（期限・影響度）、先行タスクやまとまり（依存関係）の 3 軸で分類する\n"
            "- 出力: 領域・状態別の見取り図と全件一覧を management/work/active/task-map/research.md にまとめ、必要に応じてHTMLマップへ展開する\n\n"
            "承認対象: 上記計画での researcher 起動"
        )

        pyramid_delivery = (
            "店舗写真の一括追加と登録済み写真の再利用（#210）を最新 dev へ統合し、PR #215 の作成と実画面確認の準備が完了しました。\n\n"
            "## 実装したこと\n\n"
            "### 店舗写真の複数枚一括追加画面を新設\n"
            "- パス: /stores/[id]/photos/new\n"
            "- 1回の操作で最大10枚まで選択可能\n"
            "- 送信は1枚ずつ、6.1秒おきに順番に実行\n\n"
            "### 同店の登録済み写真の再利用に対応\n"
            "- 端末からの選択に加え、同店の既登録写真からも選択可能\n"
            "- 他店舗の画像はサーバー側で拒否\n\n"
            "## 確認結果と注意点\n\n"
            "### 自動検証と独立レビュー\n"
            "- 独立レビュー: Go（.factory/work/active/issue-210/review.md）\n"
            "- 静的チェック・単体テスト・統合テスト・ビルド: 全通過\n\n"
            "## 確認先\n\n"
            "- PR: https://github.com/example/repo/pull/215\n\n"
            "承認対象: PR #215 の dev マージとタスククローズ"
        )

        for label, text in (
            ("pattern A", pattern_a),
            ("pattern B", pattern_b),
            ("pattern C with code", pattern_c),
            ("pattern D", pattern_d),
            ("pyramid delivery", pyramid_delivery),
        ):
            with self.subTest(case=label):
                self.assertEqual(policy.check_reply_style(text), [])

    def test_blocks_all_six_reply_style_violations(self) -> None:
        cases = [
            ("bold", "結論は **修正済み** です。", "Markdown 太字"),
            ("inline html div", "画面は <div class='x'>表示</div> です。", "チャット内 HTML"),
            ("inline html table", "<table><tr><td>1</td></tr></table>", "チャット内 HTML"),
            ("orca visual", "図はこちらです。\n::orca-visual{path=/tmp/a.html}", "チャット内 HTML"),
            ("forbidden heading 残った論点", "### 結論\n対応済みです。\n\n### 残った論点\n- なし", "禁止見出し"),
            ("forbidden heading まとめ", "### まとめ\n作業は終わりました。", "禁止見出し"),
            ("forbidden heading 次の一手", "## 次の一手\n進めます。", "禁止見出し"),
            ("forbidden heading おわりに", "### おわりに\n完了です。", "禁止見出し"),
            ("forbidden heading 次のステップ", "### 次のステップ（参考）\n確認します。", "禁止見出し"),
            ("trailing question mark", "実装を終えました。確認しますか？", "末尾が疑問文"),
            ("trailing でしょうか", "この方針で進めてよいでしょうか。", "末尾が疑問文"),
            ("trailing vague prompt", "違和感はありませんか。", "末尾が疑問文"),
            ("trailing 感じるところは", "一番重いと感じるところはどこですか", "末尾が疑問文"),
            (
                "overlong single sentence",
                "- AIO店舗ID入力時の案内追記（未起票）: 最優先の総合集客レポートで12/14週〜翌週初めの見通しを共有済みであり、別店舗の有効なIDを誤登録してもAIO側で検知できないため12/18のDiscordでAzamさんから依頼され川村さんが対応を明言した案件で、案内追記は今すぐ着手でき実店舗での保存〜表示確認は未確認である。",
                "120 文字を超える長い 1 文",
            ),
            (
                "bullet only wall 6 lines",
                "### 確認結果\n- 項目1\n- 項目2\n- 項目3\n- 項目4\n- 項目5\n- 項目6",
                "地の文がなく箇条書き行だけが 6 行",
            ),
            (
                "unnumbered work candidates after selection prompt",
                "どの作業から着手するか選んでください。\n\n- Issue #6 の設計・実装へ進む\n- Issue #3 のクローズ整理を先に済ませる\n- Issue #4 の責務境界を検討する",
                "作業候補・選択肢の一覧が記号箇条書き",
            ),
            (
                "unnumbered choice list under candidate heading",
                "## 次に進める候補\n\n- 未 push コミットの push\n- Issue #6 の実装着手",
                "作業候補・選択肢の一覧が記号箇条書き",
            ),
            (
                "unnumbered choice list with trailing selection prompt",
                "- Issue #6 の設計・実装へ進む\n- Issue #3 を閉じる\n\n着手する番号を指示してください。",
                "作業候補・選択肢の一覧が記号箇条書き",
            ),
            (
                "too many work candidates (4+ items)",
                "## 次に進める作業候補\n\n1. 案1\n2. 案2\n3. 案3\n4. 案4",
                "作業候補・選択肢が 4 件あります",
            ),
            (
                "overlong work candidate item (>60 chars)",
                "1. 今回の変更をローカル main にコミットしたうえで、未 push コミットの push と棚卸し結果の記録とクローズ整理をすべて一気に済ませる\n2. Issue #6 へ進む\n\n着手する番号を指示してください。",
                "60 文字を超える長い項目",
            ),
        ]

        for label, text, expected_snippet in cases:
            with self.subTest(case=label):
                violations = policy.check_reply_style(text)
                self.assertTrue(violations, f"expected violation for {label}")
                self.assertTrue(
                    any(expected_snippet in v for v in violations),
                    f"expected {expected_snippet!r} in {violations!r}",
                )

    def test_short_two_sentence_bullets_and_urls_pass(self) -> None:
        ok_short_two_sentence_bullet = (
            "優先度の高い案件は次の 2 件です。\n\n"
            "- AIO 店舗ID 入力の案内追記（未起票・#726 関連）: 誤登録対策を 12/18 に引受済み。実店舗での表示確認は未完了。\n"
            "- 管理者画面へのボイスメモ質問 3 点表示（未起票）: 12/15 MTG で引受済み。オーナー側に既存実装あり。"
        )
        ok_long_url_and_code = (
            "全 70 件の分類と一次出典は "
            "[research.md](file:///Users/skbox/orca/plusone/management/work/active/task-priority-map/research.md) "
            "と `python3 -m unittest discover -s /Users/skbox/orca/software-factory/tests -v` で確認済みです。"
        )
        ok_five_bullets = "### 項目\n- 項目1\n- 項目2\n- 項目3\n- 項目4\n- 項目5"
        ok_placeholder_tag = "起動コマンドは `factory-git launch` で <task> と <repo> を指定します。"
        ok_quoted_tail_example = "末尾に感想聞き（「違和感はありますか」「どれがいいでしょうか」等）を置かず、平叙文で閉じる。"
        ok_numbered_candidates = (
            "次に着手する作業候補は以下の 3 点です。\n\n"
            "1. Issue #6 の設計・実装へ進む\n"
            "2. Issue #3 のクローズ整理を先に済ませる\n"
            "3. Issue #4 の責務境界を検討する\n\n"
            "着手する番号を指示してください。"
        )
        ok_numbered_heading_candidates = (
            "## 次の候補\n\n"
            "### 1. Issue #6 の設計・実装\n"
            "- reply.md の注入分離\n"
            "- blueprint.yaml の抽出\n\n"
            "### 2. Issue #3 のクローズ整理\n"
            "- 棚卸し結果の記録"
        )

        for label, text in (
            ("short two-sentence bullets", ok_short_two_sentence_bullet),
            ("long url and inline code", ok_long_url_and_code),
            ("five bullets without prose", ok_five_bullets),
            ("angle bracket placeholders", ok_placeholder_tag),
            ("quoted vague prompt example in declarative tail", ok_quoted_tail_example),
            ("numbered work candidates", ok_numbered_candidates),
            ("numbered heading candidates", ok_numbered_heading_candidates),
        ):
            with self.subTest(case=label):
                self.assertEqual(policy.check_reply_style(text), [])


if __name__ == "__main__":
    unittest.main()
