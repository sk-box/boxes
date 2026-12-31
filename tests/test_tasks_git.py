#!/usr/bin/env python3
"""Executable specifications for `factory-git` task lifecycle, finish checks, and lossless close."""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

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

from factory import layout, tasks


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

    def test_init_autonomy_option_defaults_to_standard_and_persists_auto_when_opted_in(self) -> None:
        default_status = json.loads(run_factory_git(["status", "--repo", str(self.repo)]).stdout)
        self.assertEqual(default_status["autonomy"], "standard")
        self.assertNotIn("autonomy", default_status["config"])

        auto_repo = init_git_repo(self.base / f"auto-{self.base.name}", files={"README.md": "# poc\n"})
        self.addCleanup(cleanup_factory_tmp, auto_repo)
        init_out = json.loads(run_factory_git(["init", str(auto_repo), "--autonomy", "auto"]).stdout)
        self.assertEqual(init_out["autonomy"], "auto")

        auto_status = json.loads(run_factory_git(["status", "--repo", str(auto_repo)]).stdout)
        self.assertEqual(auto_status["autonomy"], "auto")
        self.assertEqual(auto_status["config"].get("autonomy"), "auto")

        bad_repo = init_git_repo(self.base / f"bad-{self.base.name}", files={"README.md": "# bad\n"})
        bad_res = run_factory_git(["init", str(bad_repo), "--autonomy", "yolo"], check=False)
        self.assertNotEqual(bad_res.returncode, 0)


class TaskLifecycleAndFinishTests(_IsolatedGitOpsTestCase):
    """`start`, `finish`, and `close --outcome merged-local` enforce branch policy, checks, and wiring exclusions."""

    def test_end_to_end_local_merge_respects_custom_branch_prefix_and_protected_branch(self) -> None:
        team = init_git_repo(self.base / f"team-{self.base.name}", files={"README.md": "# team\n"})
        self.addCleanup(cleanup_factory_tmp, team)
        run_git(["checkout", "-qb", "dev"], team)

        run_factory_git(["init", str(team), "--default-branch", "dev", "--branch-prefix", "alice/", "--protected-branch", "main"])
        self.assertEqual(run_git(["status", "--short"], team).stdout.strip(), "")

        task = json.loads(run_factory_git(["start", "--repo", str(team), "--task", "560", "--title", "fix auth"]).stdout)
        self.assertEqual(task["branch"], "alice/560-fix-auth")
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
        self.assertNotIn("alice/560-fix-auth", run_git(["branch", "--list"], team).stdout)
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

    def test_finish_serializes_concurrent_pre_merge_checks_without_blocking_repo_lock(self) -> None:
        trace_file = self.base / "premerge-trace.log"
        entered_flag = self.base / "premerge-entered.flag"
        probe_script = self.base / "premerge_probe.py"
        probe_script.write_text(
            "import os, pathlib, sys, time\n"
            "trace = pathlib.Path(sys.argv[1])\n"
            "flag = pathlib.Path(sys.argv[2])\n"
            "tag = pathlib.Path.cwd().name\n"
            "with trace.open('a', encoding='utf-8') as f:\n"
            "    f.write(f'enter:{tag}\\n')\n"
            "    f.flush()\n"
            "flag.write_text(tag, encoding='utf-8')\n"
            "time.sleep(0.35)\n"
            "with trace.open('a', encoding='utf-8') as f:\n"
            "    f.write(f'exit:{tag}\\n')\n"
            "    f.flush()\n",
            encoding="utf-8",
        )

        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["preMergeChecks"] = [f'{sys.executable} "{probe_script}" "{trace_file}" "{entered_flag}"']
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-SER-1", "--title", "one"]).stdout)
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-SER-2", "--title", "two"]).stdout)
        (Path(t1["worktreePath"]) / "app.py").write_text("def add(a, b):\n    return a + b\n# one\n", encoding="utf-8")
        (Path(t2["worktreePath"]) / "app.py").write_text("def add(a, b):\n    return a + b\n# two\n", encoding="utf-8")

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_factory_git, ["finish", "--repo", str(self.repo), "--task", "T-SER-1"])
            f2 = pool.submit(run_factory_git, ["finish", "--repo", str(self.repo), "--task", "T-SER-2"])

            deadline = time.monotonic() + 5.0
            while not entered_flag.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(entered_flag.exists(), "first preMergeChecks did not start in time")

            # While premerge.lock is held, repo_lock operations (e.g. `start`) must still proceed without deadlocking.
            t3 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-SER-3", "--title", "three"]).stdout)
            self.assertEqual(t3["status"], "open")

            r1 = json.loads(f1.result().stdout)
            r2 = json.loads(f2.result().stdout)

        self.assertEqual(r1["status"], "ready_for_merge")
        self.assertEqual(r2["status"], "ready_for_merge")

        lines = trace_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 4, f"unexpected trace: {lines}")
        self.assertTrue(lines[0].startswith("enter:"))
        first_tag = lines[0].split(":", 1)[1]
        self.assertEqual(lines[1], f"exit:{first_tag}", f"preMergeChecks overlapped: {lines}")
        self.assertTrue(lines[2].startswith("enter:"))
        second_tag = lines[2].split(":", 1)[1]
        self.assertNotEqual(first_tag, second_tag)
        self.assertEqual(lines[3], f"exit:{second_tag}", f"preMergeChecks overlapped: {lines}")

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


class TaskScopedWrapperAndSyncTests(_IsolatedGitOpsTestCase):
    """Task-scoped `push` / `rebase` / `pr create|edit` wrappers and `merged-pr` target branch sync."""

    def _setup_origin(self) -> Path:
        origin = self.base / "origin.git"
        run_git(["init", "--bare", "-b", "main", str(origin)], self.base)
        run_git(["remote", "add", "origin", str(origin)], self.repo)
        run_git(["push", "-qu", "origin", "main"], self.repo)
        return origin

    def _make_mock_gh_env(self, log_file: Path) -> dict[str, str]:
        bin_dir = self.base / "mock_gh_bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        gh_path = bin_dir / "gh"
        gh_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"log = pathlib.Path({str(log_file)!r})\n"
            "with log.open('a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1:3] == ['pr', 'create']:\n"
            "    print('https://github.com/example/repo/pull/77')\n"
            "else:\n"
            "    print('ok')\n",
            encoding="utf-8",
        )
        gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR)
        return {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

    def test_push_and_pr_create_and_edit_wrappers_enforce_branch_bold_and_record_pr_url(self) -> None:
        origin = self._setup_origin()
        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "WRAP-1", "--title", "Add helper"]).stdout)
        wt = Path(task["worktreePath"])
        (wt / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "WRAP-1"])

        # Explicit push publishes the task's feature branch to origin
        pushed = json.loads(run_factory_git(["push", "--repo", str(self.repo), "--task", "WRAP-1"]).stdout)
        self.assertTrue(pushed["pushed"])
        self.assertEqual(pushed["branch"], task["branch"])
        remote_heads = run_git(["ls-remote", "--heads", str(origin), task["branch"]], self.repo).stdout
        self.assertIn(f"refs/heads/{task['branch']}", remote_heads)

        # PR body with Markdown bold is rejected before touching gh
        gh_log = self.base / "gh_calls.jsonl"
        gh_env = self._make_mock_gh_env(gh_log)
        bad_body = self.base / "bad-pr.md"
        bad_body.write_text("## 概要\n- **太字**: 禁止\n", encoding="utf-8")
        bad_res = run_factory_git(
            ["pr", "create", "--repo", str(self.repo), "--task", "WRAP-1", "--body-file", str(bad_body)],
            env_extra=gh_env,
            check=False,
        )
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertIn("Markdown bold", bad_res.stderr)
        self.assertFalse(gh_log.exists())

        # Valid PR body pushes + creates PR and persists URL in tasks.json
        ok_body = self.base / "ok-pr.md"
        ok_body.write_text("## 概要\n- ヘルパー追加\n", encoding="utf-8")
        created = json.loads(
            run_factory_git(
                ["pr", "create", "--repo", str(self.repo), "--task", "WRAP-1", "--body-file", str(ok_body), "--draft"],
                env_extra=gh_env,
            ).stdout
        )
        self.assertEqual(created["pr"], "https://github.com/example/repo/pull/77")
        self.assertEqual(created["head"], task["branch"])
        self.assertEqual(created["base"], "main")
        self.assertTrue(created["draft"])

        # PR edit targets the persisted PR URL and rejects bold bodies too
        bad_edit = run_factory_git(
            ["pr", "edit", "--repo", str(self.repo), "--task", "WRAP-1", "--body-file", str(bad_body)],
            env_extra=gh_env,
            check=False,
        )
        self.assertNotEqual(bad_edit.returncode, 0)

        edited = json.loads(
            run_factory_git(
                ["pr", "edit", "--repo", str(self.repo), "--task", "WRAP-1", "--title", "Updated title", "--body-file", str(ok_body)],
                env_extra=gh_env,
            ).stdout
        )
        self.assertTrue(edited["edited"])
        self.assertEqual(edited["pr"], "https://github.com/example/repo/pull/77")

        calls = [json.loads(ln) for ln in gh_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[0][:4], ["pr", "create", "--head", task["branch"]])
        self.assertIn("--draft", calls[0])
        self.assertEqual(calls[1][:3], ["pr", "edit", "https://github.com/example/repo/pull/77"])

    def test_rebase_wrapper_rebases_cleanly_rejects_dirty_and_auto_aborts_on_conflict(self) -> None:
        self._setup_origin()
        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "REB-1", "--title", "Rebase me"]).stdout)
        wt = Path(task["worktreePath"])
        (wt / "feature.py").write_text("X = 1\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "REB-1"])

        # Advance main with a non-conflicting commit and push to origin
        (self.repo / "upstream.txt").write_text("from main\n", encoding="utf-8")
        run_git(["add", "upstream.txt"], self.repo)
        run_git(["commit", "-qm", "upstream change"], self.repo)
        run_git(["push", "-q", "origin", "main"], self.repo)

        # Dirty worktree is refused before rebasing
        (wt / "scratch.txt").write_text("dirty\n", encoding="utf-8")
        dirty_res = run_factory_git(["rebase", "--repo", str(self.repo), "--task", "REB-1"], check=False)
        self.assertNotEqual(dirty_res.returncode, 0)
        self.assertIn("uncommitted changes", dirty_res.stderr)
        (wt / "scratch.txt").unlink()

        # Clean rebase succeeds and picks up upstream.txt
        rebased = json.loads(run_factory_git(["rebase", "--repo", str(self.repo), "--task", "REB-1"]).stdout)
        self.assertTrue(rebased["rebased"])
        self.assertEqual(rebased["onto"], "origin/main")
        self.assertTrue((wt / "upstream.txt").is_file())

        # Conflicting change on both main and task branch aborts cleanly
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b  # main\n", encoding="utf-8")
        run_git(["add", "app.py"], self.repo)
        run_git(["commit", "-qm", "main edits app.py"], self.repo)
        run_git(["push", "-q", "origin", "main"], self.repo)

        (wt / "app.py").write_text("def add(a, b):\n    return a + b  # feature\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "REB-1"])

        conflict = run_factory_git(["rebase", "--repo", str(self.repo), "--task", "REB-1"], check=False)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("aborted cleanly", conflict.stderr)
        self.assertIn("worker", conflict.stderr)
        # No half-rebased state left behind in worktree
        self.assertEqual(run_git(["status", "--porcelain"], wt).stdout.strip(), "")
        self.assertEqual(run_git(["branch", "--show-current"], wt).stdout.strip(), task["branch"])

    def test_start_uses_fresh_origin_default_branch_even_when_main_checkout_is_dirty(self) -> None:
        origin = self._setup_origin()

        # Advance origin/main from a separate clone while local main has an untracked file
        remote_clone = self.base / "remote_start_clone"
        run_git(["clone", "-q", str(origin), str(remote_clone)], self.base)
        run_git(["config", "user.name", "Test"], remote_clone)
        run_git(["config", "user.email", "test@example.com"], remote_clone)
        (remote_clone / "upstream_new.txt").write_text("latest on origin\n", encoding="utf-8")
        run_git(["add", "upstream_new.txt"], remote_clone)
        run_git(["commit", "-qm", "upstream commit"], remote_clone)
        run_git(["push", "-q", "origin", "main"], remote_clone)
        remote_head = run_git(["rev-parse", "HEAD"], remote_clone).stdout.strip()

        (self.repo / "local_memo.txt").write_text("keep untouched\n", encoding="utf-8")
        local_head_before = run_git(["rev-parse", "main"], self.repo).stdout.strip()
        self.assertNotEqual(local_head_before, remote_head)

        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "FRESH-1", "--title", "Fresh base"]).stdout)
        wt1 = Path(t1["worktreePath"])
        self.assertEqual(t1["baseBranch"], "origin/main")
        self.assertEqual(t1["baseSha"], remote_head)
        self.assertEqual(run_git(["rev-parse", "HEAD"], wt1).stdout.strip(), remote_head)
        self.assertTrue((wt1 / "upstream_new.txt").is_file())
        self.assertEqual((self.repo / "local_memo.txt").read_text(encoding="utf-8"), "keep untouched\n")
        self.assertEqual(
            subprocess.run(["git", "config", f"branch.{t1['branch']}.merge"], cwd=str(wt1), capture_output=True, text=True).stdout.strip(),
            "",
        )

        # When local main has an unpushed local commit ahead of origin/main, start keeps local main
        (self.repo / "local_memo.txt").unlink()
        run_git(["merge", "--ff-only", "origin/main"], self.repo)
        (self.repo / "local_ahead.txt").write_text("local only\n", encoding="utf-8")
        run_git(["add", "local_ahead.txt"], self.repo)
        run_git(["commit", "-qm", "local ahead commit"], self.repo)
        local_ahead_sha = run_git(["rev-parse", "main"], self.repo).stdout.strip()

        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "FRESH-2", "--title", "Local ahead"]).stdout)
        wt2 = Path(t2["worktreePath"])
        self.assertEqual(t2["baseBranch"], "main")
        self.assertEqual(run_git(["rev-parse", "HEAD"], wt2).stdout.strip(), local_ahead_sha)
        self.assertTrue((wt2 / "local_ahead.txt").is_file())

    def test_finish_verifies_already_committed_rebase_and_merge_conflict_resolution_and_push_lease(self) -> None:
        self._setup_origin()
        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "RES-1", "--title", "In-place resolve"]).stdout)
        wt = Path(task["worktreePath"])

        # Brand-new task with no commits and no edits is still refused by finish
        empty_fin = run_factory_git(["finish", "--repo", str(self.repo), "--task", "RES-1"], check=False)
        self.assertNotEqual(empty_fin.returncode, 0)
        self.assertIn("No changes to commit", empty_fin.stderr)

        (wt / "app.py").write_text("def add(a, b):\n    return a + b  # feature\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "RES-1"])
        run_factory_git(["push", "--repo", str(self.repo), "--task", "RES-1"])

        # Create conflicting upstream edit on origin/main
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b  # main\n", encoding="utf-8")
        run_git(["add", "app.py"], self.repo)
        run_git(["commit", "-qm", "main edits app.py"], self.repo)
        run_git(["push", "-q", "origin", "main"], self.repo)

        # Simulate worker resolving conflict via standard local git rebase inside isolated worktree
        run_git(["fetch", "origin", "main"], wt)
        reb = subprocess.run(["git", "rebase", "origin/main"], cwd=str(wt), capture_output=True, text=True)
        self.assertNotEqual(reb.returncode, 0)

        # While rebase is in progress, finish refuses cleanly
        mid_fin = run_factory_git(["finish", "--repo", str(self.repo), "--task", "RES-1"], check=False)
        self.assertNotEqual(mid_fin.returncode, 0)

        (wt / "app.py").write_text("def add(a, b):\n    return a + b  # main + feature\n", encoding="utf-8")
        run_git(["add", "app.py"], wt)
        cont = subprocess.run(
            ["git", "rebase", "--continue"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_EDITOR": "true"},
        )
        self.assertEqual(cont.returncode, 0, cont.stderr)

        # Worker already committed via rebase --continue; finish verifies checks on HEAD and updates commitSha
        rebased_head = run_git(["rev-parse", "HEAD"], wt).stdout.strip()
        fin = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "RES-1"]).stdout)
        self.assertEqual(fin["status"], "ready_for_merge")
        self.assertTrue(fin["alreadyCommitted"])
        self.assertEqual(fin["commitSha"], rebased_head)

        # Plain push fails with lease hint; --force-with-lease updates remote safely
        plain_push = run_factory_git(["push", "--repo", str(self.repo), "--task", "RES-1"], check=False)
        self.assertNotEqual(plain_push.returncode, 0)
        self.assertIn("--force-with-lease", plain_push.stderr)

        lease_push = json.loads(
            run_factory_git(["push", "--repo", str(self.repo), "--task", "RES-1", "--force-with-lease"]).stdout
        )
        self.assertTrue(lease_push["pushed"])
        self.assertTrue(lease_push["forceWithLease"])

        # Also verify unfinished merge is refused by finish, and completed local merge passes finish + plain push
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b  # main2\n", encoding="utf-8")
        run_git(["add", "app.py"], self.repo)
        run_git(["commit", "-qm", "main2"], self.repo)
        run_git(["push", "-q", "origin", "main"], self.repo)

        (wt / "app.py").write_text("def add(a, b):\n    return a + b  # feature2\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "RES-1"])
        run_factory_git(["push", "--repo", str(self.repo), "--task", "RES-1"])

        run_git(["fetch", "origin", "main"], wt)
        mg = subprocess.run(["git", "merge", "--no-edit", "origin/main"], cwd=str(wt), capture_output=True, text=True)
        self.assertNotEqual(mg.returncode, 0)
        mid_mg_fin = run_factory_git(["finish", "--repo", str(self.repo), "--task", "RES-1"], check=False)
        self.assertNotEqual(mid_mg_fin.returncode, 0)
        self.assertIn("unfinished merge", mid_mg_fin.stderr)

        (wt / "app.py").write_text("def add(a, b):\n    return a + b  # merged2\n", encoding="utf-8")
        run_git(["add", "app.py"], wt)
        subprocess.run(
            ["git", "commit", "--no-edit"],
            cwd=str(wt),
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_EDITOR": "true"},
        )
        fin_mg = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "RES-1"]).stdout)
        self.assertEqual(fin_mg["status"], "ready_for_merge")
        self.assertTrue(fin_mg["alreadyCommitted"])
        pushed_mg = json.loads(run_factory_git(["push", "--repo", str(self.repo), "--task", "RES-1"]).stdout)
        self.assertTrue(pushed_mg["pushed"])

    def test_close_merged_pr_syncs_local_target_from_origin_and_preserves_dirty_main_checkout(self) -> None:
        origin = self._setup_origin()

        # Case 1: PR merged on remote (via separate clone) while local main is still behind
        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "SYNC-1", "--title", "Remote PR"]).stdout)
        wt1 = Path(t1["worktreePath"])
        (wt1 / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef remote_ok():\n    return 1\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "SYNC-1"])
        run_factory_git(["push", "--repo", str(self.repo), "--task", "SYNC-1"])

        # Simulate GitHub squash-merge on origin/main from a separate clone
        remote_clone = self.base / "remote_clone"
        run_git(["clone", "-q", str(origin), str(remote_clone)], self.base)
        run_git(["config", "user.name", "Test"], remote_clone)
        run_git(["config", "user.email", "test@example.com"], remote_clone)
        run_git(["merge", "-q", "--squash", f"origin/{t1['branch']}"], remote_clone)
        run_git(["commit", "-qm", "Squash PR #1"], remote_clone)
        run_git(["push", "-q", "origin", "main"], remote_clone)
        remote_main_sha = run_git(["rev-parse", "HEAD"], remote_clone).stdout.strip()

        closed1 = json.loads(
            run_factory_git(
                ["close", "--repo", str(self.repo), "--task", "SYNC-1", "--outcome", "merged-pr", "--pr", "https://example/pr/1"]
            ).stdout
        )
        self.assertEqual(closed1["status"], "merged")
        self.assertTrue(closed1["targetSynced"])
        self.assertFalse(wt1.exists())
        self.assertEqual(run_git(["rev-parse", "main"], self.repo).stdout.strip(), remote_main_sha)

        # Case 2: Main checkout has uncommitted edits; merged-pr still closes safely without clobbering main checkout
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "SYNC-2", "--title", "Dirty main"]).stdout)
        wt2 = Path(t2["worktreePath"])
        (wt2 / "second.py").write_text("Y = 2\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "SYNC-2"])
        run_factory_git(["push", "--repo", str(self.repo), "--task", "SYNC-2"])

        run_git(["fetch", "-q", "origin"], remote_clone)
        run_git(["merge", "-q", "--squash", f"origin/{t2['branch']}"], remote_clone)
        run_git(["commit", "-qm", "Squash PR #2"], remote_clone)
        run_git(["push", "-q", "origin", "main"], remote_clone)

        (self.repo / "local_note.txt").write_text("keep me untouched\n", encoding="utf-8")
        closed2 = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "SYNC-2", "--outcome", "merged-pr"]).stdout
        )
        self.assertEqual(closed2["status"], "merged")
        self.assertFalse(closed2["targetSynced"])
        self.assertFalse(wt2.exists())
        self.assertEqual((self.repo / "local_note.txt").read_text(encoding="utf-8"), "keep me untouched\n")

    def test_cli_repo_resolution_prevents_stray_lock_dirs_and_supports_omit_or_worktree_cwd(self) -> None:
        # Non-existent repo name outside matching repo fails fast and never creates stray `<cwd>/<name>/.factory`
        bad = run_factory_git(["start", "--repo", "no-such-repo", "--task", "BAD-1", "--title", "Bad"], cwd=self.repo, check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertFalse((self.repo / "no-such-repo").exists())

        # Bare repo name matching current repo resolves cleanly without creating `<repo>/<repo>/.factory`
        st_bare = json.loads(run_factory_git(["status", "--repo", self.repo.name], cwd=self.repo).stdout)
        self.assertEqual(Path(st_bare["repo"]).resolve(), self.repo.resolve())
        self.assertFalse((self.repo / self.repo.name).exists())

        # Omitting --repo from inside main repo or inside a task worktree resolves to main_repo
        t = json.loads(run_factory_git(["start", "--task", "OMIT-1", "--title", "Omit Repo"], cwd=self.repo).stdout)
        wt = Path(t["worktreePath"]).resolve()
        self.assertEqual(t["branch"], "factory/OMIT-1-omit-repo")
        st_from_wt = json.loads(run_factory_git(["status"], cwd=wt).stdout)
        self.assertEqual(Path(st_from_wt["repo"]).resolve(), self.repo.resolve())
        self.assertEqual(len(st_from_wt["tasks"]), 1)

    def test_task_slug_avoids_duplicate_suffixes_and_non_ascii_placeholder(self) -> None:
        cases = [
            ("560", "fix auth", "560-fix-auth"),
            ("issue-750", "Issue 750", "issue-750"),
            ("issue-750", "Issue 750 action plan", "issue-750-action-plan"),
            ("issue-42", "検索改善", "issue-42"),
            ("avatar-voice-mvp-s1-2d-foundation", "S1 2D foundation", "avatar-voice-mvp-s1-2d-foundation"),
            ("fix-admin-documents-middleware", "documents middleware", "fix-admin-documents-middleware"),
        ]
        for task_id, title, expected in cases:
            with self.subTest(task_id=task_id, title=title):
                self.assertEqual(tasks.task_slug(task_id, title), expected)

        t = json.loads(
            run_factory_git(
                ["start", "--repo", str(self.repo), "--task", "avatar-voice-mvp-s1-2d-foundation", "--title", "S1 2D foundation"]
            ).stdout
        )
        self.assertEqual(t["branch"], "factory/avatar-voice-mvp-s1-2d-foundation")
        self.assertEqual(Path(t["worktreePath"]).name, "avatar-voice-mvp-s1-2d-foundation")

    def test_config_show_set_and_init_existing_guard(self) -> None:
        # Existing factory.json rejects config flags on `init` instead of silently ignoring them
        bad_init = run_factory_git(["init", str(self.repo), "--check", "pytest -q"], check=False)
        self.assertNotEqual(bad_init.returncode, 0)
        # Re-wiring without config flags remains idempotent
        rewire = json.loads(run_factory_git(["init", str(self.repo)]).stdout)
        self.assertEqual(rewire["status"], "initialized")

        # `config set` validates and updates checks, preMergeChecks, protectedBranches, and preview
        updated = json.loads(
            run_factory_git(
                [
                    "config",
                    "set",
                    "--add-check",
                    "pnpm typecheck",
                    "--add-check",
                    "pnpm test",
                    "--add-pre-merge-check",
                    "pnpm build",
                    "--add-protected-branch",
                    "main",
                    "--preview-json",
                    '{"domain":"demo.localhost","services":{"web":{"env":"PORT","portRange":[3300,3310]}}}',
                ],
                cwd=self.repo,
            ).stdout
        )
        self.assertEqual(updated["config"]["checks"][-2:], ["pnpm typecheck", "pnpm test"])
        self.assertEqual(updated["config"]["preMergeChecks"], ["pnpm build"])
        self.assertEqual(updated["config"]["protectedBranches"], ["main"])
        self.assertEqual(updated["config"]["preview"]["domain"], "demo.localhost")

        shown = json.loads(run_factory_git(["config", "show"], cwd=self.repo).stdout)
        self.assertEqual(shown["config"]["checks"][-2:], ["pnpm typecheck", "pnpm test"])

        removed = json.loads(
            run_factory_git(
                ["config", "set", "--remove-check", "pnpm typecheck", "--clear-pre-merge-checks", "--autonomy", "auto"],
                cwd=self.repo,
            ).stdout
        )
        self.assertNotIn("pnpm typecheck", removed["config"]["checks"])
        self.assertIn("pnpm test", removed["config"]["checks"])
        self.assertNotIn("preMergeChecks", removed["config"])
        self.assertEqual(removed["autonomy"], "auto")

    def test_land_local_fast_path_and_non_ancestor_forces_merge_check(self) -> None:
        counter = self.repo / ".counter.txt"
        check_cmd = (
            f'python3 -c "from pathlib import Path; p=Path({str(counter)!r}); '
            'p.write_text(str(int(p.read_text())+1 if p.exists() else 1))"'
        )
        run_factory_git(["config", "set", "--repo", str(self.repo), "--add-check", check_cmd])

        # Task A starts from current main, finishes with full checks, and lands via Fast-Path (0 extra check runs).
        ta = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-FP-A", "--title", "fast path A"]).stdout)
        wta = Path(ta["worktreePath"])
        (wta / "a.txt").write_text("a\n", encoding="utf-8")
        fin_a = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-FP-A"]).stdout)
        self.assertTrue(fin_a["verifiedFullChecks"])
        self.assertEqual(fin_a["verifiedHeadSha"], fin_a["commitSha"])
        self.assertEqual(int(counter.read_text()), 1)

        # Task B starts from the SAME old main BEFORE Task A lands.
        tb = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-FP-B", "--title", "stale base B"]).stdout)
        wtb = Path(tb["worktreePath"])
        (wtb / "b.txt").write_text("b\n", encoding="utf-8")

        land_a = json.loads(run_factory_git(["land", "--repo", str(self.repo), "--task", "T-FP-A"]).stdout)
        self.assertTrue(land_a["ok"])
        self.assertEqual(land_a["results"][0]["status"], "landed")
        self.assertEqual(land_a["results"][0]["verification"], "fast-path")
        self.assertEqual(int(counter.read_text()), 1)  # Fast-Path did not re-run checks

        # Task B finishes WITHOUT rebasing after Task A already moved main -> main is NOT an ancestor of B's HEAD.
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-FP-B"])
        self.assertEqual(int(counter.read_text()), 2)

        land_b = json.loads(run_factory_git(["land", "--repo", str(self.repo), "--task", "T-FP-B"]).stdout)
        self.assertTrue(land_b["ok"])
        self.assertEqual(land_b["results"][0]["status"], "landed")
        self.assertEqual(land_b["results"][0]["verification"], "merged-check")
        self.assertEqual(int(counter.read_text()), 3)  # Merged check ran once on combined tree

    def test_land_blocks_semantic_conflict_and_restores_branch_cleanly(self) -> None:
        (self.repo / "calc.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        (self.repo / "test_calc.py").write_text(
            "import unittest\nfrom calc import greet\nclass T(unittest.TestCase):\n    def test_g(self): self.assertEqual(greet(), 'hi')\n",
            encoding="utf-8",
        )
        run_git(["add", "calc.py", "test_calc.py"], self.repo)
        run_git(["commit", "-m", "add calc"], self.repo)
        run_factory_git(
            [
                "config",
                "set",
                "--repo",
                str(self.repo),
                "--clear-checks",
                "--add-pre-merge-check",
                "python3 -m unittest discover -s . -p 'test_*.py' -q",
            ]
        )

        # Task 1 changes greet() signature + updates test_calc.py
        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-SEM-1", "--title", "sig change"]).stdout)
        wt1 = Path(t1["worktreePath"])
        (wt1 / "calc.py").write_text("def greet(name):\n    return f'hi {name}'\n", encoding="utf-8")
        (wt1 / "test_calc.py").write_text(
            "import unittest\nfrom calc import greet\nclass T(unittest.TestCase):\n    def test_g(self): self.assertEqual(greet('x'), 'hi x')\n",
            encoding="utf-8",
        )
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-SEM-1"])

        # Task 2 adds a separate file calling old greet() with 0 args (ZERO text conflict with Task 1!)
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-SEM-2", "--title", "new caller"]).stdout)
        wt2 = Path(t2["worktreePath"])
        (wt2 / "test_caller.py").write_text(
            "import unittest\nfrom calc import greet\nclass T2(unittest.TestCase):\n    def test_c(self): self.assertEqual(greet(), 'hi')\n",
            encoding="utf-8",
        )
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-SEM-2"])

        # Land both serially: T-SEM-1 lands, T-SEM-2 fails semantic check after clean temporary merge!
        res = run_factory_git(["land", "--repo", str(self.repo), "--task", "T-SEM-1", "--task", "T-SEM-2"], check=False)
        self.assertEqual(res.returncode, 1)
        payload = json.loads(res.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["results"][0]["status"], "landed")
        self.assertEqual(payload["results"][1]["status"], "check_failed")
        self.assertEqual(payload["results"][1]["failedStage"], "preMergeCheck")

        # Main must NOT contain broken test_caller.py, and T-SEM-2 worktree must be cleanly restored on its branch.
        self.assertFalse((self.repo / "test_caller.py").exists())
        cur_branch = run_git(["branch", "--show-current"], wt2).stdout.strip()
        self.assertEqual(cur_branch, t2["branch"])
        self.assertEqual(run_git(["status", "--porcelain"], wt2).stdout.strip(), "")
        self.assertNotIn("landingRecovery", tasks.load_tasks(self.repo)["T-SEM-2"])

    def test_land_multi_task_skips_conflict_and_lands_remaining(self) -> None:
        (self.repo / "shared.txt").write_text("base\n", encoding="utf-8")
        run_git(["add", "shared.txt"], self.repo)
        run_git(["commit", "-m", "add shared"], self.repo)

        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-C1", "--title", "c1"]).stdout)
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-C2", "--title", "c2"]).stdout)
        t3 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-C3", "--title", "c3"]).stdout)

        (Path(t1["worktreePath"]) / "shared.txt").write_text("from t1\n", encoding="utf-8")
        (Path(t2["worktreePath"]) / "shared.txt").write_text("from t2\n", encoding="utf-8")
        (Path(t3["worktreePath"]) / "independent.txt").write_text("from t3\n", encoding="utf-8")

        for tid in ("T-C1", "T-C2", "T-C3"):
            run_factory_git(["finish", "--repo", str(self.repo), "--task", tid])

        res = run_factory_git(["land", "--repo", str(self.repo), "--task", "T-C1", "--task", "T-C2", "--task", "T-C3"], check=False)
        self.assertEqual(res.returncode, 1)
        payload = json.loads(res.stdout)
        self.assertEqual([r["status"] for r in payload["results"]], ["landed", "conflict", "landed"])
        self.assertIn("shared.txt", payload["results"][1]["conflictFiles"])
        self.assertEqual(payload["summary"]["landed"], 2)
        self.assertEqual(payload["summary"]["conflict"], 1)
        self.assertTrue((self.repo / "independent.txt").is_file())

    def test_land_sigkill_recovery_and_active_land_lock_guard(self) -> None:
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-REC", "--title", "recover"]).stdout)
        wt = Path(t["worktreePath"])
        (wt / "r.txt").write_text("ok\n", encoding="utf-8")
        fin = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-REC"]).stdout)
        orig_sha = fin["commitSha"]

        # Simulate interrupted `land`: detached HEAD + landingRecovery marker in tasks.json
        run_git(["checkout", "--detach", orig_sha], wt)
        all_tasks = tasks.load_tasks(self.repo)
        all_tasks["T-REC"]["landingRecovery"] = {"branch": t["branch"], "headSha": orig_sha, "startedAt": "2026-12-31T00:00:00+00:00"}
        tasks.save_tasks(self.repo, all_tasks)

        # While another process holds land.lock, finish must fail fast and NOT disturb the detached worktree.
        with layout.land_lock(self.repo):
            blocked = run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-REC"], check=False)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("active `factory-git land`", blocked.stderr + blocked.stdout)
            self.assertEqual(run_git(["branch", "--show-current"], wt).stdout.strip(), "")

        # Once land.lock is released (process dead), land --dry-run auto-recovers back to branch and clears marker.
        dry = json.loads(run_factory_git(["land", "--repo", str(self.repo), "--task", "T-REC", "--dry-run"]).stdout)
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["results"][0]["status"], "verified")
        self.assertEqual(run_git(["branch", "--show-current"], wt).stdout.strip(), t["branch"])
        self.assertNotIn("landingRecovery", tasks.load_tasks(self.repo)["T-REC"])

    def test_land_blocks_active_preview_ports_ipv4_and_ipv6(self) -> None:
        import socket

        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-PV", "--title", "preview check"]).stdout)
        wt = Path(t["worktreePath"])
        (wt / "pv.txt").write_text("v1\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-PV"])

        # Advance main so Fast-Path does not trigger and Step C preview check runs.
        (self.repo / "other.txt").write_text("main advance\n", encoding="utf-8")
        run_git(["add", "other.txt"], self.repo)
        run_git(["commit", "-m", "advance main"], self.repo)

        # Test IPv4 listener and (when supported) IPv6 ::1 listener.
        families = [(socket.AF_INET, "127.0.0.1")]
        try:
            s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            s6.bind(("::1", 0))
            s6.close()
            families.append((socket.AF_INET6, "::1"))
        except OSError:
            pass

        for fam, host in families:
            with self.subTest(host=host):
                srv = socket.socket(fam, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind((host, 0))
                srv.listen(1)
                port = srv.getsockname()[1]
                try:
                    all_tasks = tasks.load_tasks(self.repo)
                    all_tasks["T-PV"]["preview"] = {"ports": {"web": port}}
                    tasks.save_tasks(self.repo, all_tasks)

                    blocked = run_factory_git(["land", "--repo", str(self.repo), "--task", "T-PV", "--dry-run"], check=False)
                    self.assertEqual(blocked.returncode, 1)
                    payload = json.loads(blocked.stdout)
                    self.assertEqual(payload["results"][0]["status"], "blocked_active_preview")
                    self.assertIn(port, payload["results"][0]["activePreviewPorts"])

                    allowed = json.loads(
                        run_factory_git(
                            ["land", "--repo", str(self.repo), "--task", "T-PV", "--dry-run", "--ignore-active-preview"]
                        ).stdout
                    )
                    self.assertTrue(allowed["ok"])
                    self.assertEqual(allowed["results"][0]["status"], "verified")
                finally:
                    srv.close()

    def test_land_pr_preflight_guards_and_merges_without_delete_branch(self) -> None:
        bare = self.base / "origin.git"
        run_git(["init", "--bare", str(bare)], self.base)
        run_git(["remote", "add", "origin", str(bare)], self.repo)
        run_git(["push", "-u", "origin", "main"], self.repo)
        run_factory_git(["config", "set", "--repo", str(self.repo), "--add-protected-branch", "release"])

        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-PR", "--title", "pr land"]).stdout)
        wt = Path(t["worktreePath"])
        (wt / "pr_file.txt").write_text("hello\n", encoding="utf-8")
        fin = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-PR"]).stdout)
        run_factory_git(["push", "--repo", str(self.repo), "--task", "T-PR"])
        head_sha = fin["commitSha"]

        all_tasks = tasks.load_tasks(self.repo)
        all_tasks["T-PR"]["pr"] = "https://github.com/example/repo/pull/42"
        tasks.save_tasks(self.repo, all_tasks)

        shim_dir = self.base / "bin"
        shim_dir.mkdir()
        gh_log = self.base / "gh_args.log"
        gh_state = self.base / "gh_state.json"
        gh_script = shim_dir / "gh"
        gh_script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys\n"
            f"log_path = {str(gh_log)!r}\n"
            f"state_path = {str(gh_state)!r}\n"
            f"bare = {str(bare)!r}\n"
            "args = sys.argv[1:]\n"
            "with open(log_path, 'a') as f: f.write(json.dumps(args) + '\\n')\n"
            "st = json.loads(open(state_path).read())\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    print(json.dumps(st['view']))\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['pr', 'merge']:\n"
            "    if '--delete-branch' in args:\n"
            "        sys.stderr.write('unexpected --delete-branch flag')\n"
            "        sys.exit(2)\n"
            "    if '--match-head-commit' not in args:\n"
            "        sys.stderr.write('missing --match-head-commit flag')\n"
            "        sys.exit(3)\n"
            "    idx = args.index('--match-head-commit')\n"
            "    if idx + 1 >= len(args) or args[idx + 1] != st['mergeTargetSha']:\n"
            "        sys.stderr.write('mismatched --match-head-commit sha')\n"
            "        sys.exit(4)\n"
            "    if st.get('updateOrigin', True):\n"
            "        subprocess.run(['git', '--git-dir', bare, 'update-ref', 'refs/heads/main', st['mergeTargetSha']], check=True)\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        gh_script.chmod(0o755)
        env = {**os.environ, "PATH": f"{shim_dir}:{os.environ.get('PATH', '')}"}

        # 1) Protected base branch on PR is rejected in Step 1 before checks/merge.
        gh_state.write_text(
            json.dumps({"view": {"state": "OPEN", "isDraft": False, "baseRefName": "release", "headRefOid": head_sha}, "mergeTargetSha": head_sha}),
            encoding="utf-8",
        )
        p_prot = subprocess.run(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-PR"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(p_prot.returncode, 1)
        self.assertEqual(json.loads(p_prot.stdout)["results"][0]["status"], "blocked_protected_target")

        # 2) Diverged PR headRefOid is rejected in Step 1.
        gh_state.write_text(
            json.dumps({"view": {"state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": "0" * 40}, "mergeTargetSha": head_sha}),
            encoding="utf-8",
        )
        p_div = subprocess.run(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-PR"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(p_div.returncode, 1)
        self.assertEqual(json.loads(p_div.stdout)["results"][0]["status"], "blocked_remote_diverged")

        # 2b) Draft PR is rejected in Step 1.
        gh_state.write_text(
            json.dumps({"view": {"state": "OPEN", "isDraft": True, "baseRefName": "main", "headRefOid": head_sha}, "mergeTargetSha": head_sha}),
            encoding="utf-8",
        )
        p_draft = subprocess.run(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-PR"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(p_draft.returncode, 1)
        self.assertEqual(json.loads(p_draft.stdout)["results"][0]["status"], "blocked_pr_draft")

        # 3) If gh pr merge succeeds but local close detects loss, report merged_close_failed without retrying merge.
        gh_state.write_text(
            json.dumps(
                {
                    "view": {
                        "state": "OPEN",
                        "isDraft": False,
                        "baseRefName": "main",
                        "headRefOid": head_sha,
                        "mergeCommit": {"oid": head_sha},
                    },
                    "mergeTargetSha": head_sha,
                    "updateOrigin": False,
                }
            ),
            encoding="utf-8",
        )
        p_cf = subprocess.run(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-PR"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(p_cf.returncode, 1)
        self.assertEqual(json.loads(p_cf.stdout)["results"][0]["status"], "merged_close_failed")
        merge_calls = [ln for ln in gh_log.read_text(encoding="utf-8").splitlines() if '"merge"' in ln]
        self.assertEqual(len(merge_calls), 1)

        # 4) Clean PR land succeeds without --delete-branch, closes task, and deletes remote branch.
        gh_state.write_text(
            json.dumps(
                {
                    "view": {
                        "state": "OPEN",
                        "isDraft": False,
                        "baseRefName": "main",
                        "headRefOid": head_sha,
                        "mergeCommit": {"oid": head_sha},
                    },
                    "mergeTargetSha": head_sha,
                    "updateOrigin": True,
                }
            ),
            encoding="utf-8",
        )
        p_ok = subprocess.run(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-PR"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        out = json.loads(p_ok.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["results"][0]["status"], "landed")
        self.assertEqual(out["results"][0]["verification"], "fast-path")
        self.assertEqual(out["results"][0]["mergeSha"], head_sha)
        self.assertFalse(wt.exists())
        ls_rem = run_git(["ls-remote", "--heads", str(bare), t["branch"]], self.repo).stdout.strip()
        self.assertEqual(ls_rem, "")

    def test_land_local_dirty_main_repo_and_opt_in_flaky_retry(self) -> None:
        (self.repo / "tracked.txt").write_text("v0\n", encoding="utf-8")
        run_git(["add", "tracked.txt"], self.repo)
        run_git(["commit", "-m", "add tracked"], self.repo)

        flag = self.base / "flaky.flag"
        flaky_cmd = (
            f'python3 -c "import sys; from pathlib import Path; p=Path({str(flag)!r}); '
            'first = not p.exists(); p.write_text(\'1\'); sys.exit(1 if first else 0)"'
        )
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-FLK", "--title", "flaky"]).stdout)
        wt = Path(t["worktreePath"])
        (wt / "f.txt").write_text("f\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-FLK"])

        # Advance main + add flaky check so Step C runs
        (self.repo / "m2.txt").write_text("m2\n", encoding="utf-8")
        run_git(["add", "m2.txt"], self.repo)
        run_git(["commit", "-m", "advance main"], self.repo)
        run_factory_git(["config", "set", "--repo", str(self.repo), "--add-check", flaky_cmd])

        # Dirty tracked file in main checkout blocks local land before checks run.
        (self.repo / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        dirty_res = run_factory_git(["land", "--repo", str(self.repo), "--task", "T-FLK"], check=False)
        self.assertEqual(dirty_res.returncode, 1)
        self.assertEqual(json.loads(dirty_res.stdout)["results"][0]["status"], "blocked_dirty_main_repo")
        self.assertFalse(flag.exists())  # Checks never ran!
        (self.repo / "tracked.txt").write_text("v0\n", encoding="utf-8")

        # Default retry=0 fails on first attempt
        fail0 = run_factory_git(["land", "--repo", str(self.repo), "--task", "T-FLK"], check=False)
        self.assertEqual(fail0.returncode, 1)
        self.assertEqual(json.loads(fail0.stdout)["results"][0]["status"], "check_failed")

        # Reset flag and run with --retry-failed-check 1 -> succeeds and records flakyRetries
        flag.unlink()
        ok1 = json.loads(
            run_factory_git(["land", "--repo", str(self.repo), "--task", "T-FLK", "--retry-failed-check", "1"]).stdout
        )
        self.assertTrue(ok1["ok"])
        self.assertEqual(ok1["results"][0]["status"], "landed")
        self.assertEqual(len(ok1["results"][0]["flakyRetries"]), 1)

    def test_close_respects_active_land_lock_and_recovers_stale_landing_state(self) -> None:
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-CL-REC", "--title", "close rec"]).stdout)
        wt = Path(t["worktreePath"])
        (wt / "c.txt").write_text("c\n", encoding="utf-8")
        fin = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-CL-REC"]).stdout)
        orig_sha = fin["commitSha"]

        # Simulate interrupted `land`: detached HEAD + landingRecovery marker
        run_git(["checkout", "--detach", orig_sha], wt)
        all_tasks = tasks.load_tasks(self.repo)
        all_tasks["T-CL-REC"]["landingRecovery"] = {"branch": t["branch"], "headSha": orig_sha, "startedAt": "2026-12-31T00:00:00+00:00"}
        tasks.save_tasks(self.repo, all_tasks)

        # While land.lock is held, close must fail fast and leave detached worktree untouched.
        with layout.land_lock(self.repo):
            blocked = run_factory_git(["close", "--repo", str(self.repo), "--task", "T-CL-REC", "--outcome", "merged-local"], check=False)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("active `factory-git land`", blocked.stderr + blocked.stdout)
            self.assertTrue(wt.exists())

        # Once land.lock is free, close recovers detached HEAD and merges cleanly.
        closed = json.loads(run_factory_git(["close", "--repo", str(self.repo), "--task", "T-CL-REC", "--outcome", "merged-local"]).stdout)
        self.assertEqual(closed["status"], "merged")
        self.assertFalse(wt.exists())
        self.assertTrue((self.repo / "c.txt").is_file())

    def test_land_local_blocks_if_task_branch_moves_during_verification(self) -> None:
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-HM", "--title", "head move"]).stdout)
        wt = Path(t["worktreePath"])
        (wt / "hm.txt").write_text("v1\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-HM"])

        # Advance main so Step C runs; during Step C, a check command secretly advances refs/heads/<branch> to a new commit.
        (self.repo / "adv.txt").write_text("adv\n", encoding="utf-8")
        run_git(["add", "adv.txt"], self.repo)
        run_git(["commit", "-m", "advance main"], self.repo)

        branch = t["branch"]
        mutate_cmd = (
            f"python3 -c \"import subprocess; "
            f"tree = subprocess.check_output(['git', 'rev-parse', '{branch}^{{tree}}'], text=True).strip(); "
            f"parent = subprocess.check_output(['git', 'rev-parse', '{branch}'], text=True).strip(); "
            f"new_sha = subprocess.check_output(['git', 'commit-tree', tree, '-p', parent, '-m', 'sneaky'], text=True).strip(); "
            f"subprocess.check_call(['git', 'update-ref', 'refs/heads/{branch}', new_sha])\""
        )
        run_factory_git(["config", "set", "--repo", str(self.repo), "--add-check", mutate_cmd])

        res = run_factory_git(["land", "--repo", str(self.repo), "--task", "T-HM"], check=False)
        self.assertEqual(res.returncode, 1)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["results"][0]["status"], "blocked_head_moved")
        self.assertFalse((self.repo / "hm.txt").exists())

    def test_land_pr_non_origin_remote_and_missing_gh_and_bool_retry_config(self) -> None:
        bare = self.base / "upstream.git"
        run_git(["init", "--bare", str(bare)], self.base)
        run_git(["remote", "add", "upstream", str(bare)], self.repo)
        run_git(["push", "-u", "upstream", "main"], self.repo)

        # Also test bool retryFailedCheck in factory.json is ignored (treated as 0, not 1)
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["land"] = {"retryFailedCheck": True}
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-UP1", "--title", "up1"]).stdout)
        wt1 = Path(t1["worktreePath"])
        (wt1 / "up1.txt").write_text("up1\n", encoding="utf-8")
        fin1 = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-UP1"]).stdout)
        run_factory_git(["push", "--repo", str(self.repo), "--task", "T-UP1", "--remote", "upstream"])
        head1 = fin1["commitSha"]

        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-UP2", "--title", "up2"]).stdout)
        wt2 = Path(t2["worktreePath"])
        (wt2 / "up2.txt").write_text("up2\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-UP2"])

        all_tasks = tasks.load_tasks(self.repo)
        all_tasks["T-UP1"]["pr"] = "https://github.com/example/repo/pull/99"
        tasks.save_tasks(self.repo, all_tasks)

        # Missing `gh` on PATH returns structured JSON error (not FileNotFoundError) AND still lands local T-UP2!
        empty_bin = self.base / "empty_bin"
        empty_bin.mkdir()
        git_dir = str(Path(os.path.realpath(subprocess.check_output(["which", "git"], text=True).strip())).parent)
        py_dir = str(Path(sys.executable).resolve().parent)
        env_no_gh = {**os.environ, "PATH": f"{empty_bin}:{py_dir}:{git_dir}"}
        if shutil.which("gh", path=env_no_gh["PATH"]) is None:
            p_nogh = subprocess.run(
                [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-UP1", "--task", "T-UP2", "--remote", "upstream"],
                capture_output=True,
                text=True,
                env=env_no_gh,
            )
            self.assertEqual(p_nogh.returncode, 1)
            payload_nogh = json.loads(p_nogh.stdout)
            self.assertEqual(payload_nogh["results"][0]["status"], "error")
            self.assertIn("gh", payload_nogh["results"][0]["detail"])
            self.assertEqual(payload_nogh["results"][1]["status"], "landed")

        # Now land T-UP1 via non-origin remote `upstream` with fake `gh` shim
        shim_dir = self.base / "shim_up"
        shim_dir.mkdir()
        gh_script = shim_dir / "gh"
        gh_script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, subprocess, sys\n"
            f"bare = {str(bare)!r}\n"
            f"head = {head1!r}\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    print(json.dumps({'state': 'OPEN', 'isDraft': False, 'baseRefName': 'main', 'headRefOid': head, 'mergeCommit': {'oid': head}}))\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['pr', 'merge']:\n"
            "    subprocess.run(['git', '--git-dir', bare, 'update-ref', 'refs/heads/main', head], check=True)\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        gh_script.chmod(0o755)
        env_up = {**os.environ, "PATH": f"{shim_dir}:{os.environ.get('PATH', '')}"}
        p_up = subprocess.run(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-UP1", "--remote", "upstream"],
            capture_output=True,
            text=True,
            env=env_up,
        )
        self.assertEqual(p_up.returncode, 0, p_up.stdout + p_up.stderr)
        out_up = json.loads(p_up.stdout)
        self.assertEqual(out_up["results"][0]["status"], "landed")
        self.assertFalse(wt1.exists())

    def test_land_preserves_tracked_hook_wiring_and_gpgsign_and_case_insensitive_protected(self) -> None:
        # 1) Tracked .codex/hooks.json in repo must retain factory-hook wiring after Step C checkout --force
        (self.repo / ".codex").mkdir(exist_ok=True)
        (self.repo / ".codex" / "hooks.json").write_text('{"description":"project","hooks":{}}\n', encoding="utf-8")
        run_git(["add", "-f", ".codex/hooks.json"], self.repo)
        run_git(["commit", "-m", "track codex hooks"], self.repo)

        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-WIR", "--title", "wiring"]).stdout)
        wt = Path(t["worktreePath"])
        self.assertIn("factory-hook", (wt / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        (wt / "w.txt").write_text("w\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-WIR"])

        # Advance main so Step C runs
        (self.repo / "adv_w.txt").write_text("adv\n", encoding="utf-8")
        run_git(["add", "adv_w.txt"], self.repo)
        run_git(["commit", "-m", "advance main"], self.repo)

        # 2) Global commit.gpgsign=true + failing gpg.program must NOT break Step C temporary merge
        fake_gitconfig = self.base / "gpg.gitconfig"
        fake_gitconfig.write_text("[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n", encoding="utf-8")
        env_gpg = {**os.environ, "GIT_CONFIG_GLOBAL": str(fake_gitconfig)}
        res_dry = subprocess.run(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-WIR", "--dry-run"],
            capture_output=True,
            text=True,
            env=env_gpg,
        )
        self.assertEqual(res_dry.returncode, 0, res_dry.stdout + res_dry.stderr)
        self.assertEqual(json.loads(res_dry.stdout)["results"][0]["status"], "verified")
        self.assertIn("factory-hook", (wt / ".codex" / "hooks.json").read_text(encoding="utf-8"))

        # 3) Case-insensitive `--into Main` must still be blocked when protectedBranches includes `main`
        # (Explicitly set core.ignorecase=true so this also tests the casefold guard deterministically on Linux CI.)
        run_git(["config", "core.ignorecase", "true"], self.repo)
        run_factory_git(["config", "set", "--repo", str(self.repo), "--add-protected-branch", "main"])
        res_case = run_factory_git(["land", "--repo", str(self.repo), "--task", "T-WIR", "--into", "Main"], check=False)
        self.assertEqual(res_case.returncode, 1)
        self.assertEqual(json.loads(res_case.stdout)["results"][0]["status"], "blocked_protected_target")

        # 4) Recovery after interrupted land also rewires tracked .codex/hooks.json
        run_git(["checkout", "--force", "--detach", run_git(["rev-parse", "HEAD"], wt).stdout.strip()], wt)
        self.assertNotIn("factory-hook", (wt / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        all_t = tasks.load_tasks(self.repo)
        all_t["T-WIR"]["landingRecovery"] = {"branch": t["branch"], "headSha": all_t["T-WIR"]["commitSha"], "startedAt": "2026-12-31T00:00:00+00:00"}
        tasks.save_tasks(self.repo, all_t)
        rec_dry = json.loads(
            run_factory_git(["land", "--repo", str(self.repo), "--task", "T-WIR", "--into", "main", "--dry-run"], check=False).stdout
        )
        # Clear protected main to run recovery dry-run
        run_factory_git(["config", "set", "--repo", str(self.repo), "--remove-protected-branch", "main"])
        rec_dry = json.loads(run_factory_git(["land", "--repo", str(self.repo), "--task", "T-WIR", "--dry-run"]).stdout)
        self.assertEqual(rec_dry["results"][0]["status"], "verified")
        self.assertIn("factory-hook", (wt / ".codex" / "hooks.json").read_text(encoding="utf-8"))

        # 5) Non-conflict temporary merge failure returns `error` (not `conflict`)
        orig_run = tasks._run

        def _fail_temp_merge(cmd, cwd, check=True, env=None):
            if len(cmd) >= 2 and cmd[0] == "git" and "merge" in cmd and "--no-ff" in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: simulated non-conflict merge failure\n")
            return orig_run(cmd, cwd, check=check, env=env)

        with mock.patch.object(tasks, "_run", side_effect=_fail_temp_merge):
            code_err, res_err = tasks.land_tasks(self.repo, ["T-WIR"], dry_run=True)
        self.assertEqual(code_err, 1)
        self.assertEqual(res_err["results"][0]["status"], "error")
        self.assertIn("simulated non-conflict merge failure", res_err["results"][0]["detail"])

    def test_land_fast_path_requires_full_checks_and_matching_check_config(self) -> None:
        # 1) finish --check override sets verifiedFullChecks=False -> land must run merged-check even when ancestor matches!
        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-OVR", "--title", "override"]).stdout)
        wt1 = Path(t1["worktreePath"])
        (wt1 / "o.txt").write_text("o\n", encoding="utf-8")
        fin1 = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-OVR", "--check", "true"]).stdout)
        self.assertFalse(fin1["verifiedFullChecks"])
        dry1 = json.loads(run_factory_git(["land", "--repo", str(self.repo), "--task", "T-OVR", "--dry-run"]).stdout)
        self.assertEqual(dry1["results"][0]["verification"], "merged-check")

        # 2) Same ancestor & same HEAD, but new check added to factory.json after finish -> must run merged-check!
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-CFG", "--title", "cfg drift"]).stdout)
        wt2 = Path(t2["worktreePath"])
        (wt2 / "c2.txt").write_text("c2\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-CFG"])
        run_factory_git(["config", "set", "--repo", str(self.repo), "--add-check", "true"])
        dry2 = json.loads(run_factory_git(["land", "--repo", str(self.repo), "--task", "T-CFG", "--dry-run"]).stdout)
        self.assertEqual(dry2["results"][0]["verification"], "merged-check")

    def test_land_base_moved_recheck_and_rebase_recovery(self) -> None:
        # 1) Rebase recovers stale landingRecovery + detached HEAD cleanly
        tr = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-RBR", "--title", "rebase rec"]).stdout)
        wtr = Path(tr["worktreePath"])
        (wtr / "rb.txt").write_text("rb\n", encoding="utf-8")
        fin_r = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-RBR"]).stdout)
        run_git(["checkout", "--detach", fin_r["commitSha"]], wtr)
        all_t = tasks.load_tasks(self.repo)
        all_t["T-RBR"]["landingRecovery"] = {"branch": tr["branch"], "headSha": fin_r["commitSha"], "startedAt": "2026-12-31T00:00:00+00:00"}
        tasks.save_tasks(self.repo, all_t)

        reb = json.loads(run_factory_git(["rebase", "--repo", str(self.repo), "--task", "T-RBR", "--no-fetch"]).stdout)
        self.assertTrue(reb["rebased"])
        self.assertEqual(run_git(["branch", "--show-current"], wtr).stdout.strip(), tr["branch"])
        self.assertNotIn("landingRecovery", tasks.load_tasks(self.repo)["T-RBR"])

        # 2) Base moving twice during Step C triggers Step D recheck and exits with status `base_moved`
        tb = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-BM", "--title", "base move"]).stdout)
        wtb = Path(tb["worktreePath"])
        (wtb / "bm.txt").write_text("bm\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-BM"])

        # Move main once so Step C runs; check command advances main every time Step C executes
        (self.repo / "bm0.txt").write_text("0\n", encoding="utf-8")
        run_git(["add", "bm0.txt"], self.repo)
        run_git(["commit", "-m", "m0"], self.repo)
        bump_cmd = (
            f"python3 -c \"import subprocess; "
            f"tree = subprocess.check_output(['git', '-C', {str(self.repo)!r}, 'rev-parse', 'refs/heads/main^{{tree}}'], text=True).strip(); "
            f"parent = subprocess.check_output(['git', '-C', {str(self.repo)!r}, 'rev-parse', 'refs/heads/main'], text=True).strip(); "
            f"sha = subprocess.check_output(['git', '-C', {str(self.repo)!r}, 'commit-tree', tree, '-p', parent, '-m', 'bump'], text=True).strip(); "
            f"subprocess.check_call(['git', '-C', {str(self.repo)!r}, 'update-ref', 'refs/heads/main', sha])\""
        )
        run_factory_git(["config", "set", "--repo", str(self.repo), "--add-check", bump_cmd])
        bm_res = run_factory_git(["land", "--repo", str(self.repo), "--task", "T-BM"], check=False)
        self.assertEqual(bm_res.returncode, 1)
        self.assertEqual(json.loads(bm_res.stdout)["results"][0]["status"], "base_moved")
        self.assertFalse((self.repo / "bm.txt").exists())

    def test_finish_unrelated_task_succeeds_during_land_and_same_task_never_records_detached_merge(self) -> None:
        started_flag = self.base / "land_stepc_started.flag"
        release_flag = self.base / "land_stepc_release.flag"
        gate_script = self.base / "land_gate.py"
        gate_script.write_text(
            "import time\n"
            "from pathlib import Path\n"
            f"Path({str(started_flag)!r}).write_text('1', encoding='utf-8')\n"
            f"rel = Path({str(release_flag)!r})\n"
            "deadline = time.time() + 10\n"
            "while not rel.exists() and time.time() < deadline:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        gate_cmd = f"{sys.executable} {gate_script}"

        # Task X ready for land; Task Y still open with uncommitted work
        tx = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-LX", "--title", "land X"]).stdout)
        wtx = Path(tx["worktreePath"])
        (wtx / "x.txt").write_text("x\n", encoding="utf-8")
        fin_x = json.loads(run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-LX"]).stdout)

        ty = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-LY", "--title", "finish Y"]).stdout)
        wty = Path(ty["worktreePath"])
        (wty / "y.txt").write_text("y\n", encoding="utf-8")

        # Advance main + add gate_cmd to preMergeChecks so T-LX enters Step C and pauses
        (self.repo / "adv_xy.txt").write_text("adv\n", encoding="utf-8")
        run_git(["add", "adv_xy.txt"], self.repo)
        run_git(["commit", "-m", "advance main"], self.repo)
        run_factory_git(["config", "set", "--repo", str(self.repo), "--add-pre-merge-check", gate_cmd])

        # Start T-LX land --dry-run in background and wait until Step C is active (wtx detached)
        land_proc = subprocess.Popen(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-LX", "--dry-run"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.time() + 10
            while not started_flag.exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_flag.exists(), "land Step C did not start")

            # Launch unrelated T-LY finish AND same-task T-LX finish concurrently while T-LX land holds premerge_lock
            fin_y_proc = subprocess.Popen(
                [str(layout.GIT_BIN), "finish", "--repo", str(self.repo), "--task", "T-LY", "--check", "true"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            fin_x_proc = subprocess.Popen(
                [str(layout.GIT_BIN), "finish", "--repo", str(self.repo), "--task", "T-LX", "--check", "true"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.3)
            # Release land Step C
            release_flag.write_text("go", encoding="utf-8")

            land_out, land_err = land_proc.communicate(timeout=15)
            fy_out, fy_err = fin_y_proc.communicate(timeout=15)
            fx_out, fx_err = fin_x_proc.communicate(timeout=15)

            self.assertEqual(land_proc.returncode, 0, land_out + land_err)
            # Unrelated T-LY finish MUST succeed (not fail due to T-LX land!)
            self.assertEqual(fin_y_proc.returncode, 0, fy_out + fy_err)
            self.assertEqual(tasks.load_tasks(self.repo)["T-LY"]["status"], "ready_for_merge")
            # Same-task T-LX finish launched during Step C is rejected immediately by the active-land guard
            self.assertNotEqual(fin_x_proc.returncode, 0)
            self.assertIn("active `factory-git land`", fx_out + fx_err)
            rec_x = tasks.load_tasks(self.repo)["T-LX"]
            self.assertEqual(rec_x["commitSha"], fin_x["commitSha"])
            self.assertEqual(rec_x["verifiedHeadSha"], fin_x["commitSha"])
        finally:
            release_flag.write_text("go", encoding="utf-8")
            if land_proc.poll() is None:
                land_proc.kill()
                land_proc.wait()

        # Also test `finish` starting BEFORE `land` Step C (so finish passes entry check, then waits on premerge_lock
        # while land detaches/merges/restores T-LX -> finish must record T-LX's branch SHA, never the temp merge SHA).
        started_flag.unlink(missing_ok=True)
        release_flag.unlink(missing_ok=True)
        fin_pre_script = self.base / "fin_pre.py"
        fin_pre_script.write_text(
            "import time\n"
            "from pathlib import Path\n"
            f"st = Path({str(started_flag)!r})\n"
            "deadline = time.time() + 10\n"
            "while not st.exists() and time.time() < deadline:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        fin_early = subprocess.Popen(
            [str(layout.GIT_BIN), "finish", "--repo", str(self.repo), "--task", "T-LX", "--check", f"{sys.executable} {fin_pre_script}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.15)
        land_proc2 = subprocess.Popen(
            [str(layout.GIT_BIN), "land", "--repo", str(self.repo), "--task", "T-LX", "--dry-run"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.time() + 10
            while not started_flag.exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_flag.exists(), "land Step C #2 did not start")
            time.sleep(0.3)
            release_flag.write_text("go", encoding="utf-8")
            l2_out, l2_err = land_proc2.communicate(timeout=15)
            fe_out, fe_err = fin_early.communicate(timeout=15)
            self.assertEqual(land_proc2.returncode, 0, l2_out + l2_err)
            self.assertEqual(fin_early.returncode, 0, fe_out + fe_err)
            rec_x2 = tasks.load_tasks(self.repo)["T-LX"]
            self.assertEqual(rec_x2["commitSha"], fin_x["commitSha"])
            self.assertEqual(rec_x2["verifiedHeadSha"], fin_x["commitSha"])
        finally:
            release_flag.write_text("go", encoding="utf-8")
            for p in (land_proc2, fin_early):
                if p.poll() is None:
                    p.kill()
                    p.wait()

        # Also verify branch recheck inside finish catches a worktree detached outside land
        tz = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-DET", "--title", "det"]).stdout)
        wtz = Path(tz["worktreePath"])
        (wtz / "z.txt").write_text("z\n", encoding="utf-8")
        head_z = run_git(["rev-parse", "HEAD"], wtz).stdout.strip()
        detach_check = f"git -C {str(wtz)!r} checkout --detach {head_z}"
        det_res = run_factory_git(["finish", "--repo", str(self.repo), "--task", "T-DET", "--check", detach_check], check=False)
        self.assertNotEqual(det_res.returncode, 0)
        self.assertIn("detached HEAD", det_res.stderr + det_res.stdout)


if __name__ == "__main__":
    unittest.main()
