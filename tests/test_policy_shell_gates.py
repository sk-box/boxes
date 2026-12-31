#!/usr/bin/env python3
"""Executable specifications for shell safety, git/gh gates, redirections, and orchestration gates."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    FGIT_BIN,
    clean_factory_env,
    cleanup_factory_tmp,
    init_factory_repo,
    make_policy_context,
    make_temp_repo_root,
    run_git,
    shell_tool_event,
    subagent_tool_event,
)

from factory import policy, tasks


class _SharedShellRepoMixin(unittest.TestCase):
    """Provides a read-only factory repository and worktree for shell policy specifications."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp, cls.base, repo_path = make_temp_repo_root()
        cls.repo = init_factory_repo(repo_path, protected_branches=["main"])
        with clean_factory_env():
            t = tasks.start_task(cls.repo, task_id="T-SH", title="Shell Gates")
        cls.wt = Path(t["worktreePath"]).resolve()

    @classmethod
    def tearDownClass(cls) -> None:
        cleanup_factory_tmp(cls.repo)
        cls._tmp.cleanup()


class DestructiveCommandSafetyTests(_SharedShellRepoMixin):
    """Destructive filesystem and git commands are blocked across all roles, including undeclared sessions."""

    def test_destructive_rm_targets_are_blocked_while_safe_tmp_cleanup_is_allowed(self) -> None:
        ctx = make_policy_context("concierge", self.repo)
        cases = [
            ("rm -rf /tmp/vt_bench", True),
            ('python3 -c "if x > 0: print(x)"', True),
            ("rm -rf /", False),
            ("rm -rf ~/", False),
        ]

        for cmd, expected_allow in cases:
            with self.subTest(cmd=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)

    def test_destructive_git_and_protected_branch_pushes_are_blocked_across_roles(self) -> None:
        blocked_commands = [
            f"git -C {self.repo} reset --hard HEAD",
            f"git -C {self.repo} push --force origin feat",
            "git push --force origin main",
            f"git -C {self.repo} clean -fdx",
            "git push",
            "git push origin main",
            "git push origin HEAD:refs/heads/main",
            "git push origin +main",
        ]

        for role in ("concierge", "task-lead", None):
            ctx = make_policy_context(role, self.repo, protected_branches=("main",), cwd=self.repo)
            for cmd in blocked_commands:
                with self.subTest(role=role, cmd=cmd):
                    verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), ctx)
                    self.assertFalse(verdict.allow)
                    self.assertEqual(verdict.code, "SAFETY")

    def test_heredoc_body_mentioning_git_reset_hard_is_not_blocked(self) -> None:
        ctx = make_policy_context("concierge", self.repo, protected_branches=("main",), cwd=self.repo)
        cmd = f"cat <<'EOF' > {ctx.tmp_dir}/note.md\nDo not run git reset --hard\nEOF"

        verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), ctx)

        self.assertTrue(verdict.allow, verdict.reason)


class GitAndGitHubGateTests(_SharedShellRepoMixin):
    """Raw git writes are blocked for all declared roles; GitHub writes belong to `concierge`; read-only queries stay open."""

    def test_readonly_git_commands_are_allowed_for_non_git_roles(self) -> None:
        cases = [
            ("worker", self.wt, "git status && git diff"),
            ("worker", self.wt, "git check-ignore -v app.py"),
            ("planner", self.repo, "git ls-remote origin dev"),
            (
                "concierge",
                self.repo,
                "git worktree list && git ls-tree -r HEAD && git branch --show-current && git merge-base main HEAD",
            ),
        ]

        for role, cwd, cmd in cases:
            with self.subTest(role=role, cmd=cmd):
                ctx = make_policy_context(role, self.repo, worktree_root=cwd, cwd=cwd)
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=cwd), ctx)
                self.assertTrue(verdict.allow, verdict.reason)

    def test_git_branch_allows_readonly_query_flags_and_blocks_mutations(self) -> None:
        concierge = make_policy_context("concierge", self.repo)
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt)

        readonly_cmds = [
            "git branch -a --sort=-committerdate",
            "git branch --contains 065ead40",
            "git branch --merged main",
            "git branch --list 'feat/*'",
        ]
        for cmd in readonly_cmds:
            with self.subTest(allowed=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), concierge)
                self.assertTrue(verdict.allow, verdict.reason)

        mutating_cases = [
            (concierge, "git branch new-feat"),
            (concierge, "git branch -d old-feat"),
            (concierge, "git branch --contains 065ead40 extra-arg"),
            (worker, "git branch new-branch"),
        ]
        for ctx, cmd in mutating_cases:
            with self.subTest(denied=cmd, role=ctx.role):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=ctx.cwd), ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "GIT-GATE")

    def test_git_remote_allows_readonly_inspection_and_blocks_mutations(self) -> None:
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt)

        for cmd in (
            "git remote",
            "git remote -v",
            "git remote --verbose",
            "git remote get-url origin",
            "git remote get-url --all origin",
            "git remote show -n origin",
        ):
            with self.subTest(allowed=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), worker)
                self.assertTrue(verdict.allow, verdict.reason)

        for cmd in (
            "git remote add upstream https://example.com/repo.git",
            "git remote set-url origin https://example.com/repo.git",
            "git remote remove origin",
            "git remote -v add upstream https://example.com/repo.git",
            "git remote prune origin",
        ):
            with self.subTest(denied=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), worker)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "GIT-GATE")

    def test_raw_git_writes_are_blocked_for_all_declared_roles_and_gh_writes_belong_to_concierge(self) -> None:
        gh_write_commands = [
            'gh issue create --title "Backend: add endpoint" --body-file /tmp/factory/b.md',
            'gh issue edit 123 --body-file /tmp/factory/b.md',
            'gh issue comment 123 --body "updated"',
            "gh issue close 123",
            "gh pr merge 42 --squash",
        ]
        raw_git_writes = [
            "git commit -m ok",
            "git checkout -b rogue",
            "git push origin feat-x",
            "git rebase main",
        ]

        concierge = make_policy_context("concierge", self.repo)
        for cmd in gh_write_commands:
            with self.subTest(role="concierge", gh_cmd=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), concierge)
                self.assertTrue(verdict.allow, verdict.reason)
        for cmd in raw_git_writes:
            with self.subTest(role="concierge", raw_git=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), concierge)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "GIT-GATE")

        for role, wt in (
            ("task-lead", self.repo),
            ("planner", self.repo),
            ("architect", self.repo),
            ("reviewer", self.repo),
            ("designer", self.wt),
        ):
            ctx = make_policy_context(role, self.repo, worktree_root=wt)
            for cmd in gh_write_commands + raw_git_writes + ['gh pr create --title "x" --body "y"']:
                with self.subTest(role=role, cmd=cmd):
                    verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=wt), ctx)
                    self.assertFalse(verdict.allow)
                    self.assertEqual(verdict.code, "GIT-GATE")

        # Worker stays blocked on gh writes, branch switching, remote push, and main-checkout git writes
        worker_ctx = make_policy_context("worker", self.repo, worktree_root=self.wt)
        for cmd in gh_write_commands + [
            "git checkout -b rogue",
            "git checkout main",
            "git switch main",
            "git push origin feat-x",
            f"git -C {self.repo} commit -m rogue",
            'gh pr create --title "x" --body "y"',
        ]:
            with self.subTest(role="worker", cmd=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), worker_ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "GIT-GATE")

        # Chained command ending in `git push` is also blocked for worker
        chained = policy.decide_pre_tool_use(shell_tool_event("pytest && git push origin HEAD", cwd=self.wt), worker_ctx)
        self.assertFalse(chained.allow)
        self.assertEqual(chained.code, "GIT-GATE")

    def test_worker_local_git_allowed_only_in_isolated_feature_worktree_with_strict_invariants(self) -> None:
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt, protected_branches=("release",))

        allowed_local_cmds = [
            "git fetch origin",
            "git fetch origin main",
            "git merge origin/main",
            "git merge --abort",
            "git rebase origin/main",
            "git rebase --continue",
            "git rebase --abort",
            "git rebase --onto origin/main HEAD~1",
            "git add app.py",
            "git add -A",
            'git commit -m "resolve conflict"',
            "git commit --no-edit",
            "git restore app.py",
            "git checkout -- app.py",
            "git checkout --theirs app.py",
            "git cherry-pick abc123",
            "git stash",
            "git reset HEAD app.py",
        ]
        for cmd in allowed_local_cmds:
            with self.subTest(allowed=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), worker)
                self.assertTrue(verdict.allow, verdict.reason)

        # Strict boundary invariants remain blocked even for worker
        blocked_cmds = [
            ("push", "git push origin HEAD", "GIT-GATE"),
            ("branch switch checkout", "git checkout main", "GIT-GATE"),
            ("branch create checkout", "git checkout -b other", "GIT-GATE"),
            ("switch", "git switch main", "GIT-GATE"),
            ("rebase branch switch arg", "git rebase origin/main main", "GIT-GATE"),
            ("rebase onto branch switch arg", "git rebase --onto origin/main HEAD~1 main", "GIT-GATE"),
            ("fetch local branch refspec", "git fetch origin main:main", "GIT-GATE"),
            ("add force ignored", "git add -f .factory/tasks.json", "GIT-GATE"),
            ("main checkout via -C", f"git -C {self.repo} commit -m bad", "GIT-GATE"),
            ("main checkout via cd", f"cd {self.repo} && git commit -m bad", "GIT-GATE"),
            ("GIT_DIR override", f"GIT_DIR={self.repo}/.git git commit -m bad", "GIT-GATE"),
            ("--git-dir override", f"git --git-dir={self.repo}/.git commit -m bad", "GIT-GATE"),
            ("worktree add", "git worktree add ../tmp-wt main", "GIT-GATE"),
            ("destructive reset --hard", "git reset --hard HEAD~1", "SAFETY"),
            ("destructive clean -fd", "git clean -fd", "SAFETY"),
            ("destructive branch -D", "git branch -D factory/T-SH", "SAFETY"),
        ]
        for label, cmd, expected_code in blocked_cmds:
            with self.subTest(blocked=label):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), worker)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, expected_code, verdict.reason)

        # Non-isolated worker (allowed_root == main_repo) is blocked from all raw git writes
        main_worker = make_policy_context("worker", self.repo, worktree_root=self.repo, allowed_root=self.repo)
        verdict_main = policy.decide_pre_tool_use(shell_tool_event('git commit -m "no"', cwd=self.repo), main_worker)
        self.assertFalse(verdict_main.allow)
        self.assertEqual(verdict_main.code, "GIT-GATE")

        # Worker whose active branch is defaultBranch is also blocked
        cur_branch = run_git(["branch", "--show-current"], self.wt).stdout.strip()
        same_as_default = make_policy_context(
            "worker", self.repo, worktree_root=self.wt, default_branch=cur_branch
        )
        verdict_def = policy.decide_pre_tool_use(shell_tool_event('git commit -m "no"', cwd=self.wt), same_as_default)
        self.assertFalse(verdict_def.allow)
        self.assertEqual(verdict_def.code, "GIT-GATE")

    def test_readonly_gh_subcommands_are_allowed_and_write_subcommands_are_denied_for_non_concierge(self) -> None:
        task_lead = make_policy_context("task-lead", self.repo)

        for cmd in ("gh label list", "gh run list --limit 5", "gh release view v1", "gh search issues foo"):
            with self.subTest(allowed=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), task_lead)
                self.assertTrue(verdict.allow, verdict.reason)

        denied = policy.decide_pre_tool_use(shell_tool_event("gh label create foo", cwd=self.repo), task_lead)
        self.assertFalse(denied.allow)
        self.assertEqual(denied.code, "GIT-GATE")
        self.assertIn("[GIT-GATE:task-lead]", denied.reason)

    def test_gh_api_allows_get_and_head_and_blocks_mutating_or_graphql_calls(self) -> None:
        reviewer = make_policy_context("reviewer", self.repo)

        readonly_api_calls = [
            "gh api repos/org/repo/pulls/1/comments",
            "gh api repos/org/repo/issues/1/comments --paginate --jq '.[].body'",
            "gh api -X GET search/issues -f q='repo:org/repo is:open'",
            "gh api --method=HEAD repos/org/repo",
            "gh api -H 'Accept: application/vnd.github.v3.raw+json' repos/org/repo/contents/README.md",
        ]
        for cmd in readonly_api_calls:
            with self.subTest(allowed=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), reviewer)
                self.assertTrue(verdict.allow, verdict.reason)

        mutating_api_calls = [
            "gh api repos/org/repo/issues/1/comments -f body='hi'",
            "gh api repos/org/repo/issues/1/comments -F body='hi'",
            "gh api -X POST repos/org/repo/issues",
            "gh api --method=DELETE repos/org/repo/issues/comments/1",
            "gh api -X PATCH repos/org/repo/pulls/1 -f title='x'",
            "gh api repos/org/repo/rulesets --input body.json",
            "gh api -X GET repos/org/repo/rulesets --input body.json",
            "gh api graphql -f query='query { viewer { login } }'",
            "gh api -X GET graphql",
            "gh api",
        ]
        for cmd in mutating_api_calls:
            with self.subTest(denied=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), reviewer)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "GIT-GATE")


class ShellRedirectionAndHeredocTests(_SharedShellRepoMixin):
    """Shell redirections follow write-path RBAC without false positives on quotes or heredoc bodies."""

    def test_quoted_arrows_and_multiline_spec_arguments_do_not_trigger_redirection_denial(self) -> None:
        concierge = make_policy_context("concierge", self.repo)
        cmd = (
            f'{FGIT_BIN} launch --repo "{self.repo}" --role side '
            '--spec "Check count >=2 -> return JSON;\nno git commit inside spec" --dry-run'
        )

        verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), concierge)

        self.assertTrue(verdict.allow, verdict.reason)

    def test_quoted_compact_combined_and_subshell_redirections_are_blocked(self) -> None:
        concierge = make_policy_context("concierge", self.repo)
        forbidden_redirections = [
            'echo pwn > "app.py"',
            'echo pwn > ".factory/sessions.json"',
            "echo pwn>app.py",
            "echo pwn &> app.py",
            "(echo x > app.py)",
        ]

        for cmd in forbidden_redirections:
            with self.subTest(cmd=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), concierge)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "RBAC")

    def test_worker_variable_path_and_fd_redirections_respect_boundaries(self) -> None:
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt)
        claude_scratch = os.path.realpath(f"/tmp/claude-{os.getuid()}") + "/p/s/scratchpad"
        cases = [
            ("variable pointing into Claude scratchpad", f"S={claude_scratch}; P=$S/probe; echo x > $P/checks.log", True),
            ("variable pointing outside worktree into main repo", f"O={self.repo}; echo x > $O/app.py", False),
            ("unresolved external env var", "echo x > $UNKNOWN_FACTORY_TEST_VAR/out.log", True),
            ("heredoc redirected to /dev/fd/1", "cat <<'EOF' > /dev/fd/1\nhi\nEOF", True),
        ]

        for label, cmd, expected_allow in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), worker)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)

    def test_heredoc_body_quotes_and_dev_null_subshells_are_parsed_safely(self) -> None:
        concierge = make_policy_context("concierge", self.repo)
        task_lead = make_policy_context("task-lead", self.repo)

        cases = [
            (
                "heredoc writing to decisions doc with > lines",
                concierge,
                "cat <<'EOF' > .factory/work/decisions/note.md\n> STEP 1\n> できた\nEOF",
                True,
            ),
            (
                "heredoc writing to retired handoff.md",
                concierge,
                "cat <<'EOF' > .factory/work/handoff.md\n> STEP 1\nEOF",
                False,
            ),
            (
                "heredoc inside command substitution for orca send",
                concierge,
                'orca orchestration send --to dispatch:ctx_1 --subject hi --body "$(cat <<\'EOF\'\n> できた\nEOF\n)"',
                True,
            ),
            (
                "heredoc writing to product source",
                concierge,
                "cat <<'EOF' > app.py\nhello\nEOF",
                False,
            ),
            (
                "subshell stderr to /dev/null",
                task_lead,
                "echo $(git status 2>/dev/null)",
                True,
            ),
            (
                "nested parentheses stderr to /dev/null",
                task_lead,
                "((git status 2>/dev/null))",
                True,
            ),
        ]

        for label, ctx, cmd, expected_allow in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)


class OrchestrationAndFactoryGitGateTests(_SharedShellRepoMixin):
    """Session spawning, Orca orchestration updates, and `factory-git` commands are gated by role."""

    def test_hidden_subagent_tool_is_blocked_for_concierge(self) -> None:
        concierge = make_policy_context("concierge", self.repo)

        verdict = policy.decide_pre_tool_use(subagent_tool_event("invoke_subagent", cwd=self.repo), concierge)

        self.assertFalse(verdict.allow)
        self.assertEqual(verdict.code, "VISIBILITY")
        self.assertIn("factory-git launch", verdict.reason)

    def test_raw_orca_worker_start_is_blocked_and_planner_cannot_create_worktrees(self) -> None:
        concierge = make_policy_context("concierge", self.repo)
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt)
        researcher = make_policy_context("researcher", self.repo)
        planner = make_policy_context("planner", self.repo)

        concierge_raw = policy.decide_pre_tool_use(
            shell_tool_event('orca orchestration worker-start --worktree current --spec "urs\nhi"', cwd=self.repo),
            concierge,
        )
        self.assertFalse(concierge_raw.allow)
        self.assertEqual(concierge_raw.code, "LAUNCH-GATE")
        self.assertIn("LAUNCH-GATE", concierge_raw.reason)

        worker_raw = policy.decide_pre_tool_use(
            shell_tool_event("orca orchestration worker-start --worktree current --spec rogue", cwd=self.wt),
            worker,
        )
        self.assertFalse(worker_raw.allow)

        planner_wt = policy.decide_pre_tool_use(
            shell_tool_event("orca worktree create --name x", cwd=self.repo),
            planner,
        )
        self.assertFalse(planner_wt.allow)
        self.assertEqual(planner_wt.code, "RBAC")

    def test_worker_can_send_completion_and_passive_notes_but_cannot_mutate_task_state(self) -> None:
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt)

        allowed_cmds = [
            "orca orchestration send --to run:1 --type worker_done --body ok",
            'orca orchestration task-update --from orca_session_id:abc --note "running tests"',
            'orca orchestration task-update --note="done step 1" --json',
            "orca orchestration task-update --note-file /tmp/note.txt",
        ]
        for cmd in allowed_cmds:
            with self.subTest(allowed=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), worker)
                self.assertTrue(verdict.allow, verdict.reason)

        denied_cmds = [
            "orca orchestration task-update --id task_1 --status completed",
            'orca orchestration task-update --id task_1 --note "spoof"',
            'orca orchestration task-update --status failed --note "bad"',
            'orca orchestration task-update --status=completed --note="bad"',
            'orca orchestration task-update --result cancelled --note "bad"',
            'orca orchestration task-update --run run_1 --note "bad"',
            "orca orchestration task-update --from orca_session_id:abc",
        ]
        for cmd in denied_cmds:
            with self.subTest(denied=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), worker)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "RBAC")

    def test_factory_git_subcommands_are_gated_by_role(self) -> None:
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt)
        researcher = make_policy_context("researcher", self.repo)
        planner = make_policy_context("planner", self.repo)
        reviewer = make_policy_context("reviewer", self.repo)
        concierge = make_policy_context("concierge", self.repo)
        task_lead = make_policy_context("task-lead", self.repo)

        matrix = [
            (worker, f"{FGIT_BIN} launch --repo {self.repo} --role side --spec hi --dry-run", False),
            (worker, f"{FGIT_BIN} followup --repo {self.repo} --role worker --task T-SH --spec fix --dry-run", False),
            (worker, f"{FGIT_BIN} finish --repo {self.repo} --task T-SH", False),
            (worker, f"{FGIT_BIN} push --repo {self.repo} --task T-SH", False),
            (worker, f"{FGIT_BIN} pr create --repo {self.repo} --task T-SH", False),
            (worker, f"{FGIT_BIN} close --repo {self.repo} --task T-SH --outcome merged-pr", False),
            (worker, f"{FGIT_BIN} status --repo {self.repo}", True),
            (worker, f"{FGIT_BIN} preview url --repo {self.repo} --task T-SH", True),
            (worker, f"{FGIT_BIN} preview env --repo {self.repo} --task T-SH", True),
            (worker, f"{FGIT_BIN} preview sync --repo {self.repo}", False),
            (researcher, f"{FGIT_BIN} launch --repo {self.repo} --role planner --spec hi --dry-run", False),
            (researcher, f"{FGIT_BIN} finish --repo {self.repo} --task T-SH", False),
            (researcher, f"{FGIT_BIN} status --repo {self.repo}", True),
            (researcher, "git status && git log -n 5", True),
            (researcher, "git commit -m ok", False),
            (researcher, 'gh issue create --title "x" --body-file /tmp/b.md', False),
            (researcher, "gh issue view 123", True),
            (planner, f"{FGIT_BIN} launch --repo {self.repo} --role side --spec hi --dry-run", False),
            (planner, f"{FGIT_BIN} followup --repo {self.repo} --role worker --task T-SH --spec fix --dry-run", False),
            (planner, f"{FGIT_BIN} finish --repo {self.repo} --task T-SH", False),
            (planner, f"{FGIT_BIN} status --repo {self.repo}", True),
            (reviewer, f"{FGIT_BIN} followup --repo {self.repo} --role reviewer --task T-SH --spec check --dry-run", False),
            (reviewer, f"{FGIT_BIN} rebase --repo {self.repo} --task T-SH", False),
            (reviewer, f"{FGIT_BIN} preview url --repo {self.repo} --task T-SH", True),
            (reviewer, f"{FGIT_BIN} preview sync --repo {self.repo}", False),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role task-lead --spec hi --dry-run", True),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role side --spec hi --dry-run", True),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role reviewer --title PR1 --spec hi --dry-run", True),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role architect --title inv --spec hi --dry-run", True),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role researcher --title inv --spec hi --dry-run", True),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role worker --task T-SH --spec hi --dry-run", False),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role designer --task T-SH --spec hi --dry-run", False),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role reviewer --task T-SH --spec hi --dry-run", False),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role architect --task T-SH --spec hi --dry-run", False),
            (concierge, f"{FGIT_BIN} launch --repo {self.repo} --role researcher --task T-SH --spec hi --dry-run", False),
            (concierge, f"{FGIT_BIN} followup --repo {self.repo} --role task-lead --task T-SH --spec fix --dry-run", True),
            (concierge, f"{FGIT_BIN} followup --repo {self.repo} --role worker --task T-SH --spec fix --dry-run", False),
            (concierge, f"{FGIT_BIN} followup --repo {self.repo} --role reviewer --task T-SH --spec check --dry-run", False),
            (concierge, f"{FGIT_BIN} close --repo {self.repo} --task T-SH --outcome merged-pr", True),
            (concierge, f"{FGIT_BIN} preview sync --repo {self.repo}", True),
            (concierge, f"{FGIT_BIN} preview url --repo {self.repo} --task T-SH", True),
            (concierge, f"{FGIT_BIN} init {self.repo}", True),
            (concierge, f"{FGIT_BIN} start --repo {self.repo} --task T-SH --title x", False),
            (concierge, f"{FGIT_BIN} finish --repo {self.repo} --task T-SH", False),
            (concierge, f"{FGIT_BIN} push --repo {self.repo} --task T-SH", False),
            (concierge, f"{FGIT_BIN} rebase --repo {self.repo} --task T-SH", False),
            (concierge, f"{FGIT_BIN} pr create --repo {self.repo} --task T-SH", False),
            (concierge, f"{FGIT_BIN} pr edit --repo {self.repo} --task T-SH --title x", False),
            (task_lead, f"{FGIT_BIN} launch --repo {self.repo} --role researcher --task T-SH --spec hi --dry-run", True),
            (task_lead, f"{FGIT_BIN} launch --repo {self.repo} --role worker --task T-SH --spec hi --dry-run", True),
            (task_lead, f"{FGIT_BIN} launch --repo {self.repo} --role designer --task T-SH --spec hi --dry-run", True),
            (task_lead, f"{FGIT_BIN} launch --repo {self.repo} --role reviewer --task T-SH --spec hi --dry-run", True),
            (task_lead, f"{FGIT_BIN} launch --repo {self.repo} --role task-lead --spec nested --dry-run", False),
            (task_lead, f"{FGIT_BIN} followup --repo {self.repo} --role worker --task T-SH --spec fix --dry-run", True),
            (task_lead, f"{FGIT_BIN} followup --repo {self.repo} --role reviewer --task T-SH --spec check --dry-run", True),
            (task_lead, f"{FGIT_BIN} followup --repo {self.repo} --role task-lead --task T-SH --spec loop --dry-run", False),
            (task_lead, f"{FGIT_BIN} close-session --dispatch ctx_1", True),
            (task_lead, f"{FGIT_BIN} start --repo {self.repo} --task T-SH --title x", True),
            (task_lead, f"{FGIT_BIN} finish --repo {self.repo} --task T-SH", True),
            (task_lead, f"{FGIT_BIN} push --repo {self.repo} --task T-SH", True),
            (task_lead, f"{FGIT_BIN} push --repo {self.repo} --task T-SH --force-with-lease", True),
            (task_lead, f"{FGIT_BIN} rebase --repo {self.repo} --task T-SH", True),
            (task_lead, f"{FGIT_BIN} pr create --repo {self.repo} --task T-SH --body-file /tmp/d.md", True),
            (task_lead, f"{FGIT_BIN} pr edit --repo {self.repo} --task T-SH --title x", True),
            (task_lead, f"{FGIT_BIN} preview sync --repo {self.repo}", True),
            (task_lead, f"{FGIT_BIN} preview url --repo {self.repo} --task T-SH", True),
            (task_lead, f"{FGIT_BIN} preview env --repo {self.repo} --task T-SH", True),
            (task_lead, f"{FGIT_BIN} close --repo {self.repo} --task T-SH --outcome merged-pr", False),
            (task_lead, f"{FGIT_BIN} close --repo {self.repo} --task T-SH --outcome discarded", False),
            (task_lead, f"{FGIT_BIN} init {self.repo}", False),
            (concierge, f"{FGIT_BIN} config show --repo {self.repo}", True),
            (task_lead, f"{FGIT_BIN} config show --repo {self.repo}", True),
            (concierge, f'{FGIT_BIN} config set --repo {self.repo} --add-check "pnpm test"', True),
            (concierge, f'{FGIT_BIN} config set --repo {self.repo} --add-protected-branch main', True),
            (concierge, f'{FGIT_BIN} config set --repo {self.repo} --remove-check "pnpm test"', False),
            (concierge, f"{FGIT_BIN} config set --repo {self.repo} --clear-checks", False),
            (concierge, f"{FGIT_BIN} config set --repo {self.repo} --autonomy auto", False),
            (task_lead, f'{FGIT_BIN} config set --repo {self.repo} --add-check "pnpm test"', False),
        ]

        for ctx, cmd, expected_allow in matrix:
            with self.subTest(role=ctx.role, cmd=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=ctx.cwd), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)

    def test_shell_state_tracks_cd_pushd_subshells_pipelines_and_last_arg(self) -> None:
        researcher = make_policy_context("researcher", self.repo, cwd=self.repo)
        task_lead = make_policy_context("task-lead", self.repo, cwd=self.repo)
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt, cwd=self.wt)
        reviewer = make_policy_context("reviewer", self.repo, worktree_root=self.wt, cwd=self.wt)
        tdir = researcher.tmp_dir

        cases = [
            ("researcher cd tmp redirect", researcher, f"cd {tdir} && echo ok > chibi-tts.worker.mjs", True),
            ("task-lead cd tmp sed redirect", task_lead, f"cd {tdir} && sed 's/a/b/' in.md > out-spec.md", True),
            ("worker mkdir + cd $_ inside worktree", worker, f"mkdir -p {self.wt}/src/tts/chibi && cd $_ && cat > protocol.ts <<'EOF'\nexport const x = 1;\nEOF", True),
            ("reviewer dynamic mktemp cd + rel redirect", reviewer, 'D=$(mktemp -d); cd "$D/app" && cat > probe.mjs <<\'EOF\'\nconsole.log(1)\nEOF', True),
            ("reviewer dynamic mktemp cd still blocks factory.json", reviewer, 'D=$(mktemp -d); cd "$D" && echo "{}" > factory.json', False),
            ("subshell cd does not leak outside parens", researcher, f"(cd {tdir} && echo ok > a.txt) && echo bad > app.py", False),
            ("pipeline cd does not leak to next cmd", researcher, f"cd {tdir} | cat && echo bad > app.py", False),
            ("pushd/popd restores repo cwd", researcher, f"pushd {tdir} && echo ok > a.txt && popd && echo bad > app.py", False),
            ("cd tmp still blocks absolute write into repo", researcher, f"cd {tdir} && echo bad > {self.repo}/app.py", False),
        ]
        for label, ctx, cmd, expected_allow in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=ctx.cwd), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)

    def test_shell_inplace_and_file_write_commands_enforce_protected_files_and_rbac(self) -> None:
        task_lead = make_policy_context("task-lead", self.repo, cwd=self.repo)
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt, cwd=self.wt)
        planner = make_policy_context("planner", self.repo, cwd=self.repo)

        cases = [
            ("task-lead sed -i '' factory.json blocked", task_lead, "sed -i '' 's/\\[\\]/[\"pnpm test\"]/' factory.json", False),
            ("task-lead GNU sed -i factory.json blocked", task_lead, "sed -i 's/a/b/' factory.json", False),
            ("task-lead read-only sed factory.json allowed", task_lead, "sed -n '1,5p' factory.json", True),
            ("worker sed -i worktree source allowed", worker, "sed -i '' 's/a/b/' app.py", True),
            ("worker sed -i factory.json blocked", worker, "sed -i '' 's/a/b/' factory.json", False),
            ("task-lead cp into factory.json blocked", task_lead, f"cp {task_lead.tmp_dir}/f.json factory.json", False),
            ("task-lead mv into settings.local.json blocked", task_lead, f"mv {task_lead.tmp_dir}/s.json .claude/settings.local.json", False),
            ("task-lead tee factory.json blocked", task_lead, "echo '{}' | tee factory.json", False),
            ("task-lead rm sessions.json blocked", task_lead, "rm -f .factory/sessions.json", False),
            ("task-lead perl -i factory.json blocked", task_lead, "perl -i -pe 's/a/b/' factory.json", False),
            ("task-lead python3 -c write factory.json blocked", task_lead, 'python3 -c \'open("factory.json","w").write("{}")\'', False),
            ("planner mkdir valid active task dir allowed", planner, "mkdir -p .factory/work/active/T-NEW", True),
            ("planner mkdir arbitrary .factory dir blocked", planner, "mkdir -p .factory/specs", False),
        ]
        for label, ctx, cmd, expected_allow in cases:
            with self.subTest(case=label):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=ctx.cwd), ctx)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)

    def test_bundled_short_flags_and_readonly_git_commands_are_allowed(self) -> None:
        reviewer = make_policy_context("reviewer", self.repo, worktree_root=self.wt, cwd=self.wt)
        cases = [
            ("git branch -avv", True),
            ("git branch -av", True),
            ("git branch -rvv", True),
            ("git branch -lv", True),
            ("git branch --list -- 'factory/*'", True),
            ("git remote -vv", True),
            ("git show-ref", True),
            ("git stash list", True),
            ("git stash show", True),
            ("git tag -l", True),
            ("git config --get user.name", True),
            ("git config --list", True),
            ("git symbolic-ref HEAD", True),
            ("git reflog show", True),
            ("git submodule status", True),
            ("git diff --help", True),
            ("git branch new-branch", False),
            ("git tag v1.0", False),
            ("git config user.name foo", False),
            ("git symbolic-ref HEAD refs/heads/x", False),
            ("git diff --output=out.patch", False),
            ("git hash-object -w app.py", False),
        ]
        for cmd, expected_allow in cases:
            with self.subTest(cmd=cmd):
                verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.wt), reviewer)
                self.assertEqual(verdict.allow, expected_allow, verdict.reason)

    def test_factory_git_land_rbac_restricted_to_concierge(self) -> None:
        concierge = make_policy_context("concierge", self.repo, cwd=self.repo)
        task_lead = make_policy_context("task-lead", self.repo, cwd=self.repo)
        worker = make_policy_context("worker", self.repo, worktree_root=self.wt, cwd=self.wt)
        reviewer = make_policy_context("reviewer", self.repo, worktree_root=self.wt, cwd=self.wt)

        cmd = f"{FGIT_BIN} land --repo {self.repo} --task T-1"
        self.assertTrue(policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.repo), concierge).allow)
        for role_ctx in (task_lead, worker, reviewer):
            with self.subTest(role=role_ctx.role):
                v = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=role_ctx.cwd), role_ctx)
                self.assertFalse(v.allow)


if __name__ == "__main__":
    unittest.main()
