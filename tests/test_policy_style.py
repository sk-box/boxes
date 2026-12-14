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

    def test_gh_pr_and_issue_bodies_block_markdown_bold_even_for_git_operator(self) -> None:
        git_op = make_policy_context("git-operator", self.repo)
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
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), git_op)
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


if __name__ == "__main__":
    unittest.main()
