#!/usr/bin/env python3
"""Task lifecycle, worktree/branch safety, and git-ops tests."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    CONCIERGE,
    GIT_AGENT,
    WORKER,
    FactoryTestCase,
    _declare,
    _fgit,
    _git,
    _hook,
)


class TestTasksAndGitOps(FactoryTestCase):
    def test_init_uses_info_exclude_and_no_role_or_worktree_config_files(self) -> None:
        # Main repo stays completely clean (C5: always info/exclude, no .gitignore pollution)
        self.assertEqual(_git(["status", "--short"], self.repo).stdout.strip(), "")
        self.assertFalse((self.repo / ".factory" / "role.json").exists())

        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-CLEAN", "--title", "clean"]).stdout)
        wt = Path(t["worktreePath"])
        # Worktree also stays completely clean and has no duplicate role.json / config.json (C4, C5)
        self.assertEqual(_git(["status", "--short", "-uall"], wt).stdout.strip(), "")
        self.assertFalse((wt / ".factory" / "role.json").exists())
        self.assertFalse((wt / ".factory" / "config.json").exists())

        # tasks.json stores pure task state (no nextStep / reviewNextStep / specFirstLine / quota) (C11)
        stored = json.loads((self.repo / ".factory" / "tasks.json").read_text(encoding="utf-8"))["T-CLEAN"]
        for ephemeral in ("nextStep", "reviewNextStep", "specFirstLine", "quota", "cleanedUp", "workCleanedUp"):
            self.assertNotIn(ephemeral, stored)

    def test_e2e_start_finish_close_merged_local_and_protected_branch(self) -> None:
        team = self.base / "team-repo"
        team.mkdir()
        _git(["init", "-b", "main"], team)
        _git(["config", "user.email", "test@example.com"], team)
        _git(["config", "user.name", "Test"], team)
        (team / "README.md").write_text("# team\n", encoding="utf-8")
        _git(["add", "-A"], team)
        _git(["commit", "-m", "init"], team)
        _git(["checkout", "-b", "dev"], team)

        _fgit(["init", str(team), "--default-branch", "dev", "--branch-prefix", "sk-box/", "--protected-branch", "main"])
        _declare(team, "urc", CONCIERGE)
        self.assertEqual(_git(["status", "--short"], team).stdout.strip(), "")

        # SessionStart injects shared role guide + reply principles + repo project-rule
        (team / ".factory" / "project-rule.md").write_text("TEAM GUIDE", encoding="utf-8")
        ss = _hook("SessionStart", {"cwd": str(team)})
        ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("TEAM GUIDE", ss_msg)
        self.assertLess(ss_msg.index("# 窓口（concierge）"), ss_msg.index("# 伝え方（全役割共通）"))
        self.assertLess(ss_msg.index("# 伝え方（全役割共通）"), ss_msg.index("TEAM GUIDE"))
        cc = _hook("SessionStart", {"cwd": str(team), "hook_event_name": "SessionStart", "source": "startup"})
        self.assertEqual(cc["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertEqual(cc["hookSpecificOutput"]["additionalContext"], ss_msg)

        # Direct push to protected branch `main` is blocked even for ROLE=git
        _declare(team, "urg", GIT_AGENT)
        push_main = _hook("PreToolUse", {"cwd": str(team), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}}})
        self.assertEqual(push_main["decision"], "deny")

        # Start, edit, finish, refuse protected merge, allow merge into dev with full cleanup
        t = json.loads(_fgit(["start", "--repo", str(team), "--task", "560", "--title", "fix auth"]).stdout)
        self.assertEqual(t["branch"], "sk-box/560-fix-auth")
        wt = Path(t["worktreePath"])
        active_dir = team / ".factory" / "work" / "active" / "560"
        active_dir.mkdir(parents=True, exist_ok=True)
        (active_dir / "report.md").write_text("report\n", encoding="utf-8")

        (wt / "README.md").write_text("# updated\n", encoding="utf-8")
        ready = json.loads(_fgit(["finish", "--repo", str(team), "--task", "560"]).stdout)
        self.assertEqual(ready["status"], "ready_for_merge")
        self.assertTrue(wt.exists())

        bad_merge = _fgit(["close", "--repo", str(team), "--task", "560", "--outcome", "merged-local", "--into", "main"], check=False)
        self.assertNotEqual(bad_merge.returncode, 0)
        self.assertIn("protected branch", bad_merge.stderr)

        done = json.loads(_fgit(["close", "--repo", str(team), "--task", "560", "--outcome", "merged-local", "--into", "dev"]).stdout)
        self.assertEqual(done["status"], "merged")
        self.assertTrue(done["worktreeRemoved"])
        self.assertTrue(done["branchDeleted"])
        self.assertTrue(done["docsCleaned"])
        self.assertFalse(wt.exists())
        self.assertFalse(active_dir.exists())
        self.assertNotIn("sk-box/560-fix-auth", _git(["branch", "--list"], team).stdout)
        self.assertIn("# updated", (team / "README.md").read_text(encoding="utf-8"))
        self.assertNotIn(".claude/settings.local.json", _git(["ls-files"], team).stdout.splitlines())

    def test_close_merged_pr_and_discarded_safely_cleans_worktree_and_branch(self) -> None:
        # 1. Squash-merged PR: `close --outcome merged-pr` removes worktree, branch, and active docs
        t1 = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "PR-1", "--title", "squash"]).stdout)
        wt1 = Path(t1["worktreePath"])
        (wt1 / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n", encoding="utf-8")
        _fgit(["finish", "--repo", str(self.repo), "--task", "PR-1"])
        active1 = self.repo / ".factory" / "work" / "active" / "PR-1"
        active1.mkdir(parents=True, exist_ok=True)
        (active1 / "review.md").write_text("LGTM\n", encoding="utf-8")

        # Before main receives the squash commit, `merged-pr` refuses so work isn't lost
        premature = _fgit(["close", "--repo", str(self.repo), "--task", "PR-1", "--outcome", "merged-pr", "--pr", "https://example/pr/1"], check=False)
        self.assertEqual(premature.returncode, 1)
        self.assertIn("app.py", json.loads(premature.stdout)["wouldLose"]["filesThatDifferFromBase"])
        self.assertTrue(wt1.exists())

        # Simulate GitHub squash merge into main
        _git(["merge", "-q", "--squash", t1["branch"]], self.repo)
        _git(["commit", "-qm", "add sub (squashed)"], self.repo)
        closed = json.loads(_fgit(["close", "--repo", str(self.repo), "--task", "PR-1", "--outcome", "merged-pr", "--pr", "https://example/pr/1"]).stdout)
        self.assertEqual(closed["status"], "merged")
        self.assertTrue(closed["worktreeRemoved"])
        self.assertTrue(closed["branchDeleted"])
        self.assertTrue(closed["docsCleaned"])
        self.assertFalse(wt1.exists())
        self.assertFalse(active1.exists())
        self.assertNotIn(t1["branch"], _git(["branch", "--list"], self.repo).stdout)

        # 2. Discarded task with unmerged work: refused without --force, removed with --force
        t2 = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "DROP-1", "--title", "abandoned"]).stdout)
        wt2 = Path(t2["worktreePath"])
        (wt2 / "draft.py").write_text("x = 1\n", encoding="utf-8")
        _git(["add", "draft.py"], wt2)
        _git(["commit", "-qm", "draft"], wt2)

        refused = _fgit(["close", "--repo", str(self.repo), "--task", "DROP-1", "--outcome", "discarded"], check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(json.loads(refused.stdout)["wouldLose"]["filesThatDifferFromBase"], ["draft.py"])
        self.assertTrue(wt2.exists())

        forced = json.loads(_fgit(["close", "--repo", str(self.repo), "--task", "DROP-1", "--outcome", "discarded", "--force"]).stdout)
        self.assertEqual(forced["status"], "discarded")
        self.assertTrue(forced["worktreeRemoved"])
        self.assertTrue(forced["branchDeleted"])
        self.assertFalse(wt2.exists())
        self.assertNotIn(t2["branch"], _git(["branch", "--list"], self.repo).stdout)

    def test_close_pr_and_discard_not_bypassed_by_origin_remote_ref(self) -> None:
        origin = self.base / "origin.git"
        _git(["init", "--bare", "-b", "main", str(origin)], self.base)
        _git(["remote", "add", "origin", str(origin)], self.repo)
        _git(["push", "-u", "origin", "main"], self.repo)

        t1 = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "PR-REM", "--title", "pushed"]).stdout)
        wt1 = Path(t1["worktreePath"])
        (wt1 / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef extra():\n    return 2\n", encoding="utf-8")
        _fgit(["finish", "--repo", str(self.repo), "--task", "PR-REM"])
        _git(["push", "-u", "origin", t1["branch"]], wt1)

        # Pushed but NOT merged into main: both merged-pr and discarded (without --force) MUST refuse
        r_pr = _fgit(["close", "--repo", str(self.repo), "--task", "PR-REM", "--outcome", "merged-pr"], check=False)
        self.assertEqual(r_pr.returncode, 1)
        self.assertIn("app.py", json.loads(r_pr.stdout)["wouldLose"]["filesThatDifferFromBase"])
        self.assertTrue(wt1.exists())

        r_drop = _fgit(["close", "--repo", str(self.repo), "--task", "PR-REM", "--outcome", "discarded"], check=False)
        self.assertEqual(r_drop.returncode, 1)
        self.assertTrue(wt1.exists())

        # After squash merge into main, merged-pr succeeds and cleans everything up
        _git(["merge", "-q", "--squash", t1["branch"]], self.repo)
        _git(["commit", "-qm", "squashed"], self.repo)
        r_ok = json.loads(_fgit(["close", "--repo", str(self.repo), "--task", "PR-REM", "--outcome", "merged-pr"]).stdout)
        self.assertEqual(r_ok["status"], "merged")
        self.assertFalse(wt1.exists())

    def test_close_merged_local_dirty_protection_conflict_abort_and_finish_checks(self) -> None:
        # 1. finish shows stdout even when stderr has warnings
        r_warn = self.base / "warn-repo"
        r_warn.mkdir()
        _git(["init", "-b", "main"], r_warn)
        _git(["config", "user.email", "t@e.com"], r_warn)
        _git(["config", "user.name", "T"], r_warn)
        (r_warn / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(["add", "-A"], r_warn)
        _git(["commit", "-m", "init"], r_warn)
        _fgit(["init", str(r_warn), "--check", f"{sys.executable} -c \"import sys; sys.stderr.write('DeprecationWarning\\n'); print('ASSERT_FAILED_HERE'); sys.exit(1)\""])
        _fgit(["start", "--repo", str(r_warn), "--task", "W-1", "--title", "w"])
        fin_w = _fgit(["finish", "--repo", str(r_warn), "--task", "W-1"], check=False)
        self.assertNotEqual(fin_w.returncode, 0)
        self.assertIn("ASSERT_FAILED_HERE", fin_w.stderr)

        # 2. detached HEAD worktree refused by finish
        t_det = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-DET", "--title", "det"]).stdout)
        wt_det = Path(t_det["worktreePath"])
        _git(["checkout", "--detach", "HEAD"], wt_det)
        (wt_det / "app.py").write_text("def add(a, b):\n    return a + b\n# det\n", encoding="utf-8")
        fin_det = _fgit(["finish", "--repo", str(self.repo), "--task", "T-DET"], check=False)
        self.assertNotEqual(fin_det.returncode, 0)
        self.assertIn("detached HEAD", fin_det.stderr)

        # 3. dirty worktree refused by merged-local, start rejects ready_for_merge reuse, conflict aborts cleanly
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-ML", "--title", "ml"]).stdout)
        wt = Path(t["worktreePath"])
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n# branch\n", encoding="utf-8")
        _fgit(["finish", "--repo", str(self.repo), "--task", "T-ML"])

        # Cannot reuse ready_for_merge task ID
        dup = _fgit(["start", "--repo", str(self.repo), "--task", "T-ML", "--title", "v2"], check=False)
        self.assertNotEqual(dup.returncode, 0)

        # Dirty edit in worktree blocks merged-local without --force
        (wt / "uncommitted.py").write_text("important = 1\n", encoding="utf-8")
        dirty_res = _fgit(["close", "--repo", str(self.repo), "--task", "T-ML", "--outcome", "merged-local"], check=False)
        self.assertEqual(dirty_res.returncode, 1)
        self.assertIn("uncommitted.py", json.dumps(json.loads(dirty_res.stdout)["wouldLose"]))
        self.assertTrue(wt.exists())
        (wt / "uncommitted.py").unlink()

        # Conflict on main aborts cleanly without leaving MERGE_HEAD or raw traceback
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n# main\n", encoding="utf-8")
        _git(["add", "app.py"], self.repo)
        _git(["commit", "-m", "main edit"], self.repo)
        conf_res = _fgit(["close", "--repo", str(self.repo), "--task", "T-ML", "--outcome", "merged-local"], check=False)
        self.assertNotEqual(conf_res.returncode, 0)
        self.assertNotIn("CalledProcessError", conf_res.stderr)
        self.assertIn("aborted cleanly", conf_res.stderr)
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())

    def test_finish_excludes_tracked_wiring_files_and_close_succeeds(self) -> None:
        # Simulate an older repo where `.agents/hooks.json` is already git-tracked in main
        hooks_path = self.repo / ".agents" / "hooks.json"
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps({"software-factory": {"legacy": True}}) + "\n", encoding="utf-8")
        _git(["add", "-f", ".agents/hooks.json"], self.repo)
        _git(["commit", "-m", "track legacy hooks"], self.repo)

        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-TRK", "--title", "tracked wiring"]).stdout)
        wt = Path(t["worktreePath"])
        # `wire_hooks(wt)` modified the tracked `.agents/hooks.json`; edit real source as well
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef tracked_ok():\n    return True\n", encoding="utf-8")
        _fgit(["finish", "--repo", str(self.repo), "--task", "T-TRK"])

        committed_files = _git(["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"], wt).stdout.splitlines()
        self.assertEqual(committed_files, ["app.py"])
        self.assertNotIn(".agents/hooks.json", committed_files)

        # `close --outcome merged-local` must not choke on the unstaged wiring diff in the worktree
        closed = json.loads(_fgit(["close", "--repo", str(self.repo), "--task", "T-TRK", "--outcome", "merged-local"]).stdout)
        self.assertEqual(closed["status"], "merged")
        self.assertFalse(wt.exists())

    def test_pre_merge_checks_run_only_on_finish_not_stop_gate(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["preMergeChecks"] = ["python3 -c 'import pathlib, sys; sys.exit(0 if pathlib.Path(\"ready.flag\").exists() else 1)'"]
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-PM", "--title", "PreMerge"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n# updated\n", encoding="utf-8")

        # Worker STOP-GATE runs only lightweight `checks`, not `preMergeChecks`
        self.assertEqual(_hook("Stop", {"cwd": str(wt), "session_id": WORKER, "executionNum": 0})["decision"], "")

        # `factory-git finish` runs `preMergeChecks` and blocks commit when it fails
        fail_res = _fgit(["finish", "--repo", str(self.repo), "--task", "T-PM"], check=False)
        self.assertNotEqual(fail_res.returncode, 0)
        self.assertIn("Pre-merge check failed", fail_res.stderr)

        # Once `preMergeChecks` passes, `factory-git finish` succeeds
        (wt / "ready.flag").write_text("ok\n", encoding="utf-8")
        ok_res = _fgit(["finish", "--repo", str(self.repo), "--task", "T-PM"])
        self.assertEqual(json.loads(ok_res.stdout)["status"], "ready_for_merge")


if __name__ == "__main__":
    unittest.main()
