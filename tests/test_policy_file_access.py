#!/usr/bin/env python3
"""Executable specifications for file read/write RBAC, work documents, and designer isolation."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    ROOT,
    clean_factory_env,
    cleanup_factory_tmp,
    init_factory_repo,
    init_git_repo,
    make_policy_context,
    make_temp_repo_root,
    read_tool_event,
    write_tool_event,
)

from factory import policy, tasks


class _SharedPolicyRepoMixin(unittest.TestCase):
    """Provides a read-only factory repository with two isolated worktrees for policy checks."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp, cls.base, repo_path = make_temp_repo_root()
        cls.repo = init_factory_repo(
            repo_path,
            files={
                ".gitignore": "records/\n",
                "app.py": "def add(a, b):\n    return a + b\n",
                "docs/guides/github-guide.md": "# guide\n",
                ".agents/skills/demo/SKILL.md": "# skill\n",
            },
        )
        with clean_factory_env():
            t1 = tasks.start_task(cls.repo, task_id="T-1", title="Primary Task")
            t2 = tasks.start_task(cls.repo, task_id="T-2", title="Other Task")
        cls.wt1 = Path(t1["worktreePath"]).resolve()
        cls.wt2 = Path(t2["worktreePath"]).resolve()

        # Non-factory sibling repo and untracked directories for boundary checks
        cls.non_factory_repo = init_git_repo(cls.base / "records-repo", files={"customers.txt": "acme\n"})
        (cls.repo / ".factory" / "work").mkdir(parents=True, exist_ok=True)
        (cls.repo / ".factory" / "work" / "handoff.md").write_text("# handoff\n", encoding="utf-8")
        (cls.repo / ".factory" / "project-rule.md").write_text("# rule\n", encoding="utf-8")
        (cls.wt1 / ".factory" / "design").mkdir(parents=True, exist_ok=True)
        (cls.wt1 / ".factory" / "design" / "design.html").write_text("<h1>design</h1>\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cleanup_factory_tmp(cls.repo)
        cls._tmp.cleanup()


class ConciergeFilePolicyTests(_SharedPolicyRepoMixin):
    """Concierge keeps its context clean and delegates product source changes to workers."""

    def test_concierge_cannot_edit_product_source_or_engine_files(self) -> None:
        ctx = make_policy_context("concierge", self.repo)
        forbidden_targets = [
            ("tracked source in main repo", self.repo / "app.py"),
            ("new untracked source in main repo", self.repo / "new_module.py"),
            ("tracked source in task worktree", self.wt1 / "app.py"),
            ("software-factory engine file", ROOT / "roles" / "concierge.md"),
        ]

        for label, target in forbidden_targets:
            with self.subTest(target=label):
                verdict = policy.decide_pre_tool_use(write_tool_event(target, tool="edit_file"), ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "RBAC")

    def test_concierge_can_edit_gitignored_external_and_non_factory_files(self) -> None:
        ctx = make_policy_context("concierge", self.repo)
        allowed_targets = [
            ("gitignored file in factory repo", self.repo / "records" / "sent-log.txt"),
            ("file in separate non-factory git repo", self.non_factory_repo / "customers.txt"),
            ("file outside any git repository", self.base / "shared-skill" / "SKILL.md"),
        ]

        for label, target in allowed_targets:
            with self.subTest(target=label):
                verdict = policy.decide_pre_tool_use(write_tool_event(target), ctx)
                self.assertTrue(verdict.allow, verdict.reason)

    def test_concierge_cannot_read_tracked_product_source_directly(self) -> None:
        ctx = make_policy_context("concierge", self.repo)
        source_paths = [
            ("main repo source", self.repo / "app.py"),
            ("worktree source", self.wt1 / "app.py"),
        ]

        for label, target in source_paths:
            with self.subTest(target=label):
                verdict = policy.decide_pre_tool_use(read_tool_event(target), ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "CONTEXT-GUARD")
                self.assertIn("[CONTEXT-GUARD:concierge]", verdict.reason)
                self.assertIn("--role researcher|planner|architect|reviewer", verdict.reason)

    def test_concierge_can_read_working_docs_markdown_guides_engine_roles_and_design_artifacts(self) -> None:
        ctx = make_policy_context("concierge", self.repo)
        readable_paths = [
            ("work directory file", self.repo / ".factory" / "work" / "handoff.md"),
            ("repo project rule", self.repo / ".factory" / "project-rule.md"),
            ("tracked markdown guide", self.repo / "docs" / "guides" / "github-guide.md"),
            ("tracked skill markdown", self.repo / ".agents" / "skills" / "demo" / "SKILL.md"),
            ("engine role definition", ROOT / "roles" / "concierge.md"),
            ("worktree design artifact", self.wt1 / ".factory" / "design" / "design.html"),
        ]

        for label, target in readable_paths:
            with self.subTest(target=label):
                verdict = policy.decide_pre_tool_use(read_tool_event(target), ctx)
                self.assertTrue(verdict.allow, verdict.reason)

    def test_specialist_and_worker_roles_can_read_product_source_freely(self) -> None:
        cases = [
            ("researcher reads main repo", make_policy_context("researcher", self.repo), self.repo / "app.py"),
            ("architect reads main repo", make_policy_context("architect", self.repo), self.repo / "app.py"),
            ("worker reads worktree", make_policy_context("worker", self.repo, worktree_root=self.wt1), self.wt1 / "app.py"),
        ]

        for label, ctx, target in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(read_tool_event(target), ctx)
                self.assertTrue(verdict.allow, verdict.reason)


class WorkDocumentBoundaryTests(_SharedPolicyRepoMixin):
    """Working documents follow a strict per-role schema under `docs_dir`, including custom `workDir`."""

    def test_handoff_md_is_retired_for_every_role(self) -> None:
        custom_work = (self.repo / "notes" / "work").resolve()
        role_contexts = [
            ("concierge", make_policy_context("concierge", self.repo, docs_dir=custom_work)),
            ("researcher", make_policy_context("researcher", self.repo, docs_dir=custom_work)),
            ("planner", make_policy_context("planner", self.repo, docs_dir=custom_work)),
            ("architect", make_policy_context("architect", self.repo, docs_dir=custom_work)),
            ("reviewer", make_policy_context("reviewer", self.repo, docs_dir=custom_work)),
            ("worker", make_policy_context("worker", self.repo, worktree_root=self.wt1, docs_dir=custom_work)),
            ("task-lead", make_policy_context("task-lead", self.repo, docs_dir=custom_work)),
        ]

        for role, ctx in role_contexts:
            for target in (custom_work / "handoff.md", self.repo / ".factory" / "handoff.md"):
                with self.subTest(role=role, target=target.name):
                    verdict = policy.decide_pre_tool_use(write_tool_event(target), ctx)
                    self.assertFalse(verdict.allow)
                    self.assertEqual(verdict.code, "RBAC")

    def test_project_rule_md_is_owned_exclusively_by_concierge(self) -> None:
        rule_path = self.repo / ".factory" / "project-rule.md"

        concierge_verdict = policy.decide_pre_tool_use(
            write_tool_event(rule_path),
            make_policy_context("concierge", self.repo),
        )
        self.assertTrue(concierge_verdict.allow, concierge_verdict.reason)

        for role, wt in (
            ("researcher", self.repo),
            ("planner", self.repo),
            ("architect", self.repo),
            ("reviewer", self.repo),
            ("designer", self.wt1),
            ("worker", self.wt1),
            ("task-lead", self.repo),
        ):
            with self.subTest(role=role):
                ctx = make_policy_context(role, self.repo, worktree_root=wt)
                verdict = policy.decide_pre_tool_use(write_tool_event(rule_path), ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "RBAC")

    def test_handover_md_is_owned_exclusively_by_concierge(self) -> None:
        handover_path = self.repo / ".factory" / "handover.md"

        concierge_ctx = make_policy_context("concierge", self.repo)
        self.assertTrue(policy.decide_pre_tool_use(write_tool_event(handover_path), concierge_ctx).allow)
        self.assertTrue(policy.decide_pre_tool_use(read_tool_event(handover_path), concierge_ctx).allow)

        for role, wt in (
            ("researcher", self.repo),
            ("planner", self.repo),
            ("architect", self.repo),
            ("reviewer", self.repo),
            ("designer", self.wt1),
            ("worker", self.wt1),
            ("task-lead", self.repo),
        ):
            with self.subTest(role=role):
                ctx = make_policy_context(role, self.repo, worktree_root=wt)
                verdict = policy.decide_pre_tool_use(write_tool_event(handover_path), ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "RBAC")

    def test_concierge_document_schema_with_custom_work_dir(self) -> None:
        custom_work = (self.repo / "notes" / "work").resolve()
        ctx = make_policy_context("concierge", self.repo, docs_dir=custom_work)
        cases = [
            ("decisions markdown allowed", custom_work / "decisions" / "auth.md", True),
            ("decisions living goal html allowed", custom_work / "decisions" / "kakeibo.html", True),
            ("decisions hidden html denied", custom_work / "decisions" / ".draft.html", False),
            ("decisions txt denied", custom_work / "decisions" / "auth.txt", False),
            ("decisions nested html denied", custom_work / "decisions" / "sub" / "kakeibo.html", False),
            ("active research.md allowed", custom_work / "active" / "T-1" / "research.md", True),
            ("active review.md allowed", custom_work / "active" / "T-1" / "review.md", True),
            ("active draft.md allowed", custom_work / "active" / "T-1" / "draft.md", True),
            ("active report.md allowed", custom_work / "active" / "T-1" / "report.md", True),
            ("tmp_dir file allowed", ctx.tmp_dir / "git-finish.md", True),
            ("active spec.md denied", custom_work / "active" / "T-1" / "spec.md", False),
            ("active spec.html denied", custom_work / "active" / "T-1" / "spec.html", False),
            ("active design.html denied", custom_work / "active" / "T-1" / "design.html", False),
            ("unscoped task folder denied", custom_work / "T-1" / "report.md", False),
            ("active random.html denied", custom_work / "active" / "T-1" / "random.html", False),
            ("root random.json denied", custom_work / "random.json", False),
            (".factory state file denied", self.repo / ".factory" / "tasks.json", False),
        ]

        for label, target, expected_allow in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(write_tool_event(target), ctx)
                self.assertEqual(verdict.allow, expected_allow, f"{label}: {verdict.reason}")

    def test_specialist_and_worker_working_document_permissions_matrix(self) -> None:
        work = (self.repo / "notes" / "work").resolve()
        matrix = [
            ("researcher", self.repo, work / "active" / "T-1" / "research.md", True),
            ("researcher", self.repo, work / "decisions" / "arch.md", False),
            ("researcher", self.repo, work / "decisions" / "goal.html", False),
            ("researcher", self.repo, work / "active" / "T-1" / "draft.md", False),
            ("researcher", self.repo, work / "active" / "T-1" / "report.md", False),
            ("researcher", self.repo, work / "active" / "T-1" / "review.md", False),
            ("planner", self.repo, work / "decisions" / "arch.md", True),
            ("planner", self.repo, work / "decisions" / "goal.html", True),
            ("planner", self.repo, work / "active" / "T-1" / "draft.md", True),
            ("planner", self.repo, work / "active" / "T-1" / "report.md", True),
            ("planner", self.repo, work / "active" / "T-1" / "research.md", False),
            ("planner", self.repo, work / "active" / "T-1" / "review.md", False),
            ("architect", self.repo, work / "active" / "T-1" / "report.md", True),
            ("architect", self.repo, work / "active" / "T-1" / "draft.md", True),
            ("architect", self.repo, work / "decisions" / "arch.md", False),
            ("architect", self.repo, work / "decisions" / "goal.html", False),
            ("architect", self.repo, work / "active" / "T-1" / "research.md", False),
            ("architect", self.repo, work / "active" / "T-1" / "review.md", False),
            ("reviewer", self.repo, work / "active" / "T-1" / "review.md", True),
            ("reviewer", self.repo, work / "active" / "T-1" / "report.md", True),
            ("reviewer", self.repo, work / "decisions" / "arch.md", False),
            ("reviewer", self.repo, work / "decisions" / "goal.html", False),
            ("reviewer", self.repo, work / "active" / "T-1" / "research.md", False),
            ("reviewer", self.repo, work / "active" / "T-1" / "draft.md", False),
            ("worker", self.wt1, work / "active" / "T-1" / "report.md", True),
            ("worker", self.wt1, work / "decisions" / "arch.md", False),
            ("worker", self.wt1, work / "decisions" / "goal.html", False),
            ("worker", self.wt1, work / "active" / "T-1" / "research.md", False),
            ("worker", self.wt1, work / "active" / "T-1" / "review.md", False),
            ("worker", self.wt1, work / "active" / "T-1" / "spec.html", False),
            ("worker", self.wt1, work / "active" / "T-1" / "probe.json", False),
            ("task-lead", self.repo, work / "active" / "T-1" / "draft.md", True),
            ("task-lead", self.repo, work / "active" / "T-1" / "report.md", True),
            ("task-lead", self.repo, work / "decisions" / "arch.md", False),
            ("task-lead", self.repo, work / "decisions" / "goal.html", False),
            ("task-lead", self.repo, work / "active" / "T-1" / "research.md", False),
            ("task-lead", self.repo, work / "active" / "T-1" / "review.md", False),
        ]

        for role, wt, target, expected_allow in matrix:
            with self.subTest(role=role, path=str(target.relative_to(work))):
                ctx = make_policy_context(role, self.repo, worktree_root=wt, docs_dir=work)
                verdict = policy.decide_pre_tool_use(write_tool_event(target), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)

    def test_task_lead_cannot_read_or_edit_product_source_or_project_rule(self) -> None:
        ctx = make_policy_context("task-lead", self.repo)
        read_src = policy.decide_pre_tool_use(read_tool_event(self.repo / "app.py"), ctx)
        self.assertFalse(read_src.allow)
        self.assertEqual(read_src.code, "CONTEXT-GUARD")

        read_md = policy.decide_pre_tool_use(read_tool_event(self.repo / "README.md"), ctx)
        self.assertTrue(read_md.allow)

        edit_src = policy.decide_pre_tool_use(write_tool_event(self.repo / "app.py"), ctx)
        self.assertFalse(edit_src.allow)
        self.assertEqual(edit_src.code, "RBAC")

        edit_rule = policy.decide_pre_tool_use(write_tool_event(self.repo / ".factory" / "project-rule.md"), ctx)
        self.assertFalse(edit_rule.allow)
        self.assertEqual(edit_rule.code, "RBAC")

    def test_worker_is_confined_to_assigned_worktree_and_scratch_areas(self) -> None:
        artifact_dir = self.base / "brain" / "conv-1"
        artifact_dir.mkdir(parents=True, exist_ok=True)
        claude_scratch = Path(os.path.realpath(f"/tmp/claude-{os.getuid()}")) / "proj" / "session" / "scratchpad" / "note.md"
        base_ctx = make_policy_context("worker", self.repo, worktree_root=self.wt1)
        ctx = make_policy_context(
            "worker",
            self.repo,
            worktree_root=self.wt1,
            scratch_dirs=(str(artifact_dir.resolve()), *base_ctx.scratch_dirs),
        )

        cases = [
            ("source inside assigned worktree", self.wt1 / "app.py", True),
            ("artifact directory file", artifact_dir / "review-report.md", True),
            ("Claude scratchpad file", claude_scratch, True),
            ("factory tmp directory file", ctx.tmp_dir / "probe.json", True),
            ("source in main repo outside worktree", self.repo / "app.py", False),
            ("worktree .factory state directory", self.wt1 / ".factory" / "report.md", False),
            ("protected harness wiring file", self.wt1 / ".claude" / "settings.local.json", False),
        ]

        for label, target, expected_allow in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(write_tool_event(target), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)


class DesignerIsolationTests(_SharedPolicyRepoMixin):
    """Designer artifacts stay isolated to `.factory/design/` inside the assigned worktree."""

    def test_designer_can_write_only_design_html_and_design_md_in_assigned_worktree(self) -> None:
        ctx = make_policy_context("designer", self.repo, worktree_root=self.wt1, allowed_root=self.wt1)
        cases = [
            ("design.html allowed", self.wt1 / ".factory" / "design" / "design.html", True),
            ("design.md allowed", self.wt1 / ".factory" / "design" / "design.md", True),
            ("wireframe.html denied", self.wt1 / ".factory" / "design" / "wireframe.html", False),
            ("design-brief.md denied", self.wt1 / ".factory" / "design" / "design-brief.md", False),
            ("extra.js denied", self.wt1 / ".factory" / "design" / "extra.js", False),
            ("another worktree design dir denied", self.wt2 / ".factory" / "design" / "design.html", False),
            ("main repo design dir denied", self.repo / ".factory" / "design" / "design.html", False),
            ("shared docs_dir report denied", self.repo / ".factory" / "work" / "active" / "T-1" / "report.md", False),
            ("project-rule.md denied", self.repo / ".factory" / "project-rule.md", False),
            ("product source in worktree denied", self.wt1 / "app.py", False),
        ]

        for label, target, expected_allow in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(write_tool_event(target), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)

    def test_other_roles_cannot_write_into_worktree_design_directory(self) -> None:
        design_html = self.wt1 / ".factory" / "design" / "design.html"

        for role in ("researcher", "architect", "worker"):
            with self.subTest(role=role):
                ctx = make_policy_context(role, self.repo, worktree_root=self.wt1)
                verdict = policy.decide_pre_tool_use(write_tool_event(design_html), ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "RBAC")

    def test_researcher_cannot_edit_product_source_but_can_write_tmp_dir(self) -> None:
        ctx = make_policy_context("researcher", self.repo, worktree_root=self.wt1)
        src_verdict = policy.decide_pre_tool_use(write_tool_event(self.wt1 / "app.py"), ctx)
        self.assertFalse(src_verdict.allow)
        self.assertEqual(src_verdict.code, "RBAC")

        tmp_verdict = policy.decide_pre_tool_use(write_tool_event(ctx.tmp_dir / "research-notes.md"), ctx)
        self.assertTrue(tmp_verdict.allow, tmp_verdict.reason)

    def test_preview_env_in_isolated_worktree_cannot_be_written_by_concierge_or_workers(self) -> None:
        preview_env = self.wt1 / ".factory" / "preview.env"
        # Concierge operating from main repo must not edit an isolated worktree's `.factory/preview.env`
        concierge_ctx = make_policy_context("concierge", self.repo, worktree_root=self.repo, cwd=self.repo)
        c_verdict = policy.decide_pre_tool_use(write_tool_event(preview_env), concierge_ctx)
        self.assertFalse(c_verdict.allow)
        self.assertEqual(c_verdict.code, "RBAC")

        # Worker whose cwd is main repo (or another worktree) while assigned to wt1 must still be blocked from `.factory/preview.env`
        worker_main_cwd = make_policy_context("worker", self.repo, worktree_root=self.repo, allowed_root=self.wt1, cwd=self.repo)
        w1_verdict = policy.decide_pre_tool_use(write_tool_event(preview_env), worker_main_cwd)
        self.assertFalse(w1_verdict.allow)
        self.assertEqual(w1_verdict.code, "RBAC")

        worker_other_wt = make_policy_context("worker", self.repo, worktree_root=self.wt2, allowed_root=self.wt2, cwd=self.wt2)
        w2_verdict = policy.decide_pre_tool_use(write_tool_event(preview_env), worker_other_wt)
        self.assertFalse(w2_verdict.allow)
        self.assertEqual(w2_verdict.code, "RBAC")

    def test_role_scoped_active_doc_prefixes_disposable_tmp_and_root_relative_protected_paths(self) -> None:
        work = (self.repo / "notes" / "work").resolve()
        cases = [
            ("planner breakdown.md allowed", "planner", self.repo, work / "active" / "mvp" / "breakdown.md", True),
            ("researcher breakdown.md denied", "researcher", self.repo, work / "active" / "mvp" / "breakdown.md", False),
            ("researcher research-highlight.md allowed", "researcher", self.repo, work / "active" / "mvp" / "research-highlight.md", True),
            ("planner research-highlight.md denied", "planner", self.repo, work / "active" / "mvp" / "research-highlight.md", False),
            ("reviewer review-ui.md allowed", "reviewer", self.repo, work / "active" / "mvp" / "review-ui.md", True),
            ("worker review-ui.md denied", "worker", self.wt1, work / "active" / "mvp" / "review-ui.md", False),
            ("worker fixture factory.json in subdir allowed", "worker", self.wt1, self.wt1 / "tests" / "fixtures" / "factory.json", True),
            ("worker root factory.json denied", "worker", self.wt1, self.wt1 / "factory.json", False),
            ("worker non-repo /tmp/factory sibling log allowed", "worker", self.wt1, Path("/tmp/factory/other-sibling-dev.log"), True),
            ("researcher non-repo /tmp log allowed", "researcher", self.repo, Path("/tmp/boxes-probe-check.log"), True),
        ]
        for label, role, wt, target, expected_allow in cases:
            with self.subTest(case=label):
                ctx = make_policy_context(role, self.repo, worktree_root=wt, docs_dir=work)
                verdict = policy.decide_pre_tool_use(write_tool_event(target), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)


if __name__ == "__main__":
    unittest.main()
