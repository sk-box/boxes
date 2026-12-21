#!/usr/bin/env python3
"""Executable specifications for disposable verification sandbox worktrees (`factory-git sandbox`)."""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    FGIT_BIN,
    ROOT,
    clean_factory_env,
    cleanup_factory_tmp,
    create_mock_orca,
    declare_role,
    dispatch_hook,
    edit_tool_event,
    init_factory_repo,
    make_policy_context,
    make_temp_repo_root,
    patch_tool_event,
    run_factory_git,
    run_git,
    shell_tool_event,
    write_tool_event,
)

from factory import launch, policy, tasks


class _IsolatedSandboxTestCase(unittest.TestCase):
    """Provides a fresh factory repository per test method for sandbox lifecycle tests."""

    def setUp(self) -> None:
        self._tmp, self.base, repo_path = make_temp_repo_root()
        self.repo = init_factory_repo(
            repo_path,
            files={
                ".gitignore": "ignored_cache/\n",
                "app.py": "def add(a, b):\n    return a + b\n",
                "obsolete.py": "legacy = True\n",
                "test_app.py": (
                    "import unittest\n"
                    "from app import add\n"
                    "class AppTests(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertEqual(add(1, 2), 3)\n"
                ),
            },
        )

    def tearDown(self) -> None:
        cleanup_factory_tmp(self.repo)
        self._tmp.cleanup()


class SandboxLifecycleTests(_IsolatedSandboxTestCase):
    """`sandbox create/list/rm/prune` manages disposable worktrees separately from `tasks.json`."""

    def test_sandbox_create_from_ref_uses_detached_worktree_wires_hooks_and_keeps_tasks_json_untouched(self) -> None:
        run_git(["checkout", "-qb", "ext-pr-42"], self.repo)
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
        run_git(["add", "app.py"], self.repo)
        run_git(["commit", "-qm", "external pr change"], self.repo)
        run_git(["checkout", "-q", "main"], self.repo)

        sb = json.loads(
            run_factory_git(["sandbox", "create", "--repo", str(self.repo), "--name", "pr-42", "--ref", "ext-pr-42"]).stdout
        )
        sb_wt = Path(sb["worktreePath"])

        self.assertEqual(sb["name"], "pr-42")
        self.assertEqual(sb["mode"], "local")
        self.assertIsNone(sb["sourceTask"])
        self.assertEqual(sb["sourceRef"], "ext-pr-42")
        self.assertIsNone(sb["branch"])
        self.assertIsNone(sb["orcaWorktreeId"])
        self.assertTrue(sb["createdAt"])
        self.assertTrue(sb_wt.is_dir())
        self.assertEqual(run_git(["branch", "--show-current"], sb_wt).stdout.strip(), "")
        self.assertIn("a + b + 1", (sb_wt / "app.py").read_text(encoding="utf-8"))
        self.assertTrue((sb_wt / ".agents" / "hooks.json").is_file())
        self.assertTrue((sb_wt / ".claude" / "settings.local.json").is_file())
        self.assertTrue((sb_wt / ".codex" / "hooks.json").is_file())
        self.assertEqual(run_git(["status", "--short", "-uall"], sb_wt).stdout.strip(), "")

        self.assertFalse((self.repo / ".factory" / "tasks.json").exists())
        self.assertEqual(tasks.open_task_records(self.repo), {})
        stored = json.loads((self.repo / ".factory" / "sandboxes.json").read_text(encoding="utf-8"))
        self.assertIn("pr-42", stored)

        conflict = run_factory_git(
            ["sandbox", "create", "--repo", str(self.repo), "--task", "T-1", "--ref", "main"],
            check=False,
        )
        self.assertNotEqual(conflict.returncode, 0)

    def test_sandbox_create_from_task_transfers_uncommitted_changes_and_excludes_wiring_and_ignored(self) -> None:
        # Track a legacy wiring file so we verify it is still excluded during transfer.
        hooks_file = self.repo / ".agents" / "hooks.json"
        hooks_file.parent.mkdir(parents=True, exist_ok=True)
        hooks_file.write_text(json.dumps({"software-factory": {"legacy": True}}) + "\n", encoding="utf-8")
        run_git(["add", "-f", ".agents/hooks.json"], self.repo)
        run_git(["commit", "-qm", "track legacy hooks"], self.repo)

        task = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-SB", "--title", "Repro"]).stdout)
        task_wt = Path(task["worktreePath"])

        # Commit one change on the task branch so HEAD advances beyond main.
        (task_wt / "committed.py").write_text("committed = True\n", encoding="utf-8")
        run_git(["add", "committed.py"], task_wt)
        run_git(["commit", "-qm", "task commit"], task_wt)
        task_head = run_git(["rev-parse", "HEAD"], task_wt).stdout.strip()

        # Uncommitted tracked modification, tracked deletion, staged new file, and untracked file.
        (task_wt / "app.py").write_text("def add(a, b):\n    return a + b + 100\n", encoding="utf-8")
        (task_wt / "obsolete.py").unlink()
        (task_wt / "staged_new.py").write_text("staged = 1\n", encoding="utf-8")
        run_git(["add", "staged_new.py"], task_wt)
        (task_wt / "untracked_repro.py").write_text("repro = 2\n", encoding="utf-8")

        # Excluded items that must NOT be copied into the sandbox.
        (task_wt / "ignored_cache").mkdir(parents=True, exist_ok=True)
        (task_wt / "ignored_cache" / "tmp.log").write_text("ignored\n", encoding="utf-8")
        (task_wt / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
        (task_wt / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (task_wt / ".factory" / "design").mkdir(parents=True, exist_ok=True)
        (task_wt / ".factory" / "design" / "design.html").write_text("<h1>design</h1>\n", encoding="utf-8")
        (task_wt / ".agents" / "hooks.json").write_text(json.dumps({"tampered": True}) + "\n", encoding="utf-8")

        sb = json.loads(
            run_factory_git(["sandbox", "create", "--repo", str(self.repo), "--name", "repro-t-sb", "--task", "T-SB"]).stdout
        )
        sb_wt = Path(sb["worktreePath"])

        self.assertEqual(sb["sourceTask"], "T-SB")
        self.assertEqual(sb["sourceRef"], task_head)
        self.assertEqual(run_git(["rev-parse", "HEAD"], sb_wt).stdout.strip(), task_head)
        self.assertTrue((sb_wt / "committed.py").is_file())
        self.assertIn("a + b + 100", (sb_wt / "app.py").read_text(encoding="utf-8"))
        self.assertFalse((sb_wt / "obsolete.py").exists())
        self.assertEqual((sb_wt / "staged_new.py").read_text(encoding="utf-8"), "staged = 1\n")
        self.assertEqual((sb_wt / "untracked_repro.py").read_text(encoding="utf-8"), "repro = 2\n")

        self.assertFalse((sb_wt / "ignored_cache" / "tmp.log").exists())
        self.assertFalse((sb_wt / "node_modules").exists())
        self.assertFalse((sb_wt / ".factory" / "design").exists())
        sb_hooks = json.loads((sb_wt / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("software-factory", sb_hooks)
        self.assertNotIn("tampered", sb_hooks)

        # Task worktree and tasks.json remain intact and clean of sandbox entries.
        self.assertEqual(list(tasks.load_tasks(self.repo).keys()), ["T-SB"])
        self.assertTrue((task_wt / "untracked_repro.py").is_file())

    def test_sandbox_list_rm_and_prune_immediately_remove_dirty_sandboxes(self) -> None:
        sb1 = json.loads(run_factory_git(["sandbox", "create", "--repo", str(self.repo), "--name", "sb-one"]).stdout)
        sb2 = json.loads(run_factory_git(["sandbox", "create", "--repo", str(self.repo), "--name", "sb-two"]).stdout)
        sb3 = json.loads(run_factory_git(["sandbox", "create", "--repo", str(self.repo), "--name", "sb-three"]).stdout)
        wt1, wt2, wt3 = Path(sb1["worktreePath"]), Path(sb2["worktreePath"]), Path(sb3["worktreePath"])

        # Dirty sb1 with tracked modifications and untracked files.
        (wt1 / "app.py").write_text("dirty = True\n", encoding="utf-8")
        (wt1 / "scratch_test.py").write_text("assert False\n", encoding="utf-8")
        # Simulate manually removed directory for sb3 to verify `exists: False` in `list`.
        shutil.rmtree(wt3)

        listed = json.loads(run_factory_git(["sandbox", "list", "--repo", str(self.repo)]).stdout)
        by_name = {item["name"]: item for item in listed["sandboxes"]}
        self.assertEqual(set(by_name.keys()), {"sb-one", "sb-two", "sb-three"})
        self.assertTrue(by_name["sb-one"]["exists"])
        self.assertTrue(by_name["sb-two"]["exists"])
        self.assertFalse(by_name["sb-three"]["exists"])

        rm_out = json.loads(run_factory_git(["sandbox", "rm", "--repo", str(self.repo), "--name", "sb-one"]).stdout)
        self.assertTrue(rm_out["removed"])
        self.assertTrue(rm_out["worktreeRemoved"])
        self.assertFalse(wt1.exists())
        self.assertNotIn(str(wt1), run_git(["worktree", "list", "--porcelain"], self.repo).stdout)

        pruned = json.loads(run_factory_git(["sandbox", "prune", "--repo", str(self.repo)]).stdout)
        self.assertEqual(pruned["count"], 2)
        self.assertFalse(wt2.exists())
        self.assertFalse(wt3.exists())
        after = json.loads(run_factory_git(["sandbox", "list", "--repo", str(self.repo)]).stdout)
        self.assertEqual(after["sandboxes"], [])
        self.assertNotIn("sandbox-", run_git(["worktree", "list", "--porcelain"], self.repo).stdout)


class SandboxOrcaModeTests(_IsolatedSandboxTestCase):
    """`--mode orca` delegates worktree creation/removal to `orca` and cleans up the temporary `sandbox/<id>` branch."""

    def test_sandbox_orca_mode_creates_and_removes_worktree_and_temporary_branch(self) -> None:
        calls_log = self.base / "orca_calls.jsonl"
        wt_parent = self.base / "orca_sandboxes"
        mock_env = create_mock_orca(
            self.base / "mock_orca_bin",
            f"#!/usr/bin/env python3\n"
            f"import json, pathlib, subprocess, sys\n"
            f"log = pathlib.Path({str(calls_log)!r})\n"
            f"args = sys.argv[1:]\n"
            f"with log.open('a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps(args) + '\\n')\n"
            f"if args[:2] == ['worktree', 'create']:\n"
            f"    repo = args[args.index('--repo') + 1].removeprefix('path:')\n"
            f"    name = args[args.index('--name') + 1]\n"
            f"    branch = args[args.index('--branch') + 1]\n"
            f"    base = args[args.index('--base-branch') + 1] if '--base-branch' in args else 'HEAD'\n"
            f"    wt_dir = pathlib.Path({str(wt_parent)!r}) / name\n"
            f"    wt_dir.parent.mkdir(parents=True, exist_ok=True)\n"
            f"    subprocess.run(['git', '-C', repo, 'worktree', 'add', '-b', branch, str(wt_dir), base], check=True, capture_output=True)\n"
            f"    print(json.dumps({{'result': {{'worktree': {{'id': 'orca-sb-1', 'path': str(wt_dir)}}}}}}))\n"
            f"elif args[:2] == ['worktree', 'rm']:\n"
            f"    print(json.dumps({{'result': {{'removed': True}}}}))\n"
            f"else:\n"
            f"    raise SystemExit(f'unexpected orca args: {{args}}')\n",
        )

        sb = json.loads(
            run_factory_git(
                ["sandbox", "create", "--repo", str(self.repo), "--name", "orca-repro", "--ref", "main", "--mode", "orca"],
                env_extra=mock_env,
            ).stdout
        )
        sb_wt = Path(sb["worktreePath"])

        self.assertEqual(sb["mode"], "orca")
        self.assertEqual(sb["branch"], "sandbox/orca-repro")
        self.assertEqual(sb["orcaWorktreeId"], "orca-sb-1")
        self.assertTrue(sb_wt.is_dir())
        self.assertTrue((sb_wt / ".claude" / "settings.local.json").is_file())

        # Add both an unmerged commit and uncommitted dirt to ensure immediate teardown without loss prompts.
        (sb_wt / "probe.py").write_text("probe = 1\n", encoding="utf-8")
        run_git(["add", "probe.py"], sb_wt)
        run_git(["commit", "-qm", "temp probe"], sb_wt)
        (sb_wt / "dirty.txt").write_text("dirty\n", encoding="utf-8")

        rm_out = json.loads(
            run_factory_git(
                ["sandbox", "rm", "--repo", str(self.repo), "--name", "orca-repro"],
                env_extra=mock_env,
            ).stdout
        )

        self.assertTrue(rm_out["removed"])
        self.assertTrue(rm_out["worktreeRemoved"])
        self.assertTrue(rm_out["branchDeleted"])
        self.assertFalse(sb_wt.exists())
        self.assertNotIn("sandbox/orca-repro", run_git(["branch", "--list"], self.repo).stdout)

        recorded_calls = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(recorded_calls[0][:2], ["worktree", "create"])
        self.assertIn("--no-parent", recorded_calls[0])
        self.assertIn("sandbox-orca-repro", recorded_calls[0])
        self.assertIn("sandbox/orca-repro", recorded_calls[0])
        self.assertIn("--base-branch", recorded_calls[0])
        self.assertEqual(recorded_calls[1], ["worktree", "rm", "--worktree", "id:orca-sb-1", "--force", "--json"])


class SandboxLaunchTests(_IsolatedSandboxTestCase):
    """`factory-git launch --sandbox <name>` resolves the sandbox worktree path and fails cleanly when missing."""

    def test_launch_with_sandbox_resolves_worktree_path_and_errors_on_unknown_or_missing_sandbox(self) -> None:
        with clean_factory_env():
            tasks.start_task(self.repo, task_id="T-L1", title="Add search")
            sb = tasks.create_sandbox(self.repo, name="rev-sb", task_id="T-L1")
            sb_path = Path(sb["worktreePath"]).resolve()

            for_task = launch.launch_session(
                self.repo,
                role="reviewer",
                task_id="T-L1",
                sandbox="rev-sb",
                spec_text="Verify edge cases",
                dry_run=True,
            )
            for_external = launch.launch_session(
                self.repo,
                role="reviewer",
                title="PR#99",
                sandbox="rev-sb",
                spec_text="Check external PR",
                dry_run=True,
            )

        self.assertEqual(for_task["worktree"], f"path:{sb_path}")
        self.assertEqual(for_task["sandbox"], "rev-sb")
        self.assertEqual(for_task["title"], "Review Add search")
        self.assertIn(f"path:{sb_path}", for_task["command"])
        self.assertEqual(for_external["worktree"], f"path:{sb_path}")
        self.assertEqual(for_external["title"], "Review PR#99")

        with clean_factory_env():
            with self.assertRaises(SystemExit) as unknown_err:
                launch.launch_session(
                    self.repo, role="reviewer", sandbox="no-such-sb", spec_text="Review", dry_run=True
                )
        self.assertIn("Unknown sandbox", str(unknown_err.exception))

        with clean_factory_env():
            with self.assertRaises(SystemExit) as conflict_err:
                launch.launch_session(
                    self.repo,
                    role="reviewer",
                    sandbox="rev-sb",
                    worktree="current",
                    spec_text="Review",
                    dry_run=True,
                )
        self.assertIn("--sandbox", str(conflict_err.exception))

        shutil.rmtree(sb_path)
        with clean_factory_env():
            with self.assertRaises(SystemExit) as missing_dir_err:
                launch.launch_session(
                    self.repo, role="reviewer", sandbox="rev-sb", spec_text="Review", dry_run=True
                )
        self.assertIn("directory not found", str(missing_dir_err.exception))


class SandboxRbacAndShellGateTests(unittest.TestCase):
    """Sandbox RBAC lets `reviewer`/`architect` write inside registered sandboxes while preserving all other boundaries."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp, cls.base, repo_path = make_temp_repo_root()
        cls.repo = init_factory_repo(repo_path)
        with clean_factory_env():
            t = tasks.start_task(cls.repo, task_id="T-RBAC", title="Main Task")
            sb = tasks.create_sandbox(cls.repo, name="rev-box", task_id="T-RBAC")
        cls.task_wt = Path(t["worktreePath"]).resolve()
        cls.sb_wt = Path(sb["worktreePath"]).resolve()

    @classmethod
    def tearDownClass(cls) -> None:
        cleanup_factory_tmp(cls.repo)
        cls._tmp.cleanup()

    def test_reviewer_and_architect_can_edit_inside_sandbox_via_tools_patch_and_shell_redirect(self) -> None:
        for role in ("reviewer", "architect"):
            ctx = make_policy_context(role, self.repo, worktree_root=self.sb_wt, cwd=self.sb_wt)
            allowed_events = [
                ("write_file", write_tool_event(self.sb_wt / "test_repro.py", content="assert True\n", cwd=self.sb_wt)),
                ("edit", edit_tool_event(self.sb_wt / "app.py", old_string="a + b", new_string="a - b", cwd=self.sb_wt)),
                (
                    "apply_patch",
                    patch_tool_event(
                        "*** Begin Patch\n*** Update File: app.py\n@@\n-return a + b\n+return a * b\n*** End Patch\n",
                        cwd=self.sb_wt,
                    ),
                ),
                ("shell redirect", shell_tool_event("echo 'x = 1' > repro_probe.py", cwd=self.sb_wt)),
            ]
            for label, event in allowed_events:
                with self.subTest(role=role, action=label):
                    verdict = policy.decide_pre_tool_use(event, ctx)
                    self.assertTrue(verdict.allow, verdict.reason)

    def test_sandbox_still_blocks_factory_dir_harness_files_outside_paths_and_git_writes(self) -> None:
        for role in ("reviewer", "architect"):
            ctx = make_policy_context(role, self.repo, worktree_root=self.sb_wt, cwd=self.sb_wt)
            denied_writes = [
                ("sandbox .factory state", self.sb_wt / ".factory" / "state.json"),
                ("main repo .factory state", self.repo / ".factory" / "sandboxes.json"),
                ("sandbox protected claude settings", self.sb_wt / ".claude" / "settings.local.json"),
                ("sandbox protected agents hooks", self.sb_wt / ".agents" / "hooks.json"),
                ("sandbox protected factory.json", self.sb_wt / "factory.json"),
                ("sandbox .git pointer", self.sb_wt / ".git"),
                ("task worktree source", self.task_wt / "app.py"),
                ("main repo source", self.repo / "app.py"),
            ]
            for label, target in denied_writes:
                with self.subTest(role=role, denied_write=label):
                    verdict = policy.decide_pre_tool_use(write_tool_event(target, cwd=self.sb_wt), ctx)
                    self.assertFalse(verdict.allow)
                    self.assertEqual(verdict.code, "RBAC")

            for cmd in ("git commit -m 'bad'", "git add app.py", "gh pr create --title x --body y"):
                with self.subTest(role=role, denied_git=cmd):
                    verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=self.sb_wt), ctx)
                    self.assertFalse(verdict.allow)
                    self.assertEqual(verdict.code, "GIT-GATE")

        # Other roles remain prohibited from editing inside a sandbox.
        for role, wt in (
            ("concierge", self.repo),
            ("task-lead", self.repo),
            ("planner", self.sb_wt),
            ("designer", self.task_wt),
            ("worker", self.task_wt),
        ):
            with self.subTest(other_role=role):
                ctx = make_policy_context(role, self.repo, worktree_root=wt, allowed_root=wt, cwd=self.sb_wt)
                verdict = policy.decide_pre_tool_use(write_tool_event(self.sb_wt / "app.py", cwd=self.sb_wt), ctx)
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.code, "RBAC")

    def test_hook_dispatch_loads_registered_sandboxes_for_reviewer_session(self) -> None:
        sid = "claude-rev-sandbox-1"
        declare_role(self.sb_wt, "urr", sid)

        allow_res = dispatch_hook(
            "PreToolUse",
            {
                "cwd": str(self.sb_wt),
                "hook_event_name": "PreToolUse",
                "session_id": sid,
                "tool_name": "Write",
                "tool_input": {"file_path": str(self.sb_wt / "test_repro.py"), "content": "assert True\n"},
            },
        )
        self.assertEqual(allow_res, {})

        deny_task_wt = dispatch_hook(
            "PreToolUse",
            {
                "cwd": str(self.sb_wt),
                "hook_event_name": "PreToolUse",
                "session_id": sid,
                "tool_name": "Write",
                "tool_input": {"file_path": str(self.task_wt / "app.py"), "content": "bad\n"},
            },
        )
        self.assertEqual(deny_task_wt["hookSpecificOutput"]["permissionDecision"], "deny")

        deny_factory = dispatch_hook(
            "PreToolUse",
            {
                "cwd": str(self.sb_wt),
                "hook_event_name": "PreToolUse",
                "session_id": sid,
                "tool_name": "Write",
                "tool_input": {"file_path": str(self.sb_wt / ".factory" / "tmp.json"), "content": "{}\n"},
            },
        )
        self.assertEqual(deny_factory["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_factory_git_sandbox_subcommands_gate_writes_to_coordinators_and_allow_list_for_all_roles(self) -> None:
        fgit_py = ROOT / "git_ops" / "factory_git.py"
        roles = (
            ("concierge", self.repo),
            ("task-lead", self.repo),
            ("planner", self.repo),
            ("architect", self.sb_wt),
            ("reviewer", self.sb_wt),
            ("designer", self.task_wt),
            ("worker", self.task_wt),
        )
        write_cmds = (
            f"{FGIT_BIN} sandbox create --repo {self.repo} --ref main",
            f"{FGIT_BIN} sandbox rm --repo {self.repo} --name rev-box",
            f"{FGIT_BIN} sandbox prune --repo {self.repo}",
            f"python3 {fgit_py} sandbox create --repo {self.repo} --ref main",
        )

        for role, wt in roles:
            ctx = make_policy_context(role, self.repo, worktree_root=wt, cwd=wt)
            with self.subTest(role=role, cmd="sandbox list"):
                list_verdict = policy.decide_pre_tool_use(
                    shell_tool_event(f"{FGIT_BIN} sandbox list --repo {self.repo}", cwd=wt), ctx
                )
                self.assertTrue(list_verdict.allow, list_verdict.reason)

            for cmd in write_cmds:
                with self.subTest(role=role, cmd=cmd):
                    verdict = policy.decide_pre_tool_use(shell_tool_event(cmd, cwd=wt), ctx)
                    if role in ("concierge", "task-lead"):
                        self.assertTrue(verdict.allow, verdict.reason)
                    else:
                        self.assertFalse(verdict.allow)
                        self.assertEqual(verdict.code, "GIT-GATE")


if __name__ == "__main__":
    unittest.main()
