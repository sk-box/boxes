#!/usr/bin/env python3
"""Executable specifications for `factory-git` task lifecycle, finish checks, and lossless close."""

from __future__ import annotations

import concurrent.futures
import json
import os
import stat
import subprocess
import sys
import time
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

from factory import tasks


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


if __name__ == "__main__":
    unittest.main()
