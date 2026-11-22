#!/usr/bin/env python3
"""Comprehensive test suite for Software Factory v0.2."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent.parent
HOOK_BIN = ENGINE_ROOT / "bin" / "factory-hook"
SCM_BIN = ENGINE_ROOT / "bin" / "factory-scm"


def _git(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *cmd], cwd=str(cwd), capture_output=True, text=True, check=True)


def _scm(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SCM_BIN), *args], capture_output=True, text=True, check=check)


def _run_hook(event: str, payload: dict, env_extra: dict[str, str] | None = None) -> dict:
    env = dict(os.environ)
    for k in ("FACTORY_ROLE", "FACTORY_ALLOWED_ROOT", "FACTORY_TASK_ID"):
        env.pop(k, None)
    if env_extra:
        env.update(env_extra)
    res = subprocess.run(
        [str(HOOK_BIN), event],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return json.loads(res.stdout)


class TestSoftwareFactoryV2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.repo = self.base / "sample-app"
        self.repo.mkdir()
        _git(["init", "-b", "main"], self.repo)
        _git(["config", "user.email", "factory@example.com"], self.repo)
        _git(["config", "user.name", "Factory Test"], self.repo)
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "test_app.py").write_text(
            "import unittest\nfrom app import add\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(1, 2), 3)\n",
            encoding="utf-8",
        )
        _git(["add", "-A"], self.repo)
        _git(["commit", "-m", "initial commit"], self.repo)
        _scm(["init", str(self.repo), "--test-cmd", f"{sys.executable} -m unittest -q"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_non_factory_repo_passes_through_untouched(self) -> None:
        plain = self.base / "plain-repo"
        plain.mkdir()
        res = _run_hook(
            "PreToolUse",
            {
                "cwd": str(plain),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m ok"}},
            },
        )
        self.assertEqual(res["decision"], "allow")

    def test_deny_always_includes_gojko_alternative_guidance(self) -> None:
        res_concierge = _run_hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "app.py")}},
            },
        )
        self.assertEqual(res_concierge["decision"], "deny")
        self.assertIn("Alternative:", res_concierge["reason"])

        prov = json.loads(_scm(["provision", "--repo", str(self.repo), "--task", "T-001", "--title", "Alt test"]).stdout)
        wt = Path(prov["worktreePath"])
        res_git = _run_hook(
            "PreToolUse",
            {
                "cwd": str(wt),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest && git commit -m x"}},
            },
        )
        self.assertEqual(res_git["decision"], "deny")
        self.assertIn("SCM-GATE", res_git["reason"])
        self.assertIn("Alternative:", res_git["reason"])

    def test_audit_mode_logs_without_blocking_but_still_blocks_hard_safety(self) -> None:
        # Switch repo to audit mode
        cfg_file = self.repo / "factory.json"
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg["mode"] = "audit"
        cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # Role violation in audit mode -> allowed, but recorded in audit.jsonl
        res_edit = _run_hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "app.py")}},
            },
        )
        self.assertEqual(res_edit["decision"], "allow")

        # Hard destructive command -> still denied even in audit mode
        res_force = _run_hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}},
            },
        )
        self.assertEqual(res_force["decision"], "deny")
        self.assertIn("SAFETY", res_force["reason"])

        report = json.loads(_scm(["audit-report", "--repo", str(self.repo)]).stdout)
        self.assertEqual(report["totalEvents"], 2)

    def test_review_wip_backpressure_blocks_provision_but_not_spare_beds(self) -> None:
        # Set reviewWipLimit = 1 in factory.json
        cfg_file = self.repo / "factory.json"
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg["capacity"]["reviewWipLimit"] = 1
        cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        prov1 = json.loads(_scm(["provision", "--repo", str(self.repo), "--task", "T-101", "--title", "First"]).stdout)
        wt1 = Path(prov1["worktreePath"])
        (wt1 / "app.py").write_text("def add(a, b):\n    return a + b\n# ok\n", encoding="utf-8")
        ver1 = json.loads(_scm(["verify", "--repo", str(self.repo), "--task", "T-101"]).stdout)
        self.assertTrue(ver1["passed"])

        # Now reviewQueue has 1 pending (== limit 1): provisioning T-102 MUST fail with BACKPRESSURE
        prov2 = _scm(["provision", "--repo", str(self.repo), "--task", "T-102", "--title", "Second"], check=False)
        self.assertNotEqual(prov2.returncode, 0)
        self.assertIn("BACKPRESSURE", prov2.stderr)

        # Spare beds MUST STILL succeed even under backpressure!
        bed = json.loads(
            _scm(["bed-reserve", "--repo", str(self.repo), "--kind", "async", "--topic", "urgent-debug"]).stdout
        )
        self.assertEqual(bed["role"], "research")

        st = json.loads(_scm(["status", "--repo", str(self.repo)]).stdout)
        self.assertTrue(st["reviewQueue"]["backpressureActive"])
        self.assertEqual(st["spareBeds"]["async"]["active"], 1)

    def test_post_hoc_gates_claims_mismatch_and_revision_cap_escalation(self) -> None:
        prov = json.loads(_scm(["provision", "--repo", str(self.repo), "--task", "T-201", "--title", "Gates"]).stdout)
        wt = Path(prov["worktreePath"])

        # Attempt 1: empty diff -> fails diff_non_empty
        v1 = _scm(["verify", "--repo", str(self.repo), "--task", "T-201"], check=False)
        self.assertNotEqual(v1.returncode, 0)
        d1 = json.loads(v1.stdout)
        self.assertFalse(d1["passed"])
        self.assertFalse(d1["escalated"])

        # Attempt 2: modify app.py but claim wrong file -> fails claims_match_diff AND hits maxRevisions=2 -> ESCALATED
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n# changed\n", encoding="utf-8")
        v2 = _scm(
            ["verify", "--repo", str(self.repo), "--task", "T-201", "--claimed-file", "other.py"],
            check=False,
        )
        self.assertNotEqual(v2.returncode, 0)
        d2 = json.loads(v2.stdout)
        self.assertTrue(d2["escalated"])

        st = json.loads(_scm(["status", "--repo", str(self.repo)]).stdout)
        t201 = [t for t in st["tasks"] if t["taskId"] == "T-201"][0]
        self.assertEqual(t201["status"], "ESCALATED")

    def test_stop_gate_enforces_project_contract_and_caps_revisions(self) -> None:
        prov = json.loads(_scm(["provision", "--repo", str(self.repo), "--task", "T-301", "--title", "Stop"]).stdout)
        wt = Path(prov["worktreePath"])

        # Break test -> attempt 0 continues
        (wt / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        s0 = _run_hook("Stop", {"cwd": str(wt), "executionNum": 0})
        self.assertEqual(s0["decision"], "continue")

        # Hit maxRevisions (executionNum=2) -> allows stop and logs ESCALATED event
        s2 = _run_hook("Stop", {"cwd": str(wt), "executionNum": 2})
        self.assertEqual(s2["decision"], "")

        # Fix test -> attempt 0 passes cleanly
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        ok = _run_hook("Stop", {"cwd": str(wt), "executionNum": 0})
        self.assertEqual(ok["decision"], "")

    def test_full_e2e_loop_review_cmd_and_claude_compat(self) -> None:
        prov = json.loads(_scm(["provision", "--repo", str(self.repo), "--task", "T-401", "--title", "Multiply"]).stdout)
        wt = Path(prov["worktreePath"])

        # Claude Code payload compatibility on worker worktree
        cc = _run_hook(
            "PreToolUse",
            {
                "hook_event_name": "PreToolUse",
                "session_id": "cc-1",
                "cwd": str(wt),
                "tool_name": "Bash",
                "tool_input": {"command": "gh pr create --title nope"},
            },
        )
        self.assertEqual(cc["decision"], "deny")

        # Worker edits code + tests
        (wt / "app.py").write_text(
            "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n", encoding="utf-8"
        )
        (wt / "test_app.py").write_text(
            "import unittest\nfrom app import add, mul\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n"
            "    def test_mul(self):\n        self.assertEqual(mul(3, 4), 12)\n",
            encoding="utf-8",
        )

        # Cross-model review command generation
        rev = json.loads(_scm(["review-cmd", "--repo", str(self.repo), "--task", "T-401"]).stdout)
        self.assertEqual(rev["verifierAgent"], "claude")
        self.assertIn("orca orchestration worker-start", rev["command"])

        # Verify with exact claimed files
        ver = json.loads(
            _scm(
                [
                    "verify",
                    "--repo",
                    str(self.repo),
                    "--task",
                    "T-401",
                    "--claimed-file",
                    "app.py",
                    "--claimed-file",
                    "test_app.py",
                ]
            ).stdout
        )
        self.assertTrue(ver["passed"])

        # Integrate merges & cleans up without committing `.factory/`
        integ = json.loads(
            _scm(
                [
                    "integrate",
                    "--repo",
                    str(self.repo),
                    "--task",
                    "T-401",
                    "--merge-into",
                    "main",
                    "--cleanup",
                ]
            ).stdout
        )
        self.assertEqual(integ["status"], "MERGED")
        self.assertFalse(wt.exists())
        self.assertIn("def mul", (self.repo / "app.py").read_text(encoding="utf-8"))
        tracked = _git(["ls-files"], self.repo).stdout.splitlines()
        self.assertNotIn(".factory/role.json", tracked)


if __name__ == "__main__":
    unittest.main()
