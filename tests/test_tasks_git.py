#!/usr/bin/env python3
"""Executable specifications for `factory-git` task lifecycle, finish checks, and lossless close."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    cleanup_factory_tmp,
    init_factory_repo,
    init_git_repo,
    make_temp_repo_root,
    run_factory_git,
    run_git,
)


class _IsolatedGitOpsTestCase(unittest.TestCase):
    """Provides a fresh factory repository per test method for real git-ops CLI specifications."""

    def setUp(self) -> None:
        self._tmp, self.base, repo_path = make_temp_repo_root()
        self.repo = init_factory_repo(repo_path)

    def tearDown(self) -> None:
        cleanup_factory_tmp(self.repo)
        self._tmp.cleanup()


class InitAndCleanlinessTests(_IsolatedGitOpsTestCase):
    """`init` and `start` keep git working trees clean and persist pure task metadata."""

    def test_init_and_start_keep_git_status_clean_and_omit_ephemeral_fields(self) -> None:
        self.assertEqual(run_git(["status", "--short"], self.repo).stdout.strip(), "")
        self.assertFalse((self.repo / ".factory" / "role.json").exists())

        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-CLEAN", "--title", "clean"]).stdout)
        wt = Path(task["worktreePath"])

        self.assertEqual(run_git(["status", "--short", "-uall"], wt).stdout.strip(), "")
        self.assertFalse((wt / ".factory" / "role.json").exists())
        self.assertFalse((wt / ".factory" / "config.json").exists())

        stored = json.loads((self.repo / ".factory" / "tasks.json").read_text(encoding="utf-8"))["T-CLEAN"]
        for ephemeral in ("nextStep", "reviewNextStep", "specFirstLine", "quota", "cleanedUp", "workCleanedUp"):
            self.assertNotIn(ephemeral, stored)


class TaskLifecycleAndFinishTests(_IsolatedGitOpsTestCase):
    """`start`, `finish`, and `close --outcome merged-local` enforce branch policy, checks, and wiring exclusions."""

    def test_end_to_end_local_merge_respects_custom_branch_prefix_and_protected_branch(self) -> None:
        team = init_git_repo(self.base / f"team-{self.base.name}", files={"README.md": "# team\n"})
        self.addCleanup(cleanup_factory_tmp, team)
        run_git(["checkout", "-qb", "dev"], team)

        run_factory_git(["init", str(team), "--default-branch", "dev", "--branch-prefix", "sk-box/", "--protected-branch", "main"])
        self.assertEqual(run_git(["status", "--short"], team).stdout.strip(), "")

        task = json.loads(run_factory_git(["start", "--repo", str(team), "--task", "560", "--title", "fix auth"]).stdout)
        self.assertEqual(task["branch"], "sk-box/560-fix-auth")
        wt = Path(task["worktreePath"])
        active_dir = team / ".factory" / "work" / "active" / "560"
        active_dir.mkdir(parents=True, exist_ok=True)
        (active_dir / "report.md").write_text("report\n", encoding="utf-8")

        (wt / "README.md").write_text("# updated\n", encoding="utf-8")
        ready = json.loads(run_factory_git(["finish", "--repo", str(team), "--task", "560"]).stdout)
        self.assertEqual(ready["status"], "ready_for_merge")
        self.assertTrue(wt.exists())

        bad_merge = run_factory_git(
            ["close", "--repo", str(team), "--task", "560", "--outcome", "merged-local", "--into", "main"],
            check=False,
        )
        self.assertNotEqual(bad_merge.returncode, 0)
        self.assertIn("protected branch", bad_merge.stderr)

        done = json.loads(
            run_factory_git(["close", "--repo", str(team), "--task", "560", "--outcome", "merged-local", "--into", "dev"]).stdout
        )
        self.assertEqual(done["status"], "merged")
        self.assertTrue(done["worktreeRemoved"])
        self.assertTrue(done["branchDeleted"])
        self.assertTrue(done["docsCleaned"])
        self.assertFalse(wt.exists())
        self.assertFalse(active_dir.exists())
        self.assertNotIn("sk-box/560-fix-auth", run_git(["branch", "--list"], team).stdout)
        self.assertIn("# updated", (team / "README.md").read_text(encoding="utf-8"))
        self.assertNotIn(".claude/settings.local.json", run_git(["ls-files"], team).stdout.splitlines())

    def test_finish_never_commits_design_artifacts_and_close_removes_them(self) -> None:
        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-DES", "--title", "Design"]).stdout)
        wt = Path(task["worktreePath"])
        design_dir = wt / ".factory" / "design"
        design_dir.mkdir(parents=True, exist_ok=True)
        (design_dir / "design.html").write_text("<h1>design</h1>\n", encoding="utf-8")
        (design_dir / "design.md").write_text("# design\n", encoding="utf-8")
        (wt / "app.py").write_text("def add(a, b):\n    # implemented from design\n    return a + b\n", encoding="utf-8")

        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-DES"])
        committed = run_git(["show", "--name-only", "--pretty=format:", "HEAD"], wt).stdout.splitlines()
        self.assertIn("app.py", committed)
        self.assertFalse(any(".factory/design" in p for p in committed))

        closed = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "T-DES", "--outcome", "merged-local", "--into", "main"]).stdout
        )
        self.assertTrue(closed["worktreeRemoved"])
        self.assertFalse(design_dir.exists())

    def test_finish_excludes_already_tracked_wiring_files_and_close_succeeds(self) -> None:
        hooks_path = self.repo / ".agents" / "hooks.json"
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps({"software-factory": {"legacy": True}}) + "\n", encoding="utf-8")
        run_git(["add", "-f", ".agents/hooks.json"], self.repo)
        run_git(["commit", "-qm", "track legacy hooks"], self.repo)

        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-TRK", "--title", "tracked wiring"]).stdout)
        wt = Path(task["worktreePath"])
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef tracked_ok():\n    return True\n", encoding="utf-8")

        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-TRK"])
        committed_files = run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"], wt).stdout.splitlines()
        self.assertEqual(committed_files, ["app.py"])
        self.assertNotIn(".agents/hooks.json", committed_files)

        closed = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "T-TRK", "--outcome", "merged-local"]).stdout
        )
        self.assertEqual(closed["status"], "merged")
        self.assertFalse(wt.exists())

    def test_finish_surfaces_stdout_when_failing_check_also_writes_stderr_warnings(self) -> None:
        warn_repo = init_git_repo(self.base / f"warn-{self.base.name}", files={"app.py": "x = 1\n"})
        self.addCleanup(cleanup_factory_tmp, warn_repo)
        check_cmd = f"{sys.executable} -c \"import sys; sys.stderr.write('DeprecationWarning\\n'); print('ASSERT_FAILED_HERE'); sys.exit(1)\""
        run_factory_git(["init", str(warn_repo), "--check", check_cmd])
        run_factory_git(["start", "--repo", str(warn_repo), "--task", "W-1", "--title", "warn"])

        res = run_factory_git(["finish", "--repo", str(warn_repo), "--task", "W-1"], check=False)

        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ASSERT_FAILED_HERE", res.stderr)

    def test_finish_enforces_pre_merge_checks_and_blocks_until_passing(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["preMergeChecks"] = ["python3 -c 'import pathlib, sys; sys.exit(0 if pathlib.Path(\"ready.flag\").exists() else 1)'"]
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-PM", "--title", "PreMerge"]).stdout)
        wt = Path(task["worktreePath"])
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n# updated\n", encoding="utf-8")

        failed = run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-PM"], check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Pre-merge check failed", failed.stderr)

        (wt / "ready.flag").write_text("ok\n", encoding="utf-8")
        passed = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-PM"]).stdout)
        self.assertEqual(passed["status"], "ready_for_merge")

    def test_finish_refuses_detached_head_and_start_refuses_reusing_ready_task_id(self) -> None:
        t_det = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-DET", "--title", "det"]).stdout)
        wt_det = Path(t_det["worktreePath"])
        run_git(["checkout", "--detach", "HEAD"], wt_det)
        (wt_det / "app.py").write_text("def add(a, b):\n    return a + b\n# det\n", encoding="utf-8")

        det_res = run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-DET"], check=False)
        self.assertNotEqual(det_res.returncode, 0)
        self.assertIn("detached HEAD", det_res.stderr)

        t_ok = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-DUP", "--title", "dup"]).stdout)
        wt_ok = Path(t_ok["worktreePath"])
        (wt_ok / "app.py").write_text("def add(a, b):\n    return a + b\n# ok\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-DUP"])

        dup_res = run_factory_git(["start", "--repo", str(self.repo), "--task", "T-DUP", "--title", "v2"], check=False)
        self.assertNotEqual(dup_res.returncode, 0)


class CloseSafetyAndCleanupTests(_IsolatedGitOpsTestCase):
    """`close` prevents accidental loss of uncommitted/unmerged work and aborts conflicts cleanly."""

    def test_merged_local_refuses_dirty_worktree_and_aborts_merge_conflicts_cleanly(self) -> None:
        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-ML", "--title", "ml"]).stdout)
        wt = Path(task["worktreePath"])
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n# branch\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-ML"])

        (wt / "uncommitted.py").write_text("important = 1\n", encoding="utf-8")
        dirty_res = run_factory_git(
            ["close", "--repo", str(self.repo), "--task", "T-ML", "--outcome", "merged-local"],
            check=False,
        )
        self.assertEqual(dirty_res.returncode, 1)
        self.assertIn("uncommitted.py", json.dumps(json.loads(dirty_res.stdout)["wouldLose"]))
        self.assertTrue(wt.exists())
        (wt / "uncommitted.py").unlink()

        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n# main\n", encoding="utf-8")
        run_git(["add", "app.py"], self.repo)
        run_git(["commit", "-qm", "main edit"], self.repo)

        conflict_res = run_factory_git(
            ["close", "--repo", str(self.repo), "--task", "T-ML", "--outcome", "merged-local"],
            check=False,
        )
        self.assertNotEqual(conflict_res.returncode, 0)
        self.assertNotIn("CalledProcessError", conflict_res.stderr)
        self.assertIn("aborted cleanly", conflict_res.stderr)
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())

    def test_merged_pr_refuses_unmerged_branch_and_cleans_worktree_branch_and_custom_work_dir_after_squash(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["workDir"] = "notes/work"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "PR-1", "--title", "squash"]).stdout)
        wt = Path(task["worktreePath"])
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "PR-1"])

        active_dir = self.repo / "notes" / "work" / "active" / "PR-1"
        active_dir.mkdir(parents=True, exist_ok=True)
        (active_dir / "review.md").write_text("LGTM\n", encoding="utf-8")

        premature = run_factory_git(
            ["close", "--repo", str(self.repo), "--task", "PR-1", "--outcome", "merged-pr", "--pr", "https://example/pr/1"],
            check=False,
        )
        self.assertEqual(premature.returncode, 1)
        self.assertIn("app.py", json.loads(premature.stdout)["wouldLose"]["filesThatDifferFromBase"])
        self.assertTrue(wt.exists())

        run_git(["merge", "-q", "--squash", task["branch"]], self.repo)
        run_git(["commit", "-qm", "add sub (squashed)"], self.repo)

        closed = json.loads(
            run_factory_git(
                ["close", "--repo", str(self.repo), "--task", "PR-1", "--outcome", "merged-pr", "--pr", "https://example/pr/1"]
            ).stdout
        )
        self.assertEqual(closed["status"], "merged")
        self.assertTrue(closed["worktreeRemoved"])
        self.assertTrue(closed["branchDeleted"])
        self.assertTrue(closed["docsCleaned"])
        self.assertFalse(wt.exists())
        self.assertFalse(active_dir.exists())
        self.assertNotIn(task["branch"], run_git(["branch", "--list"], self.repo).stdout)

    def test_discarded_refuses_unmerged_commits_without_force_and_deletes_with_force(self) -> None:
        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "DROP-1", "--title", "abandoned"]).stdout)
        wt = Path(task["worktreePath"])
        (wt / "draft.py").write_text("x = 1\n", encoding="utf-8")
        run_git(["add", "draft.py"], wt)
        run_git(["commit", "-qm", "draft"], wt)

        refused = run_factory_git(["close", "--repo", str(self.repo), "--task", "DROP-1", "--outcome", "discarded"], check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(json.loads(refused.stdout)["wouldLose"]["filesThatDifferFromBase"], ["draft.py"])
        self.assertTrue(wt.exists())

        forced = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "DROP-1", "--outcome", "discarded", "--force"]).stdout
        )
        self.assertEqual(forced["status"], "discarded")
        self.assertTrue(forced["worktreeRemoved"])
        self.assertTrue(forced["branchDeleted"])
        self.assertFalse(wt.exists())
        self.assertNotIn(task["branch"], run_git(["branch", "--list"], self.repo).stdout)

    def test_pushing_feature_branch_to_origin_does_not_bypass_loss_protection(self) -> None:
        origin = self.base / "origin.git"
        run_git(["init", "--bare", "-b", "main", str(origin)], self.base)
        run_git(["remote", "add", "origin", str(origin)], self.repo)
        run_git(["push", "-qu", "origin", "main"], self.repo)

        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "PR-REM", "--title", "pushed"]).stdout)
        wt = Path(task["worktreePath"])
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef extra():\n    return 2\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "PR-REM"])
        run_git(["push", "-qu", "origin", task["branch"]], wt)

        r_pr = run_factory_git(["close", "--repo", str(self.repo), "--task", "PR-REM", "--outcome", "merged-pr"], check=False)
        self.assertEqual(r_pr.returncode, 1)
        self.assertIn("app.py", json.loads(r_pr.stdout)["wouldLose"]["filesThatDifferFromBase"])
        self.assertTrue(wt.exists())

        r_drop = run_factory_git(["close", "--repo", str(self.repo), "--task", "PR-REM", "--outcome", "discarded"], check=False)
        self.assertEqual(r_drop.returncode, 1)
        self.assertTrue(wt.exists())

        run_git(["merge", "-q", "--squash", task["branch"]], self.repo)
        run_git(["commit", "-qm", "squashed"], self.repo)

        closed = json.loads(run_factory_git(["close", "--repo", str(self.repo), "--task", "PR-REM", "--outcome", "merged-pr"]).stdout)
        self.assertEqual(closed["status"], "merged")
        self.assertFalse(wt.exists())


if __name__ == "__main__":
    unittest.main()
