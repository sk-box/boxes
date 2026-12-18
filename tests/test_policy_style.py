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


class ReplyStylePolicyTests(unittest.TestCase):
    """Stop-hook reply style checks enforce the 6 deterministic rules while avoiding code and report-frame false positives."""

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
            "判断対象: 連携IDの登録場所（#726 外部ツール連携）\n\n"
            "- 案A（推奨）: 自社側の連携設定画面に外部IDを登録する（他連携と導線が揃う一方、初回のみ手動登録が要る）\n"
            "- 案B: 外部ツール側に自社店舗IDを登録する（外部側で完結する一方、設定箇所が2画面に分かれる）\n\n"
            "推奨理由: 既存の他連携と同じ設定画面に統一できるため。"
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
            "- 目的: 残タスクを「今すぐ着手・方針や外部待ち・クローズ候補」に切り分け、優先順を決める\n"
            "- 対象: オープンIssue 68件、PR 2件、直近MTG・Discord・decisions（対象外: クローズ済み網羅調査・詳細設計）\n"
            "- 軸: 着手可否、期限・約束、依存関係\n"
            "- 出力: 構造化一覧と優先度マップ（management/work/active/task-map/research.md、必要に応じHTML化）\n\n"
            "承認対象: 上記計画での researcher 起動"
        )

        for label, text in (
            ("pattern A", pattern_a),
            ("pattern B", pattern_b),
            ("pattern C with code", pattern_c),
            ("pattern D", pattern_d),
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
            ("multi sentence bullet", "確認結果です。\n\n- 修正を終えた。テストも通った。", "句点「。」が 2 個以上"),
            (
                "bullet only wall 6 lines",
                "### 確認結果\n- 項目1\n- 項目2\n- 項目3\n- 項目4\n- 項目5\n- 項目6",
                "地の文がなく箇条書き行だけが 6 行",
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

    def test_bullet_exceptions_for_quotes_inline_code_and_short_lists(self) -> None:
        ok_quoted_bullet = (
            "確認結果です。\n\n"
            "- ログに「対応済み。次へ進む。」と記録されていた。\n"
            "- 戻り値は `a。b。c` をそのまま返している。"
        )
        ok_five_bullets = "### 項目\n- 項目1\n- 項目2\n- 項目3\n- 項目4\n- 項目5"
        ok_placeholder_tag = "起動コマンドは `factory-git launch` で <task> と <repo> を指定します。"
        ok_quoted_tail_example = "末尾に感想聞き（「違和感はありますか」「どれがいいでしょうか」等）を置かず、平叙文で閉じる。"

        for label, text in (
            ("quoted periods in bullet", ok_quoted_bullet),
            ("five bullets without prose", ok_five_bullets),
            ("angle bracket placeholders", ok_placeholder_tag),
            ("quoted vague prompt example in declarative tail", ok_quoted_tail_example),
        ):
            with self.subTest(case=label):
                self.assertEqual(policy.check_reply_style(text), [])

    def test_pattern_d_blocks_bloated_research_plan_and_avoids_pr_approval_false_positive(self) -> None:
        bloated_plan = (
            "全残タスクを優先度判断できる地図にまとめるため、以下の調査計画で`researcher`を起動する。\n\n"
            "### 決めること（Why）\n"
            "残タスクの全体像を整理する。\n\n"
            "### 対象と対象外\n"
            "- 対象: オープンIssue全68件\n"
            "- 対象外: 詳細設計\n\n"
            "承認対象: 上記の調査計画での`researcher`起動"
        )
        nested_plan = (
            "調査計画: 残タスク整理\n\n"
            "- 目的: 優先順を決める\n"
            "- 対象: オープンIssue 68件\n"
            "  - 補足: PR 2件も含む\n"
            "- 軸: 着手可否、期限\n"
            "- 出力: research.md\n\n"
            "承認対象: 上記計画での researcher 起動"
        )
        missing_key_plan = (
            "調査計画: 残タスク整理\n\n"
            "- 目的: 優先順を決める\n"
            "- 対象: オープンIssue 68件\n"
            "- 出力: research.md\n\n"
            "承認対象: 上記計画での researcher 起動"
        )
        pr_merge_with_research_word = (
            "#800 調査ツールの出力修正（PR作成済み）\n\n"
            "- 出力整形を修正した\n"
            "- PR: https://github.com/example/repo/pull/801\n\n"
            "承認対象: 調査ツール PR #801 の dev マージ"
        )

        for label, text, expected in (
            ("bloated headings and prose", bloated_plan, "パターン D"),
            ("nested bullet", nested_plan, "入れ子箇条書き"),
            ("missing key", missing_key_plan, "必須項目不足（軸）"),
        ):
            with self.subTest(case=label):
                violations = policy.check_reply_style(text)
                self.assertTrue(any(expected in v for v in violations), f"expected {expected!r} in {violations!r}")

        self.assertEqual(policy.check_reply_style(pr_merge_with_research_word), [])


if __name__ == "__main__":
    unittest.main()
