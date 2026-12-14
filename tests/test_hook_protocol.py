#!/usr/bin/env python3
"""Narrow integration specifications for 3-vendor hook wiring and the `bin/factory-hook` JSON protocol."""

from __future__ import annotations

import json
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
    declare_role,
    init_factory_repo,
    make_temp_repo_root,
    run_hook_cli,
)

from factory import agents, tasks


class HookWiringParityTests(unittest.TestCase):
    """Antigravity, Claude Code, and Codex receive equivalent hook wiring without `PostToolUse`."""

    def setUp(self) -> None:
        self._tmp, self.base, repo_path = make_temp_repo_root()
        self.repo = init_factory_repo(repo_path)
        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-WIRE", title="Wiring Parity")
        self.wt = Path(t["worktreePath"]).resolve()

    def tearDown(self) -> None:
        cleanup_factory_tmp(self.repo)
        self._tmp.cleanup()

    def test_main_repo_and_worktree_wire_matching_hooks_without_post_tool_use(self) -> None:
        for place in (self.repo, self.wt):
            with self.subTest(target=place.name):
                agy = json.loads((place / ".agents" / "hooks.json").read_text(encoding="utf-8"))["software-factory"]
                claude_cfg = json.loads((place / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
                codex = json.loads((place / ".codex" / "hooks.json").read_text(encoding="utf-8"))

                self.assertNotIn("PostToolUse", agy)
                self.assertNotIn("PostToolUse", claude_cfg["hooks"])
                self.assertNotIn("PostToolUse", codex["hooks"])
                self.assertEqual(set(agy) - {"PreInvocation"}, set(claude_cfg["hooks"]) - {"UserPromptSubmit"})
                self.assertEqual(set(codex), {"hooks"})
                self.assertEqual(set(codex["hooks"]), set(claude_cfg["hooks"]))
                self.assertEqual(
                    claude_cfg["enabledPlugins"],
                    {"ponytail@ponytail": False, "i-have-adhd@i-have-adhd": False},
                )

    def test_rewiring_preserves_unrelated_local_claude_settings(self) -> None:
        cc_file = self.wt / ".claude" / "settings.local.json"
        cc_file.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}}), encoding="utf-8")

        agents.wire_hooks(self.wt)

        rewritten = json.loads(cc_file.read_text(encoding="utf-8"))
        self.assertEqual(rewritten["permissions"], {"allow": ["Bash(ls:*)"]})
        self.assertEqual(set(rewritten["hooks"]), {"SessionStart", "UserPromptSubmit", "PreToolUse", "Stop"})


class HookCliProtocolContractTests(unittest.TestCase):
    """Real `bin/factory-hook` subprocess renders correct JSON contracts for Antigravity and Claude/Codex."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp, cls.base, repo_path = make_temp_repo_root()
        cls.repo = init_factory_repo(repo_path)
        (cls.repo / ".factory").mkdir(parents=True, exist_ok=True)
        (cls.repo / ".factory" / "project-rule.md").write_text("CONTRACT RULE", encoding="utf-8")
        with clean_factory_env():
            t = tasks.start_task(cls.repo, task_id="T-CLI", title="CLI Contract")
        cls.wt = Path(t["worktreePath"]).resolve()
        declare_role(cls.repo, "urc", "concierge-cli")
        declare_role(cls.repo, "urs", "planner-cli")
        declare_role(cls.wt, "urw", "worker-cli")

    @classmethod
    def tearDownClass(cls) -> None:
        cleanup_factory_tmp(cls.repo)
        cls._tmp.cleanup()

    def test_non_factory_directory_passes_through_in_both_vendor_formats(self) -> None:
        other = self.base / "not-a-factory"
        other.mkdir(exist_ok=True)

        agy_res = run_hook_cli(
            "PreToolUse",
            {"cwd": str(other), "session_id": "concierge-cli", "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m ok"}}},
        )
        claude_res = run_hook_cli(
            "PreToolUse",
            {
                "cwd": str(other),
                "session_id": "concierge-cli",
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "git commit -m ok"},
            },
        )

        self.assertEqual(agy_res["decision"], "allow")
        self.assertEqual(claude_res, {})

    def test_hook_cli_ignores_factory_role_env_for_undeclared_session(self) -> None:
        res = run_hook_cli(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "hook_event_name": "PreToolUse",
                "session_id": "undeclared-cli",
                "tool_name": "Write",
                "tool_input": {"file_path": str(self.repo / "app.py")},
            },
            env_extra={"FACTORY_ROLE": "concierge"},
        )

        self.assertEqual(res, {})

    def test_pre_tool_use_enforces_same_policy_across_antigravity_claude_and_apply_patch(self) -> None:
        outside = str(self.repo / "app.py")

        agy_deny = run_hook_cli(
            "PreToolUse",
            {"cwd": str(self.wt), "session_id": "worker-cli", "toolCall": {"name": "write_file", "args": {"Path": outside}}},
        )
        claude_write_deny = run_hook_cli(
            "PreToolUse",
            {
                "cwd": str(self.wt),
                "session_id": "worker-cli",
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": outside},
            },
        )
        claude_bash_deny = run_hook_cli(
            "PreToolUse",
            {
                "cwd": str(self.wt),
                "session_id": "worker-cli",
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "gh pr create"},
            },
        )
        patch_outside = run_hook_cli(
            "PreToolUse",
            {
                "cwd": str(self.wt),
                "session_id": "worker-cli",
                "hook_event_name": "PreToolUse",
                "tool_name": "apply_patch",
                "tool_input": {"command": f"*** Begin Patch\n*** Update File: {outside}\n@@\n+x\n*** End Patch"},
            },
        )
        patch_inside = run_hook_cli(
            "PreToolUse",
            {
                "cwd": str(self.wt),
                "session_id": "worker-cli",
                "hook_event_name": "PreToolUse",
                "tool_name": "apply_patch",
                "tool_input": {"command": "*** Begin Patch\n*** Update File: app.py\n@@\n+x\n*** End Patch"},
            },
        )
        visual_html = os.path.expanduser("~/Library/Application Support/orca/chat-scratch/test-session/er-diagram.html")
        claude_style_deny = run_hook_cli(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "session_id": "planner-cli",
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": visual_html},
            },
        )

        self.assertEqual(agy_deny["decision"], "deny")
        self.assertEqual(claude_write_deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(claude_bash_deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(patch_outside["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(patch_inside, {})
        self.assertEqual(claude_style_deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("[STYLE:", claude_style_deny["hookSpecificOutput"]["permissionDecisionReason"])

    def test_session_start_renders_identical_guide_across_antigravity_and_claude_protocols(self) -> None:
        agy = run_hook_cli("SessionStart", {"cwd": str(self.repo), "session_id": "concierge-cli"})
        claude = run_hook_cli(
            "SessionStart",
            {"cwd": str(self.repo), "session_id": "concierge-cli", "hook_event_name": "SessionStart", "source": "startup"},
        )

        agy_msg = agy["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertEqual(claude["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertEqual(claude["hookSpecificOutput"]["additionalContext"], agy_msg)
        self.assertIn("CONTRACT RULE", agy_msg)

    def test_stop_gate_renders_vendor_specific_decisions_via_hook_cli(self) -> None:
        app_py = self.wt / "app.py"
        original = app_py.read_text(encoding="utf-8")
        try:
            app_py.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            agy_fail = run_hook_cli("Stop", {"cwd": str(self.wt), "session_id": "worker-cli", "executionNum": 0})
            claude_fail = run_hook_cli(
                "Stop",
                {"cwd": str(self.wt), "session_id": "worker-cli", "hook_event_name": "Stop"},
            )
            self.assertEqual(agy_fail["decision"], "continue")
            self.assertEqual(claude_fail["decision"], "block")

            app_py.write_text(original, encoding="utf-8")
            agy_pass = run_hook_cli("Stop", {"cwd": str(self.wt), "session_id": "worker-cli", "executionNum": 0})
            claude_pass = run_hook_cli(
                "Stop",
                {"cwd": str(self.wt), "session_id": "worker-cli", "hook_event_name": "Stop"},
            )
            self.assertEqual(agy_pass["decision"], "")
            self.assertEqual(claude_pass, {})
        finally:
            app_py.write_text(original, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
