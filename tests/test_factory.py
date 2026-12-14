#!/usr/bin/env python3
"""Test suite for software-factory."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory import agents, launch, layout, sessions

HOOK = ROOT / "bin" / "factory-hook"
FGIT = ROOT / "bin" / "factory-git"

CONCIERGE = "concierge-session"
WORKER = "worker-session"
SIDE = "side-session"
GIT_AGENT = "git-session"


def _declare(repo: Path, token: str = "urc", session: str = CONCIERGE, env_extra: dict[str, str] | None = None) -> dict:
    """What a user or launcher does in a fresh tab: send the role token on a line of its own."""
    return _hook(
        "UserPromptSubmit",
        {"cwd": str(repo), "hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": token},
        env_extra=env_extra,
    )


def _git(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *cmd], cwd=str(cwd), capture_output=True, text=True, check=True)


def _fgit(args: list[str], check: bool = True, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "FACTORY_CODEX_TRUST": "0", "FACTORY_ORCA_LIVE": "0"}
    if env_extra:
        env.update(env_extra)
    return subprocess.run([str(FGIT), *args], capture_output=True, text=True, check=check, env=env)


def _hook(event: str, payload: dict, env_extra: dict[str, str] | None = None) -> dict:
    env = dict(os.environ)
    env["FACTORY_ORCA_LIVE"] = "0"
    if env_extra:
        env.update(env_extra)
    if not (env_extra and "ORCA_AGENT_SESSION_ID" in env_extra):
        env.pop("ORCA_AGENT_SESSION_ID", None)
    if not (env_extra and "ORCA_PANE_KEY" in env_extra):
        env.pop("ORCA_PANE_KEY", None)
    if "conversationId" not in payload and "session_id" not in payload:
        payload = {"session_id": CONCIERGE, **payload}
    res = subprocess.run([str(HOOK), event], input=json.dumps(payload), capture_output=True, text=True, env=env, check=True)
    return json.loads(res.stdout)


class TestSoftwareFactory(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.repo = self.base / "app"
        self.repo.mkdir()
        _git(["init", "-b", "main"], self.repo)
        _git(["config", "user.email", "test@example.com"], self.repo)
        _git(["config", "user.name", "Test"], self.repo)
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "test_app.py").write_text(
            "import unittest\nfrom app import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(1, 2), 3)\n",
            encoding="utf-8",
        )
        _git(["add", "-A"], self.repo)
        _git(["commit", "-m", "init"], self.repo)
        _fgit(["init", str(self.repo), "--check", f"{sys.executable} -m unittest -q"])
        _declare(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_non_factory_repo_passes_through(self) -> None:
        other = self.base / "other"
        other.mkdir()
        res = _hook("PreToolUse", {"cwd": str(other), "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m ok"}}})
        self.assertEqual(res["decision"], "allow")
        claude_res = _hook("PreToolUse", {"cwd": str(other), "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git commit -m ok"}})
        self.assertEqual(claude_res, {})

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

    def test_roles_rbac_git_gate_and_launch_gate(self) -> None:
        # concierge: no source edit, no git write, no hidden subagents, can write structured docs_dir files (but `handoff.md` is retired)
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "app.py")}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "write_file", "args": {"Path": str(self.repo / ".factory/work/decisions/note.md")}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "write_file", "args": {"Path": str(self.repo / ".factory/work/handoff.md")}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "write_file", "args": {"Path": str(self.repo / ".factory/handoff.md")}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m no"}}})["decision"], "deny")
        sub_deny = _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "invoke_subagent", "args": {"Prompt": "research"}}})
        self.assertEqual(sub_deny["decision"], "deny")
        self.assertIn("factory-git launch", sub_deny["reason"])

        # Raw `orca orchestration worker-start` is blocked for declared roles; use `factory-git launch` instead (C11)
        raw_start = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": 'orca orchestration worker-start --worktree current --spec "urs\nhi"'}}},
        )
        self.assertEqual(raw_start["decision"], "deny")
        self.assertIn("LAUNCH-GATE", raw_start["reason"])

        # Regression: quoted >=2, ->, and multiline args must NOT trigger false shell-redirection deny
        quoted_ok = _hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": f'{FGIT} launch --repo "{self.repo}" --role side --spec "Check count >=2 -> return JSON;\nno git commit inside spec" --dry-run'
                    },
                },
            },
        )
        self.assertEqual(quoted_ok["decision"], "allow")

        # Safety: rm -rf /tmp/bench is safe, while rm -rf / and rm -rf ~ remain blocked
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/vt_bench"}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /"}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf ~/"}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": 'python3 -c "if x > 0: print(x)"'}}})["decision"], "allow")

        # side: declared via `urs`, no source edit, no orca spawn
        _declare(self.repo, "urs", SIDE)
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "run_command", "args": {"CommandLine": "orca worktree create --name x"}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "run_command", "args": {"CommandLine": "git ls-remote origin dev"}}})["decision"], "allow")
        visual_html = os.path.expanduser("~/Library/Application Support/orca/chat-scratch/test-session/er-diagram.html")
        visual_deny = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": SIDE, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": visual_html}},
        )
        self.assertEqual(visual_deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("[STYLE:", visual_deny["hookSpecificOutput"]["permissionDecisionReason"])

        # git: declared via `urg`, allows git commit, blocks --force
        _declare(self.repo, "urg", GIT_AGENT)
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m ok"}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}}})["decision"], "deny")

        # worker: edits inside worktree only, blocks git/gh/outside/tamper (incl. Claude payload)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-1", "--title", "Mul"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "edit_file", "args": {"Path": str(wt / "app.py")}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "app.py")}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "write_file", "args": {"Path": str(wt / ".claude/settings.local.json")}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest && git push origin HEAD"}}})["decision"], "deny")
        claude_deny = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "gh pr create"}})
        self.assertEqual(claude_deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertTrue((wt / ".claude" / "settings.local.json").is_file())
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status && git diff"}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "git worktree list && git ls-tree -r HEAD && git branch --show-current && git merge-base main HEAD"}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": "git branch new-branch"}}})["decision"], "deny")

        art_dir = self.base / "brain" / "conv-1"
        art_dir.mkdir(parents=True)
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "artifactDirectoryPath": str(art_dir), "toolCall": {"name": "write_file", "args": {"Path": str(art_dir / "review-report.md")}}})["decision"],
            "allow",
        )

        # Resident ROLE=git-operator registered via ORCA_AGENT_SESSION_ID on main repo
        _fgit(["register-session", "--repo", str(self.repo), "--role", "git-operator", "--session-id", "orca-git-sess-1", "--dispatch-id", "ctx_git_1"])
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "gh issue create --title test"}}})["decision"], "deny")
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "gh issue create --title test"}}, "session_id": "git-own-id"}, {"ORCA_AGENT_SESSION_ID": "orca-git-sess-1"})["decision"],
            "allow",
        )

        # Workers can report completion back to concierge, cannot spawn new workers
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": "orca orchestration send --to run:1 --type worker_done --body ok"}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": "orca orchestration worker-start --worktree current --spec rogue"}}})["decision"], "deny")

    def test_stop_gate_and_context_guard(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-2", "--title", "Gates"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)

        # Stop gate rejects failing test using checks from tasks.json / factory.json (no role.json needed)
        (wt / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.assertEqual(_hook("Stop", {"cwd": str(wt), "session_id": WORKER, "executionNum": 0})["decision"], "continue")
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        self.assertEqual(_hook("Stop", {"cwd": str(wt), "session_id": WORKER, "executionNum": 0})["decision"], "")

        # Context guard stays quiet below 600KB, fires above threshold, and suppresses repeat spam
        tp = self.base / "t.jsonl"
        tp.write_text(("x" * 1000 + "\n") * 220, encoding="utf-8")
        pre_small = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in pre_small.get("injectSteps", [])))

        tp.write_text(("x" * 2000 + "\n") * 320, encoding="utf-8")
        pre_warn = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp)})
        self.assertTrue(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in pre_warn.get("injectSteps", [])))
        pre_cooldown = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in pre_cooldown.get("injectSteps", [])))

        # Claude / Codex `UserPromptSubmit` also runs CONTEXT-GUARD for concierge when `transcript_path` grows large
        tp_cc = self.base / "cc.jsonl"
        tp_cc.write_text(("x" * 2000 + "\n") * 320, encoding="utf-8")
        cc_warn = _hook("UserPromptSubmit", {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "prompt": "status?", "transcript_path": str(tp_cc)})
        self.assertIn("CONTEXT-GUARD", cc_warn["hookSpecificOutput"]["additionalContext"])

        # Token-based measurement (AG): even if append-only transcript exceeds 1MB, low real tokens stay quiet;
        # crossing 250k warns once, dropping after `/compact` stays quiet despite growing file, crossing 400k triggers handoff.
        tp_ag = self.base / "ag-tokens.jsonl"
        pad = json.dumps({"type": "GENERIC", "content": "z" * 10000}) + "\n"
        ag_low = json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 2000, "cache_read_tokens": 80000}) + "\n"
        tp_ag.write_text(pad * 120 + ag_low, encoding="utf-8")  # > 1.2MB on disk, but only 82k real tokens
        r_low = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in r_low.get("injectSteps", [])))

        with tp_ag.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 3000, "cache_read_tokens": 260000}) + "\n")
        r_tok_warn = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        warn_msgs = [s["systemMessage"]["systemMessage"] for s in r_tok_warn.get("injectSteps", [])]
        self.assertTrue(any("263,000 tokens" in m and "Context growing" in m for m in warn_msgs))

        # Cooldown suppresses repeat warn at 270k
        with tp_ag.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 3000, "cache_read_tokens": 267000}) + "\n")
        r_tok_cd = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in r_tok_cd.get("injectSteps", [])))

        # After `/compact`, file is even larger on disk, but real tokens dropped to 45k -> quiet
        with tp_ag.open("a", encoding="utf-8") as f:
            f.write(pad * 20 + json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 2000, "cache_read_tokens": 43000}) + "\n")
        r_compacted = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in r_compacted.get("injectSteps", [])))

        # Crossing 400k triggers handoff level
        with tp_ag.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 405000}) + "\n")
        r_handoff = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        ho_msgs = [s["systemMessage"]["systemMessage"] for s in r_handoff.get("injectSteps", [])]
        self.assertTrue(any("410,000 tokens" in m and "Context threshold exceeded" in m for m in ho_msgs))
        self.assertTrue(any("Switch to a fresh concierge tab with `/urc` instead of `/compact`" in m for m in ho_msgs))
        self.assertFalse(any("Run `/compact`" in m for m in ho_msgs))

        # Claude Code (`message.usage` with trailing zero-token line) and Codex (`token_count`) token parsing
        tp_cc_tok = self.base / "cc-tokens.jsonl"
        tp_cc_tok.write_text(
            json.dumps({"message": {"usage": {"input_tokens": 1000, "cache_read_input_tokens": 255000, "cache_creation_input_tokens": 4000}}}) + "\n"
            + json.dumps({"message": {"usage": {"input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}) + "\n",
            encoding="utf-8",
        )
        r_cc_tok = _hook("UserPromptSubmit", {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "prompt": "ok", "transcript_path": str(tp_cc_tok)})
        self.assertIn("260,000 tokens", r_cc_tok["hookSpecificOutput"]["additionalContext"])

        tp_cx_tok = self.base / "cx-tokens.jsonl"
        tp_cx_tok.write_text(
            json.dumps({"payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 420000, "cached_input_tokens": 410000}}}}) + "\n",
            encoding="utf-8",
        )
        r_cx_tok = _hook("UserPromptSubmit", {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "prompt": "ok", "transcript_path": str(tp_cx_tok)})
        self.assertIn("420,000 tokens", r_cx_tok["hookSpecificOutput"]["additionalContext"])

        # Resident `git`, `worker`, and `side` sessions do NOT get CONTEXT-GUARD / `/compact` / `handoff.md` instructions
        _declare(self.repo, "urg", GIT_AGENT)
        _declare(self.repo, "urs", SIDE)
        for sid, cwd in ((GIT_AGENT, self.repo), (SIDE, self.repo), (WORKER, wt)):
            res_cc = _hook("UserPromptSubmit", {"cwd": str(cwd), "session_id": sid, "hook_event_name": "UserPromptSubmit", "prompt": "next", "transcript_path": str(tp_cc)})
            self.assertEqual(res_cc, {}, sid)
            res_agy = _hook("PreInvocation", {"cwd": str(cwd), "session_id": sid, "transcriptPath": str(tp_cc)})
            self.assertEqual(res_agy, {}, sid)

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

    def test_launch_handles_tokens_discussion_context_and_opposite_vendor_reviewer(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-L1", "--title", "Add search"]).stdout)

        # Create a mock `orca` CLI on PATH to test end-to-end launch execution
        mock_bin = self.base / "mock_bin"
        mock_bin.mkdir()
        mock_orca = mock_bin / "orca"
        mock_orca.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'ok', 'weekly': {'usedPercent': 10}}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif '--json' not in sys.argv:\n"
            "    print('Started worker (plain text without --json)')\n"
            "else:\n"
            "    print(json.dumps({'ok': True, 'argv': sys.argv[1:]}))\n",
            encoding="utf-8",
        )
        mock_orca.chmod(mock_orca.stat().st_mode | stat.S_IXUSR)
        mock_env = {"PATH": f"{mock_bin}:{os.environ['PATH']}", "FACTORY_ORCA_LIVE": "1"}

        # 1. Worker launch prepends `urw`, passes `--json`, and records workerAgent=claude in tasks.json
        w_out = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--spec", "Implement search"], env_extra=mock_env).stdout
        )
        self.assertEqual(w_out["token"], "urw")
        self.assertEqual(w_out["profile"]["agent"], "claude")
        self.assertTrue(Path(w_out["specFile"]).read_text(encoding="utf-8").startswith("urw\n"))
        self.assertIn("--json", w_out["orca"]["argv"])
        self.assertIn(f"path:{t['worktreePath']}", w_out["orca"]["argv"])

        # 2. Review launch uses `--role reviewer` (`urr`, default `dev/review`) and automatically picks opposite vendor (codex)
        r_out = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "reviewer", "--task", "T-L1", "--spec", "Review search"], env_extra=mock_env).stdout
        )
        self.assertEqual(r_out["token"], "urr")
        self.assertEqual(r_out["playbooks"], ["dev/review"])
        self.assertEqual(r_out["profile"]["agent"], "codex")
        self.assertEqual(r_out["title"], "レビュー：Add search")
        r_spec = Path(r_out["specFile"]).read_text(encoding="utf-8")
        self.assertTrue(r_spec.startswith('urr\n<playbook name="dev/review">\n# 独立レビュー'))
        self.assertIn("</playbook>\n\nReview search", r_spec)

        # External PR review works with `--role reviewer` even without `--task`,
        # and a spec heading like `# 独立レビュー依頼：...` must NOT suppress playbook injection by substring match
        ext_rev = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "reviewer", "--title", "PR#697", "--spec", "# 独立レビュー依頼：PR#697\n外部PR確認", "--dry-run"]).stdout
        )
        self.assertEqual(ext_rev["token"], "urr")
        self.assertEqual(ext_rev["playbooks"], ["dev/review"])
        self.assertEqual(ext_rev["title"], "レビュー：PR#697")
        self.assertEqual(ext_rev["worktree"], "current")
        self.assertTrue(ext_rev["spec"].startswith('urr\n<playbook name="dev/review">\n# 独立レビュー'))
        self.assertIn("</playbook>\n\n# 独立レビュー依頼：PR#697", ext_rev["spec"])

        # 3. Discussion seat requires --discussion-context (>= 10 chars) and injects `playbooks/planning/discussion.md` + `## ここまでの経緯` + `--keep-open`
        bad_disc = _fgit(["launch", "--repo", str(self.repo), "--role", "planner", "--playbook", "discussion", "--title", "DB設計", "--spec", "テーブル分離", "--dry-run"], check=False)
        self.assertNotEqual(bad_disc.returncode, 0)
        self.assertIn("--discussion-context", bad_disc.stderr)

        good_disc = json.loads(
            _fgit(
                [
                    "launch",
                    "--repo",
                    str(self.repo),
                    "--role",
                    "planner",
                    "--playbook",
                    "discussion",
                    "--title",
                    "DB設計",
                    "--discussion-context",
                    "窓口で2往復議論。本題はsourceテーブル分離の是非。",
                    "--spec",
                    "## 決まっていないこと\nテーブル分離",
                    "--dry-run",
                ]
            ).stdout
        )
        self.assertEqual(good_disc["token"], "urp")
        self.assertEqual(good_disc["playbooks"], ["planning/discussion"])
        self.assertTrue(good_disc["keepOpen"])
        self.assertEqual(good_disc["title"], "議論：DB設計")
        self.assertTrue(good_disc["spec"].startswith('urp\n<playbook name="planning/discussion">\n# 議論の席'))
        self.assertIn("## ここまでの経緯", good_disc["spec"])
        self.assertIn("--keep-open", good_disc["command"])

        # 4. Resident git-operator launch uses `urg`, attaches `ops/git-ops` playbook, and `--keep-open`
        g_out = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "git-operator", "--dry-run"]).stdout)
        self.assertEqual(g_out["token"], "urg")
        self.assertEqual(g_out["playbooks"], ["ops/git-ops"])
        self.assertTrue(g_out["keepOpen"])
        self.assertTrue(g_out["spec"].startswith('urg\n<playbook name="ops/git-ops">\n# Git / GitHub オペレーション'))

        # 5. Category-qualified and short playbook names both work (worker FE/BE/bugfix + architect architecture)
        fe_out = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--playbook", "dev/frontend", "--spec", "UI実装", "--dry-run"]).stdout)
        self.assertEqual(fe_out["playbooks"], ["dev/frontend"])
        self.assertTrue(fe_out["spec"].startswith('urw\n<playbook name="dev/frontend">\n# フロントエンド実装'))
        bf_out = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--playbook", "bugfix", "--spec", "不具合修正", "--dry-run"]).stdout)
        self.assertEqual(bf_out["playbooks"], ["dev/bugfix"])
        self.assertTrue(bf_out["spec"].startswith('urw\n<playbook name="dev/bugfix">\n# バグ修正'))
        arch_out = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "architect", "--playbook", "architecture", "--spec", "設計", "--dry-run"]).stdout)
        self.assertEqual(arch_out["token"], "ura")
        self.assertEqual(arch_out["playbooks"], ["dev/architecture"])
        self.assertTrue(arch_out["spec"].startswith('ura\n<playbook name="dev/architecture">\n# 技術設計'))

        # 6. Unknown playbook fails clearly
        bad_pb = _fgit(["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--playbook", "nonexistent", "--spec", "x", "--dry-run"], check=False)
        self.assertNotEqual(bad_pb.returncode, 0)
        self.assertIn("Unknown playbook", bad_pb.stderr)

    def test_same_factory_for_every_agent_and_no_post_tool_use(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-9", "--title", "parity"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        for place in (self.repo, wt):
            agy = json.loads((place / ".agents" / "hooks.json").read_text(encoding="utf-8"))["software-factory"]
            claude_cfg = json.loads((place / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            codex = json.loads((place / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("PostToolUse", agy)
            self.assertNotIn("PostToolUse", claude_cfg["hooks"])
            self.assertNotIn("PostToolUse", codex["hooks"])
            self.assertEqual(set(agy) - {"PreInvocation"}, set(claude_cfg["hooks"]) - {"UserPromptSubmit"}, place)
            self.assertEqual(set(codex), {"hooks"})
            self.assertEqual(set(codex["hooks"]), set(claude_cfg["hooks"]), place)
            self.assertEqual(claude_cfg["enabledPlugins"], {"ponytail@ponytail": False, "i-have-adhd@i-have-adhd": False})

        # Re-wiring preserves unrelated local Claude settings
        cc_file = wt / ".claude" / "settings.local.json"
        cc_file.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}}), encoding="utf-8")
        agents.wire_hooks(wt)
        rewritten = json.loads(cc_file.read_text(encoding="utf-8"))
        self.assertEqual(rewritten["permissions"], {"allow": ["Bash(ls:*)"]})
        self.assertEqual(set(rewritten["hooks"]), {"SessionStart", "UserPromptSubmit", "PreToolUse", "Stop"})

        outside = str(self.repo / "app.py")
        agy_deny = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "write_file", "args": {"Path": outside}}})
        claude_deny = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": outside}})
        self.assertEqual(agy_deny["decision"], "deny")
        self.assertEqual(claude_deny["hookSpecificOutput"]["permissionDecision"], "deny")

        patch = lambda path: {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": f"*** Begin Patch\n*** Update File: {path}\n@@\n+x\n*** End Patch"}}
        self.assertEqual(_hook("PreToolUse", patch(outside))["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(_hook("PreToolUse", patch("app.py")), {})

        scratch = os.path.realpath(f"/tmp/claude-{os.getuid()}") + "/proj/session/scratchpad/note.md"
        for cmd_payload in (
            {"tool_name": "Write", "tool_input": {"file_path": scratch}},
            {"tool_name": "Bash", "tool_input": {"command": "cat <<'EOF' > /dev/fd/1\nhi\nEOF"}},
            {"tool_name": "Bash", "tool_input": {"command": "git check-ignore -v app.py"}},
        ):
            res = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", **cmd_payload})
            self.assertEqual(res, {}, cmd_payload)

    def test_a_session_is_what_it_declares_and_ignores_factory_role_env(self) -> None:
        edit = lambda sid, env=None: _hook("PreToolUse", {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Write", "tool_input": {"file_path": str(self.repo / "app.py")}}, env)
        start = lambda sid: _hook("SessionStart", {"cwd": str(self.repo), "hook_event_name": "SessionStart", "session_id": sid, "source": "startup"})

        # Undeclared session passes through even if legacy FACTORY_ROLE env var is set (C3)
        self.assertEqual(start("plain"), {})
        self.assertEqual(edit("plain", {"FACTORY_ROLE": "concierge"}), {})

        said = _declare(self.repo, "urc", "tab-1")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("窓口（concierge）", said)
        self.assertEqual(edit("tab-1")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("窓口（concierge）", start("tab-1")["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(_declare(self.repo, "続きお願い", "tab-1"), {})

        spec = "You are a dispatched worker.\n=== TASK ===\nurs\n主題：ナレッジの定義"
        side_ctx = _declare(self.repo, spec, "tab-2")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("プランナー（planner）", side_ctx)
        self.assertIn("# 伝え方（全役割共通）", side_ctx)
        self.assertEqual(_declare(self.repo, "please check the urc value in ours", "tab-3"), {})

        tp = self.base / "transcript.jsonl"
        tp.write_text(json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nurc\n</USER_REQUEST>"}) + "\n", encoding="utf-8")
        agy = _hook("PreInvocation", {"cwd": str(self.repo), "conversationId": "agy-1", "transcriptPath": str(tp)})
        self.assertIn("窓口（concierge）", agy["injectSteps"][1]["systemMessage"]["systemMessage"])

    def test_automatic_takeover_on_urc_declaration(self) -> None:
        # Prepare a resident git-operator session and an open task
        _fgit(["register-session", "--repo", str(self.repo), "--role", "git-operator", "--session-id", "old-git", "--dispatch-id", "ctx_1"])
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-OPEN", "--title", "pending"]).stdout)

        # Declaring `urc` in a new tab automatically retires previous concierge + resident git and injects live factual state (no free-text handoff.md)
        res = _declare(self.repo, "urc", "new-tab")
        ctx_text = res["hookSpecificOutput"]["additionalContext"]
        self.assertIn("実状態スナップショット（自動取得）", ctx_text)
        self.assertIn("T-OPEN「pending」", ctx_text)
        self.assertIn(t["branch"], ctx_text)
        self.assertIn(t["worktreePath"], ctx_text)
        self.assertIn(CONCIERGE, ctx_text)
        self.assertIn("old-git", ctx_text)
        self.assertNotIn("handoff.md", ctx_text)
        self.assertIn("# 窓口運用・セッション起動（`ops/concierge.md`）", ctx_text)
        self.assertIn("## 工程ブループリント（`blueprint.yaml`）", ctx_text)

        # Verify blueprint.yaml stage/role/playbook references stay consistent
        bp_text = (ROOT / "blueprint.yaml").read_text(encoding="utf-8")
        stage_names = set(re.findall(r"^    ([a-z_]+):\s*$", bp_text, re.M))
        self.assertTrue({"discuss", "breakdown", "issue", "design", "implement", "review", "bugfix", "finish", "close"} <= stage_names)
        for role_ref in re.findall(r"^      role:\s*([a-z-]+)\s*$", bp_text, re.M):
            self.assertIn(role_ref, sessions.VALID_ROLES, f"unknown role in blueprint.yaml: {role_ref}")
        avail_pbs = set(launch.available_playbooks().keys())
        for pb_ref in re.findall(r"^      playbook:\s*([a-z/-]+)\s*$", bp_text, re.M):
            self.assertIn(pb_ref, avail_pbs, f"unknown playbook in blueprint.yaml: {pb_ref}")
        for pb_ref in re.findall(r"^        - ([a-z]+/[a-z-]+)\s*$", bp_text, re.M):
            self.assertIn(pb_ref, avail_pbs, f"unknown playbook list item in blueprint.yaml: {pb_ref}")
        for st_ref in re.findall(r"(?:^      to:\s*|^        - stage:\s*)([a-z_]+)\s*$", bp_text, re.M):
            self.assertIn(st_ref, stage_names | {"end"}, f"unknown target stage in blueprint.yaml: {st_ref}")

        stored = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual({k: v["role"] for k, v in stored.items()}, {"new-tab": "concierge"})
        self.assertIsNone(json.loads(_fgit(["git-agent", "--repo", str(self.repo)]).stdout)["gitAgent"])

    def test_concierge_edits_everything_but_product_source(self) -> None:
        write = lambda path: _hook("PreToolUse", {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": str(path)}})
        denied = lambda r: r.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-5", "--title", "src"]).stdout)
        (self.repo / ".gitignore").write_text("records/\n", encoding="utf-8")
        records = self.base / "records-repo"
        records.mkdir()
        _git(["init", "-b", "main"], records)

        self.assertTrue(denied(write(self.repo / "app.py")))
        self.assertTrue(denied(write(self.repo / "new_module.py")))
        self.assertTrue(denied(write(Path(t["worktreePath"]) / "app.py")))
        self.assertTrue(denied(write(ROOT / "roles" / "concierge.md")))
        self.assertFalse(denied(write(self.repo / "records" / "sent-log.txt")))
        self.assertFalse(denied(write(records / "customers.txt")))
        self.assertFalse(denied(write(self.base / "shared-skill" / "SKILL.md")))

    def test_agent_clis_started_by_product_code_are_not_factory_sessions(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-7", "--title", "llm"]).stdout)
        wt = Path(t["worktreePath"])
        worker_env = {"ORCA_AGENT_SESSION_ID": "orca-tab-of-the-worker"}
        said = _hook("UserPromptSubmit", {"cwd": str(wt), "hook_event_name": "UserPromptSubmit", "session_id": "worker-own", "prompt": "urw"}, worker_env)
        self.assertIn("ワーカー（worker）", said["hookSpecificOutput"]["additionalContext"])
        (wt / "test_app.py").write_text("raise SystemExit(1)\n", encoding="utf-8")

        self.assertEqual(_hook("Stop", {"cwd": str(wt), "hook_event_name": "Stop", "session_id": "worker-own"}, worker_env)["decision"], "block")
        child = lambda event, **extra: _hook(event, {"cwd": str(wt), "hook_event_name": event, "session_id": "llm-call-from-a-test", **extra}, worker_env)
        self.assertEqual(child("SessionStart", source="startup"), {})
        self.assertEqual(child("UserPromptSubmit", prompt="次の記録から事実を JSON で返して"), {})
        self.assertEqual(child("Stop"), {})
        self.assertEqual(child("PreToolUse", tool_name="Write", tool_input={"file_path": str(self.repo / "app.py")}), {})

    def test_redirect_to_a_variable_path_and_heredocs(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-8", "--title", "probe"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        bash_w = lambda cmd: _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}})
        scratch = os.path.realpath(f"/tmp/claude-{os.getuid()}") + "/p/s/scratchpad"
        self.assertEqual(bash_w(f"S={scratch}; P=$S/probe; echo x > $P/checks.log"), {})
        self.assertEqual(bash_w(f"O={self.repo}; echo x > $O/app.py")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(bash_w("echo x > $UNKNOWN_FACTORY_TEST_VAR/out.log"), {})

        bash_c = lambda cmd, sid=CONCIERGE: _hook("PreToolUse", {"cwd": str(self.repo), "session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}})
        self.assertEqual(bash_c("cat <<'EOF' > .factory/work/decisions/note.md\n> STEP 1\n> できた\nEOF"), {})
        self.assertEqual(bash_c("cat <<'EOF' > .factory/work/handoff.md\n> STEP 1\nEOF")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(bash_c('orca orchestration send --to dispatch:ctx_1 --subject hi --body "$(cat <<\'EOF\'\n> できた\nEOF\n)"'), {})
        self.assertEqual(bash_c("cat <<'EOF' > app.py\nhello\nEOF")["hookSpecificOutput"]["permissionDecision"], "deny")
        _declare(self.repo, "urg", GIT_AGENT)
        self.assertEqual(bash_c("echo $(git status 2>/dev/null)", GIT_AGENT), {})
        self.assertEqual(bash_c("((git status 2>/dev/null))", GIT_AGENT), {})
        self.assertEqual(bash_c("(echo x > app.py)")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_git_agent_resolves_true_orca_session_id_in_either_order(self) -> None:
        # Order 1: `urg` declares first, then concierge registers with a structworker handle
        _hook(
            "UserPromptSubmit",
            {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "session_id": "claude-git-1", "prompt": "urg"},
            {"ORCA_AGENT_SESSION_ID": "orca-git-real-1"},
        )
        sess = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(sessions.resolve_git_orca_session_id(sess, "structworker-uuid-1", "ctx_1", {"orca-git-real-1"}), "orca-git-real-1")
        sess["orca-git-real-1"]["dispatchId"] = "ctx_1"
        self.assertIsNone(sessions.resolve_git_orca_session_id(sess, "structworker-uuid-2", "ctx_2", {"orca-git-real-1"}))

        # Order 2: concierge registers first, then `urg` declares and backfills `orcaSessionId`
        ga_path = self.repo / ".factory" / "git-agent.json"
        ga_path.write_text(json.dumps({"role": "git", "dispatchId": "ctx_2", "sessionId": "structworker-uuid-2"}), encoding="utf-8")
        _hook(
            "UserPromptSubmit",
            {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "session_id": "claude-git-2", "prompt": "urg"},
            {"ORCA_AGENT_SESSION_ID": "orca-git-real-2"},
        )
        ga = json.loads(ga_path.read_text(encoding="utf-8"))
        self.assertEqual(ga["dispatchId"], "ctx_2")
        self.assertEqual(ga["sessionId"], "orca-git-real-2")
        self.assertEqual(ga["orcaSessionId"], "orca-git-real-2")
        self.assertEqual(ga["terminalId"], "structworker-uuid-2")

    def test_work_documents_unified_rules_with_custom_work_dir(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["workDir"] = "notes/work"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        work = os.path.realpath(self.repo / "notes" / "work")

        def write(cwd: Path, path: str, sid: str = CONCIERGE) -> dict:
            return _hook("PreToolUse", {"cwd": str(cwd), "session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": path}})

        deny = lambda r: r["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(deny(write(self.repo, f"{work}/handoff.md")), "deny")
        self.assertEqual(write(self.repo, f"{work}/decisions/auth.md"), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-1/review.md"), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-1/draft.md"), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-1/report.md"), {})
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-1/spec.md")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-1/spec.html")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-1/design.html")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/T-1/report.md")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-1/random.html")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/random.json")), "deny")
        self.assertEqual(write(self.repo, f"/tmp/factory/{self.repo.name}/git-finish.md"), {})
        self.assertEqual(deny(write(self.repo, str(self.repo / "app.py"))), "deny")
        self.assertEqual(deny(write(self.repo, str(self.repo / ".factory" / "handoff.md"))), "deny")
        self.assertEqual(deny(write(self.repo, str(self.repo / ".factory" / "tasks.json"))), "deny")
        self.assertEqual(write(self.repo, str(self.repo / ".factory" / "project-rule.md")), {})

        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-1", "--title", "docs"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        self.assertEqual(write(wt, f"{work}/active/T-1/report.md", WORKER), {})
        self.assertEqual(deny(write(wt, f"{work}/active/T-1/review.md", WORKER)), "deny")
        self.assertEqual(deny(write(wt, f"{work}/active/T-1/spec.html", WORKER)), "deny")
        self.assertEqual(write(wt, f"/tmp/factory/{self.repo.name}/probe.json", WORKER), {})
        self.assertEqual(deny(write(wt, f"{work}/active/T-1/probe.json", WORKER)), "deny")
        self.assertEqual(deny(write(wt, str(wt / ".factory" / "report.md"), WORKER)), "deny")
        self.assertEqual(deny(write(wt, str(wt / ".claude" / "settings.local.json"), WORKER)), "deny")
        self.assertEqual(write(wt, str(wt / "app.py"), WORKER), {})

        active_t1 = Path(work) / "active" / "T-1"
        active_t1.mkdir(parents=True, exist_ok=True)
        (active_t1 / "report.md").write_text("urw\n", encoding="utf-8")
        closed = json.loads(_fgit(["close", "--repo", str(self.repo), "--task", "T-1", "--outcome", "merged-pr", "--pr", "https://example/pr/1"]).stdout)
        self.assertEqual(closed["status"], "merged")
        self.assertTrue(closed["docsCleaned"])
        self.assertFalse(active_t1.exists())

        guide = _hook("SessionStart", {"cwd": str(self.repo)})["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(work, guide)
        self.assertIn(f"/tmp/factory/{self.repo.name}", guide)

    def test_quota_defaults_to_claude_and_picks_opposite_vendor_reviewer(self) -> None:
        q1 = launch.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 20}}, "codex": {"status": "ok", "weekly": {"usedPercent": 5}}})
        self.assertEqual(q1["recommended"]["agent"], "claude")
        self.assertEqual(q1["recommended"]["model"], "claude-opus-5-5")
        self.assertEqual(q1["reviewer"]["agent"], "codex")
        self.assertIn("--agent codex", q1["reviewerFlags"])
        self.assertFalse(q1["askUser"])

        q2 = launch.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 90}}, "codex": {"status": "ok", "weekly": {"usedPercent": 15}}})
        self.assertEqual(q2["recommended"]["agent"], "codex")
        self.assertEqual(q2["recommended"]["model"], "gpt-6-astra")
        self.assertEqual(q2["reviewer"]["agent"], "codex")
        self.assertFalse(q2["askUser"])

        q2b = launch.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 20}}, "codex": {"status": "ok", "weekly": {"usedPercent": 90}}})
        self.assertEqual(q2b["recommended"]["agent"], "claude")
        self.assertEqual(q2b["reviewer"]["agent"], "claude")

        q3 = launch.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 90}}, "codex": {"status": "ok", "weekly": {"usedPercent": 88}}})
        self.assertTrue(q3["askUser"])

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

    def test_role_token_header_only_and_no_mid_session_overwrite(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-TOK", "--title", "tok"]).stdout)
        wt = Path(t["worktreePath"])

        # Discussion spec starting with mismatched token must be rejected BEFORE context injection
        bad_disc = _fgit(
            [
                "launch", "--repo", str(self.repo), "--role", "planner", "--playbook", "discussion", "--title", "設計",
                "--discussion-context", "十分な長さの事前経緯テキストです。",
                "--spec", "urw\n設計の論点", "--dry-run",
            ],
            check=False,
        )
        self.assertNotEqual(bad_disc.returncode, 0)

        # Review spec embedding worker spec (`urw`) or `- urc` bullet stays `reviewer` (read-only) and never retires concierge
        rev_spec = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "reviewer", "--task", "T-TOK", "--spec", "レビュー\n\n## 実装spec\nurw\n- urc\n確認", "--dry-run"]).stdout
        )["spec"]
        _declare(wt, rev_spec, "rev-clean")
        edit_res = _hook("PreToolUse", {"cwd": str(wt), "session_id": "rev-clean", "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": str(wt / "app.py")}})
        self.assertEqual(edit_res["hookSpecificOutput"]["permissionDecision"], "deny")

        # Already-declared concierge is NOT reclassified by pasting `urw` on a later prompt
        _declare(self.repo, "urw\nこれをワーカーに渡して", CONCIERGE)
        sess = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(sess[CONCIERGE]["role"], "concierge")
        self.assertEqual(sess["rev-clean"]["role"], "reviewer")

    def test_factory_git_role_gate_and_worker_project_rule_protection(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-FG", "--title", "fg"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        _declare(self.repo, "urs", SIDE)
        _declare(self.repo, "urg", GIT_AGENT)

        bash = lambda cwd, sid, cmd: _hook("PreToolUse", {"cwd": str(cwd), "session_id": sid, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})["decision"]
        # worker & side cannot invoke launch / finish / close / register-session, but can run readonly status
        for sid, cwd in ((WORKER, wt), (SIDE, self.repo)):
            self.assertEqual(bash(cwd, sid, f"{FGIT} launch --repo {self.repo} --role side --spec hi --dry-run"), "deny")
            self.assertEqual(bash(cwd, sid, f"{FGIT} finish --repo {self.repo} --task T-FG"), "deny")
            self.assertEqual(bash(cwd, sid, f"{FGIT} register-session --repo {self.repo} --role git"), "deny")
            self.assertEqual(bash(cwd, sid, f"{FGIT} status --repo {self.repo}"), "allow")

        # concierge can launch & inspect git-agent, but must delegate start/finish/close to resident git
        self.assertEqual(bash(self.repo, CONCIERGE, f"{FGIT} launch --repo {self.repo} --role side --spec hi --dry-run"), "allow")
        self.assertEqual(bash(self.repo, CONCIERGE, f"{FGIT} git-agent --repo {self.repo}"), "allow")
        self.assertEqual(bash(self.repo, CONCIERGE, f"{FGIT} finish --repo {self.repo} --task T-FG"), "deny")

        # git can execute start/finish/close
        self.assertEqual(bash(self.repo, GIT_AGENT, f"{FGIT} finish --repo {self.repo} --task T-FG"), "allow")

        # worker cannot overwrite main_repo/.factory/project-rule.md
        pr_res = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": str(self.repo / ".factory" / "project-rule.md")}})
        self.assertEqual(pr_res["hookSpecificOutput"]["permissionDecision"], "deny")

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

    def test_git_safety_tokens_quoted_redirects_and_heredoc_safety(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["protectedBranches"] = ["main"]
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        _declare(self.repo, "urg", GIT_AGENT)

        bash = lambda sid, cmd: _hook("PreToolUse", {"cwd": str(self.repo), "session_id": sid, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})["decision"]
        # git -C destructive & protected-branch push variants are all blocked
        for dangerous in (
            f"git -C {self.repo} reset --hard HEAD",
            f"git -C {self.repo} push --force origin feat",
            f"git -C {self.repo} clean -fdx",
            "git push",
            "git push origin HEAD:refs/heads/main",
            "git push origin +main",
        ):
            self.assertEqual(bash(GIT_AGENT, dangerous), "deny", dangerous)

        # Heredoc mentioning `git reset --hard` in its body is NOT false-positive blocked
        self.assertEqual(bash(GIT_AGENT, f"cat <<'EOF' > /tmp/factory/{self.repo.name}/note.md\nDo not run git reset --hard\nEOF"), "allow")

        # Quoted, no-space, and `&>` redirections are blocked by shlex-based policy
        for redir in (
            'echo pwn > "app.py"',
            'echo pwn > ".factory/sessions.json"',
            "echo pwn>app.py",
            "echo pwn &> app.py",
        ):
            self.assertEqual(bash(CONCIERGE, redir), "deny", redir)

    def test_resident_git_launch_registers_and_antigravity_prereg_declares(self) -> None:
        mock_bin = self.base / "mock_bin_git"
        mock_bin.mkdir()
        mock_orca = mock_bin / "orca"
        mock_orca.write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            "if sys.argv[1:3] == ['agent', 'list']:\n"
            "    print(json.dumps({'result': {'agents': [{'orcaSessionId': 'orca-git-live'}]}}))\n"
            "elif sys.argv[1:3] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'error'}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif '--json' not in sys.argv:\n"
            "    print('Started git worker (plain text without --json)')\n"
            "else:\n"
            "    print(json.dumps({'result': {'dispatchId': 'disp-auto-1', 'sessionId': 'structworker_1'}}))\n",
            encoding="utf-8",
        )
        mock_orca.chmod(mock_orca.stat().st_mode | stat.S_IXUSR)
        menv = {"PATH": f"{mock_bin}:{os.environ['PATH']}", "FACTORY_ORCA_LIVE": "1"}

        # Unavailable provider (claude=error) is NOT selected as reviewer
        q = json.loads(_fgit(["quota"], env_extra=menv).stdout)
        self.assertEqual(q["recommended"]["agent"], "codex")
        self.assertEqual(q["reviewer"]["agent"], "codex")

        # `launch --role git-operator` automatically registers git-agent.json and git-agent does NOT prematurely report closed
        gl = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "git-operator"], env_extra=menv).stdout)
        self.assertEqual(gl["registered"]["dispatchId"], "disp-auto-1")
        ga_before = json.loads(_fgit(["git-agent", "--repo", str(self.repo)], env_extra=menv).stdout)
        self.assertIsNotNone(ga_before["gitAgent"])

        # Pre-registered Antigravity git session runs `declare()` on first PreInvocation and backfills orcaSessionId
        tp = self.base / "git_t.jsonl"
        tp.write_text(json.dumps({"type": "USER_INPUT", "content": "urg\n待機"}) + "\n", encoding="utf-8")
        pi = _hook("PreInvocation", {"cwd": str(self.repo), "conversationId": "agy-git-1", "transcriptPath": str(tp)}, {**menv, "ORCA_AGENT_SESSION_ID": "orca-git-live"})
        self.assertTrue(pi.get("injectSteps"))
        ga_after = json.loads((self.repo / ".factory" / "git-agent.json").read_text(encoding="utf-8"))
        self.assertEqual(ga_after["orcaSessionId"], "orca-git-live")

        # Stale git-agent.json is always removed when a new concierge declares `urc` even if sessions.json was cleared
        (self.repo / ".factory" / "sessions.json").write_text("{}\n", encoding="utf-8")
        _declare(self.repo, "urc", "fresh-concierge")
        self.assertFalse((self.repo / ".factory" / "git-agent.json").exists())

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

    def test_launch_supports_model_effort_and_worktree_overrides(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-OPT", "--title", "opts"]).stdout)

        # 1. Explicit --model and --effort override defaults
        o1 = json.loads(
            _fgit([
                "launch", "--repo", str(self.repo), "--role", "architect",
                "--agent", "claude", "--model", "claude-sonnet-4-6", "--effort", "medium",
                "--spec", "Investigate", "--dry-run",
            ]).stdout
        )
        self.assertEqual(o1["profile"], {"agent": "claude", "model": "claude-sonnet-4-6", "effort": "medium"})
        self.assertIn("--model", o1["command"])
        self.assertIn("claude-sonnet-4-6", o1["command"])
        self.assertIn("--effort", o1["command"])
        self.assertIn("medium", o1["command"])
        self.assertIn("--json", o1["command"])

        # 2. Non-default agent (e.g. antigravity) without --model omits both --model and --effort
        o2 = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "architect", "--agent", "antigravity", "--spec", "Investigate", "--dry-run"]).stdout
        )
        self.assertEqual(o2["profile"], {"agent": "antigravity"})
        self.assertNotIn("--model", o2["command"])
        self.assertNotIn("--effort", o2["command"])

        # 3. --effort without --model on a non-default agent fails clearly instead of producing an invalid orca command
        bad_eff = _fgit(
            ["launch", "--repo", str(self.repo), "--role", "architect", "--agent", "antigravity", "--effort", "high", "--spec", "Investigate", "--dry-run"],
            check=False,
        )
        self.assertNotEqual(bad_eff.returncode, 0)
        self.assertIn("--model", bad_eff.stderr)

        # 4. --agent antigravity with both --model and --effort passes both
        o3 = json.loads(
            _fgit([
                "launch", "--repo", str(self.repo), "--role", "architect",
                "--agent", "antigravity", "--model", "gemini-4-neon", "--effort", "high",
                "--spec", "Investigate", "--dry-run",
            ]).stdout
        )
        self.assertEqual(o3["profile"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})
        self.assertIn("--model", o3["command"])
        self.assertIn("--effort", o3["command"])

        # 5. --role architect/planner with --task resolves that task's worktree; explicit --worktree overrides it
        o4 = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "architect", "--task", "T-OPT", "--spec", "Inspect task wt", "--dry-run"]).stdout
        )
        self.assertEqual(o4["worktree"], f"path:{t['worktreePath']}")

        o5 = json.loads(
            _fgit([
                "launch", "--repo", str(self.repo), "--role", "planner", "--playbook", "discussion",
                "--task", "T-OPT", "--worktree", "id:custom-wt-1",
                "--discussion-context", "十分な長さの議論の事前経緯です。",
                "--spec", "論点", "--dry-run",
            ]).stdout
        )
        self.assertEqual(o5["worktree"], "id:custom-wt-1")

    def test_concierge_blocked_from_reading_product_source_directly(self) -> None:
        _declare(self.repo, "urc", CONCIERGE)
        _declare(self.repo, "ura", SIDE)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-RD", "--title", "read guard"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)

        # Concierge reading tracked source in main repo or worktree -> denied (Claude + Antigravity)
        r_main = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": CONCIERGE, "hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": str(self.repo / "app.py")}})
        self.assertEqual(r_main["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("[CONTEXT-GUARD:concierge]", r_main["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("--role planner|architect|reviewer", r_main["hookSpecificOutput"]["permissionDecisionReason"])

        r_wt = _hook("PreToolUse", {"cwd": str(self.repo), "conversationId": CONCIERGE, "hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(wt / "app.py")}}})
        self.assertEqual(r_wt["decision"], "deny")
        self.assertIn("[CONTEXT-GUARD:concierge]", r_wt["reason"])

        # Concierge reading docs_dir, .factory/project-rule.md, tmp_dir, engine roles, or tracked markdown docs/skills -> allowed
        handoff = self.repo / ".factory" / "work" / "handoff.md"
        handoff.parent.mkdir(parents=True, exist_ok=True)
        handoff.write_text("# handoff\n", encoding="utf-8")
        prule = self.repo / ".factory" / "project-rule.md"
        prule.write_text("# rule\n", encoding="utf-8")
        guide_doc = self.repo / "docs" / "guides" / "github-guide.md"
        guide_doc.parent.mkdir(parents=True, exist_ok=True)
        guide_doc.write_text("# guide\n", encoding="utf-8")
        skill_doc = self.repo / ".agents" / "skills" / "demo" / "SKILL.md"
        skill_doc.parent.mkdir(parents=True, exist_ok=True)
        skill_doc.write_text("# skill\n", encoding="utf-8")
        for ok_path in (handoff, prule, guide_doc, skill_doc, ROOT / "roles" / "concierge.md"):
            r_ok = _hook("PreToolUse", {"cwd": str(self.repo), "conversationId": CONCIERGE, "hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(ok_path)}}})
            self.assertEqual(r_ok["decision"], "allow", f"concierge should be allowed to read {ok_path}")

        # Concierge running read-only `gh` subcommands (label list, run list, release view, search issues) -> allowed; write -> denied
        for ro_cmd in ("gh label list", "gh run list --limit 5", "gh release view v1", "gh search issues foo"):
            r_gh_ok = _hook("PreToolUse", {"cwd": str(self.repo), "conversationId": CONCIERGE, "hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": ro_cmd}}})
            self.assertEqual(r_gh_ok["decision"], "allow", f"concierge should be allowed to run `{ro_cmd}`")
        r_gh_deny = _hook("PreToolUse", {"cwd": str(self.repo), "conversationId": CONCIERGE, "hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "gh label create foo"}}})
        self.assertEqual(r_gh_deny["decision"], "deny")
        self.assertIn("[GIT-GATE:concierge]", r_gh_deny["reason"])

        # Read-only `git branch` with value-taking flags (`--contains <sha>`, `--sort=...`, `--merged main`, `--list <pat>`) -> allowed; write -> denied
        for ro_br in (
            "git branch -a --sort=-committerdate",
            "git branch --contains 065ead40",
            "git branch --merged main",
            "git branch --list 'feat/*'",
        ):
            r_br_ok = _hook("PreToolUse", {"cwd": str(self.repo), "conversationId": CONCIERGE, "hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": ro_br}}})
            self.assertEqual(r_br_ok["decision"], "allow", f"concierge should be allowed to run `{ro_br}`")
        for wr_br in ("git branch new-feat", "git branch -d old-feat", "git branch --contains 065ead40 extra-arg"):
            r_br_deny = _hook("PreToolUse", {"cwd": str(self.repo), "conversationId": CONCIERGE, "hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": wr_br}}})
            self.assertEqual(r_br_deny["decision"], "deny", f"concierge should be denied `{wr_br}`")

        # Side and worker sessions can read product source freely
        r_side = _hook("PreToolUse", {"cwd": str(self.repo), "conversationId": SIDE, "hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(self.repo / "app.py")}}})
        self.assertEqual(r_side["decision"], "allow")
        r_wrk = _hook("PreToolUse", {"cwd": str(wt), "conversationId": WORKER, "hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(wt / "app.py")}}})
        self.assertEqual(r_wrk["decision"], "allow")

    def test_readonly_specialist_boundaries_and_issue_playbook(self) -> None:
        PLANNER = "planner-session"
        ARCHITECT = "architect-session"
        REVIEWER = "reviewer-session"
        _declare(self.repo, "urp", PLANNER)
        _declare(self.repo, "ura", ARCHITECT)
        _declare(self.repo, "urr", REVIEWER)
        _declare(self.repo, "urg", GIT_AGENT)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-ISS", "--title", "Issue Gate"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)

        # External GitHub writes (`gh issue create/edit/comment` included) are strictly limited to `git-operator`
        for gh_cmd in (
            'gh issue create --title "Backend: add endpoint" --body-file /tmp/factory/b.md',
            'gh issue edit 123 --body-file /tmp/factory/b.md',
            'gh issue comment 123 --body "updated"',
            "gh issue close 123",
            'gh pr create --title "x" --body "y"',
            "git commit -m no",
        ):
            for sid in (PLANNER, ARCHITECT, REVIEWER):
                res_a = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": sid, "toolCall": {"name": "run_command", "args": {"CommandLine": gh_cmd}}})
                self.assertEqual(res_a["decision"], "deny", f"{sid} should be denied: {gh_cmd}")
            res_g = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": gh_cmd}}})
            self.assertEqual(res_g["decision"], "allow", f"git-operator should be allowed: {gh_cmd}")

        # `handoff.md` is retired for all roles; `.factory/project-rule.md` is owned exclusively by `concierge`
        work = os.path.realpath(self.repo / ".factory" / "work")
        def write(cwd: Path, path: str, sid: str) -> dict:
            return _hook("PreToolUse", {"cwd": str(cwd), "session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": path}})
        deny = lambda r: r["hookSpecificOutput"]["permissionDecision"]

        self.assertEqual(deny(write(self.repo, f"{work}/handoff.md", CONCIERGE)), "deny")
        self.assertEqual(write(self.repo, str(self.repo / ".factory" / "project-rule.md"), CONCIERGE), {})
        for sid, cwd in ((PLANNER, self.repo), (ARCHITECT, self.repo), (REVIEWER, self.repo), (WORKER, wt), (GIT_AGENT, self.repo)):
            self.assertEqual(deny(write(cwd, f"{work}/handoff.md", sid)), "deny", f"{sid} must not write handoff.md")
            self.assertEqual(deny(write(cwd, str(self.repo / ".factory" / "project-rule.md"), sid)), "deny", f"{sid} must not write project-rule.md")

        # Per-specialist working doc boundaries
        self.assertEqual(write(self.repo, f"{work}/decisions/arch.md", PLANNER), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-ISS/draft.md", PLANNER), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-ISS/report.md", PLANNER), {})
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-ISS/review.md", PLANNER)), "deny")

        self.assertEqual(write(self.repo, f"{work}/active/T-ISS/report.md", ARCHITECT), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-ISS/draft.md", ARCHITECT), {})
        self.assertEqual(deny(write(self.repo, f"{work}/decisions/arch.md", ARCHITECT)), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-ISS/review.md", ARCHITECT)), "deny")

        self.assertEqual(write(self.repo, f"{work}/active/T-ISS/review.md", REVIEWER), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-ISS/report.md", REVIEWER), {})
        self.assertEqual(deny(write(self.repo, f"{work}/decisions/arch.md", REVIEWER)), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-ISS/draft.md", REVIEWER)), "deny")

        self.assertEqual(deny(write(wt, f"{work}/decisions/arch.md", WORKER)), "deny")
        self.assertEqual(deny(write(wt, f"{work}/active/T-ISS/review.md", WORKER)), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-ISS/report.md", GIT_AGENT)), "deny")

        # `factory-git launch --role planner --playbook issue` uses `urp`, prefixes title with `Issue：`, and embeds playbooks/planning/issue.md once
        out = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "planner", "--playbook", "issue", "--title", "検索改善", "--spec", "背景：検索が遅い", "--dry-run"]).stdout
        )
        self.assertEqual(out["token"], "urp")
        self.assertEqual(out["playbooks"], ["planning/issue"])
        self.assertEqual(out["title"], "Issue：検索改善")
        self.assertFalse(out["keepOpen"])
        self.assertTrue(out["spec"].startswith('urp\n<playbook name="planning/issue">\n# Issue の建て方・書き方'))
        self.assertIn("分ける実益があるときだけ分割する", out["spec"])
        self.assertIn("背景：検索が遅い", out["spec"])

        # Does not double-prefix `Issue：` or duplicate the guide if already present
        out2 = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "planner", "--playbook", "issue", "--title", "Issue：既存タイトル", "--spec", "# Issue の建て方・書き方\n本文", "--dry-run"]).stdout
        )
        self.assertEqual(out2["title"], "Issue：既存タイトル")
        self.assertEqual(out2["spec"].count("# Issue の建て方・書き方"), 1)

    def test_design_role_isolated_to_worktree_and_blocks_management_pollution(self) -> None:
        # `--role designer` requires `--task` so artifacts stay confined inside an isolated worktree
        no_task = _fgit(["launch", "--repo", str(self.repo), "--role", "designer", "--spec", "ゴール", "--dry-run"], check=False)
        self.assertNotEqual(no_task.returncode, 0)
        self.assertIn("--task", no_task.stderr)

        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-DES", "--title", "Report Design"]).stdout)
        t2 = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-DES2", "--title", "Other Task"]).stdout)
        wt = Path(t["worktreePath"])
        wt2 = Path(t2["worktreePath"])
        out = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "designer", "--task", "T-DES", "--spec", "一次資料：共有図", "--dry-run"]).stdout
        )
        self.assertEqual(out["token"], "urd")
        self.assertEqual(out["playbooks"], ["design/ui-design"])
        self.assertEqual(out["title"], "デザイン：Report Design")
        self.assertTrue(out["keepOpen"])
        self.assertTrue(out["spec"].startswith('urd\n<playbook name="design/ui-design">\n# UI デザイン'))
        self.assertIn("一次資料：共有図", out["spec"])

        # No double prefix on `デザイン：`
        out2 = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "designer", "--task", "T-DES", "--title", "デザイン：既存", "--spec", "本文", "--dry-run"]).stdout
        )
        self.assertEqual(out2["title"], "デザイン：既存")

        DESIGN = "design-sid"
        decl_out = _declare(wt, "urd", DESIGN)
        self.assertIn("# デザイナー（designer）", decl_out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("# 伝え方（全役割共通）", decl_out["hookSpecificOutput"]["additionalContext"])
        _declare(wt, "urw", WORKER)
        _declare(self.repo, "ura", SIDE)
        _declare(self.repo, "urc", CONCIERGE)

        def write(cwd: Path, path: str, sid: str) -> dict:
            return _hook("PreToolUse", {"cwd": str(cwd), "session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": path}})

        deny = lambda r: r["hookSpecificOutput"]["permissionDecision"]
        # Designer can write only the 2 allowed design artifacts inside its assigned worktree's `.factory/design/`
        for fname in ("design.html", "design.md"):
            self.assertEqual(write(wt, str(wt / ".factory" / "design" / fname), DESIGN), {}, f"should allow {fname}")
        for disallowed in ("wireframe.html", "design-brief.md", "extra.js"):
            self.assertEqual(deny(write(wt, str(wt / ".factory" / "design" / disallowed), DESIGN)), "deny")
        # Designer cannot write into another worktree, main repo, shared `docs_dir`, project-rule, product source, or run `gh issue create`
        self.assertEqual(deny(write(wt, str(wt2 / ".factory" / "design" / "design.html"), DESIGN)), "deny")
        self.assertEqual(deny(write(self.repo, str(self.repo / ".factory" / "design" / "design.html"), DESIGN)), "deny")
        self.assertEqual(deny(write(wt, str(self.repo / ".factory" / "work" / "active" / "T-DES" / "report.md"), DESIGN)), "deny")
        self.assertEqual(deny(write(wt, str(self.repo / ".factory" / "project-rule.md"), DESIGN)), "deny")
        self.assertEqual(deny(write(wt, str(wt / "app.py"), DESIGN)), "deny")
        gh_des = _hook("PreToolUse", {"cwd": str(wt), "session_id": DESIGN, "toolCall": {"name": "run_command", "args": {"CommandLine": 'gh issue create --title "x"'}}})
        self.assertEqual(gh_des["decision"], "deny")
        # Side and worker cannot write into `.factory/design/`
        self.assertEqual(deny(write(wt, str(wt / ".factory" / "design" / "design.html"), SIDE)), "deny")
        self.assertEqual(deny(write(wt, str(wt / ".factory" / "design" / "design.html"), WORKER)), "deny")
        self.assertEqual(write(wt, str(wt / "app.py"), WORKER), {})

        # Create design artifact and verify concierge can read it, finish never commits it, and close removes it
        ddir = wt / ".factory" / "design"
        ddir.mkdir(parents=True, exist_ok=True)
        (ddir / "design.html").write_text("<h1>design</h1>\n", encoding="utf-8")
        (ddir / "design.md").write_text("# design\n", encoding="utf-8")
        r_conc = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "conversationId": CONCIERGE, "hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(ddir / "design.html")}}},
        )
        self.assertEqual(r_conc["decision"], "allow")

        (wt / "app.py").write_text("def add(a, b):\n    # implemented from design\n    return a + b\n", encoding="utf-8")
        _fgit(["finish", "--repo", str(self.repo), "--task", "T-DES"])
        committed = _git(["show", "--name-only", "--pretty=format:", "HEAD"], wt).stdout.splitlines()
        self.assertIn("app.py", committed)
        self.assertFalse(any(".factory/design" in p for p in committed))

        closed = json.loads(_fgit(["close", "--repo", str(self.repo), "--task", "T-DES", "--outcome", "merged-local", "--into", "main"]).stdout)
        self.assertTrue(closed["worktreeRemoved"])
        self.assertFalse(ddir.exists())
        _fgit(["close", "--repo", str(self.repo), "--task", "T-DES2", "--outcome", "discarded"])

    def test_markdown_bold_blocked_in_writes_patches_and_gh(self) -> None:
        _declare(self.repo, "urp", SIDE)
        _declare(self.repo, "urg", GIT_AGENT)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-BOLD", "--title", "No Bold"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        doc_path = str(self.repo / ".factory" / "work" / "active" / "T-BOLD" / "draft.md")

        def write_md(content: str, path: str = doc_path, sid: str = SIDE, cwd: Path = self.repo) -> dict:
            return _hook(
                "PreToolUse",
                {"cwd": str(cwd), "session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": path, "content": content}},
            )

        # Bold syntax (`**...**`, `***...***`, `__...__`) in Markdown is denied
        for bad in ("- **結論**：修正した\n", "ここは ***最重要*** です\n", "これは __強調__ です\n"):
            res = write_md(bad)
            self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "deny", f"should deny bold: {bad!r}")
            self.assertIn("[STYLE:", res["hookSpecificOutput"]["permissionDecisionReason"])

        # Legitimate non-bold Markdown syntax and code blocks are allowed
        safe_md = (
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
        self.assertEqual(write_md(safe_md), {})

        # Non-markdown files are unaffected
        self.assertEqual(write_md('s = "**not markdown**"\n', path=str(wt / "app.py"), sid=WORKER, cwd=wt), {})

        # Partial edit preserving existing bold in context is allowed; adding new bold is denied
        edit_keep = _hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "session_id": SIDE,
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": doc_path, "old_string": "**既存**\n古い文", "new_string": "**既存**\n新しい文"},
            },
        )
        self.assertEqual(edit_keep, {})
        edit_add = _hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "session_id": SIDE,
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": doc_path, "old_string": "古い文", "new_string": "**新規太字**の文"},
            },
        )
        self.assertEqual(edit_add["hookSpecificOutput"]["permissionDecision"], "deny")

        # `apply_patch` adding bold to Markdown is denied; plain text is allowed
        patch_bad = f"*** Begin Patch\n*** Add File: {doc_path}\n+# 見出し\n+- **NG**: 太字\n*** End Patch\n"
        patch_ok = f"*** Begin Patch\n*** Add File: {doc_path}\n+# 見出し\n+- OK: プレーン\n*** End Patch\n"
        r_pbad = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "apply_patch", "args": {"command": patch_bad}}})
        r_pok = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "apply_patch", "args": {"command": patch_ok}}})
        self.assertEqual(r_pbad["decision"], "deny")
        self.assertEqual(r_pok["decision"], "allow")

        # Shell heredoc writing bold to `.md` is denied
        r_hdoc = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "run_command", "args": {"CommandLine": f"cat <<'EOF' > {doc_path}\n**だめ**\nEOF"}}},
        )
        self.assertEqual(r_hdoc["decision"], "deny")

        # `gh pr/issue` body and body-file checks apply even to `git-operator`
        r_gh_body_bad = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": 'gh pr create --title "t" --body "## 概要\n- **変更点**: A"'}}},
        )
        self.assertEqual(r_gh_body_bad["decision"], "deny")
        self.assertIn("[STYLE:", r_gh_body_bad["reason"])

        r_gh_body_ok = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": 'gh pr create --title "t" --body "## 概要\n- 変更点: A"'}}},
        )
        self.assertEqual(r_gh_body_ok["decision"], "allow")

        body_bad_file = Path(f"/tmp/factory/{self.repo.name}/pr-bad.md")
        body_bad_file.parent.mkdir(parents=True, exist_ok=True)
        body_bad_file.write_text("## 背景\n**太字あり**\n", encoding="utf-8")
        r_gh_file_bad = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": f'gh issue create --title "t" --body-file "{body_bad_file}"'}}},
        )
        self.assertEqual(r_gh_file_bad["decision"], "deny")

        body_ok_file = Path(f"/tmp/factory/{self.repo.name}/pr-ok.md")
        body_ok_file.write_text("## 背景\n太字なし\n", encoding="utf-8")
        r_gh_file_ok = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": f'gh issue create --title "t" --body-file "{body_ok_file}"'}}},
        )
        self.assertEqual(r_gh_file_ok["decision"], "allow")

    def test_orca_inline_visual_blocked_and_standalone_html_allowed(self) -> None:
        _declare(self.repo, "urc", CONCIERGE)
        _declare(self.repo, "urp", SIDE)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-V", "--title", "Visual"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)

        skill_path = "/Applications/Orca.app/Contents/Resources/native-chat-visuals/skills/orca-chat-visuals/SKILL.md"
        scratch_html = os.path.expanduser("~/Library/Application Support/orca/chat-scratch/sess-1/report.html")

        # Reading the inline-visual skill is denied across roles (including undeclared)
        for sid, cwd in ((CONCIERGE, self.repo), (SIDE, self.repo), (WORKER, wt), ("", self.repo)):
            res_r = _hook(
                "PreToolUse",
                {"cwd": str(cwd), "session_id": sid, "toolCall": {"name": "read_file", "args": {"Path": skill_path}}},
            )
            self.assertEqual(res_r["decision"], "deny")
            self.assertIn("[STYLE:", res_r["reason"])

        # Writing into Orca chat-scratch is denied across roles via write_file, apply_patch, and shell
        for sid, cwd in ((CONCIERGE, self.repo), (SIDE, self.repo), (WORKER, wt), ("", self.repo)):
            res_w = _hook(
                "PreToolUse",
                {"cwd": str(cwd), "session_id": sid, "toolCall": {"name": "write_file", "args": {"Path": scratch_html, "Content": "<h1>x</h1>"}}},
            )
            self.assertEqual(res_w["decision"], "deny")
            self.assertIn("[STYLE:", res_w["reason"])

        patch_bad = f"*** Begin Patch\n*** Add File: {scratch_html}\n+<h1>x</h1>\n*** End Patch\n"
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "session_id": CONCIERGE, "toolCall": {"name": "apply_patch", "args": {"command": patch_bad}}})["decision"],
            "deny",
        )

        for cmd in (
            f'cat "{skill_path}"',
            "printenv ORCA_CHAT_SCRATCH_DIR",
            'cat <<EOF > "$ORCA_CHAT_SCRATCH_DIR/report.html"\n<h1>x</h1>\nEOF',
            f'cp /tmp/a.html "{scratch_html}"',
            'python3 -c \'import os; open(os.environ["ORCA_CHAT_SCRATCH_DIR"] + "/a.html", "w").write("x")\'',
        ):
            r_sh = _hook(
                "PreToolUse",
                {"cwd": str(self.repo), "session_id": CONCIERGE, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
            )
            self.assertEqual(r_sh["decision"], "deny", f"should deny inline visual shell cmd: {cmd!r}")
            self.assertIn("[STYLE:", r_sh["reason"])

        # Standalone HTML files in `/tmp/factory/<repo>` (to share via filepath/URL) remain allowed
        tmp_html = f"/tmp/factory/{self.repo.name}/comparison.html"
        self.assertEqual(
            _hook(
                "PreToolUse",
                {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "write_file", "args": {"Path": tmp_html, "Content": "<h1>ok</h1>"}}},
            )["decision"],
            "allow",
        )

    def test_readonly_git_remote_gh_api_and_orca_task_update_note(self) -> None:
        _declare(self.repo, "urc", CONCIERGE)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-RO", "--title", "Readonly"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        _declare(self.repo, "urr", SIDE)

        # Read-only `git remote` allowed; write subcommands still blocked
        for cmd in (
            "git remote",
            "git remote -v",
            "git remote --verbose",
            "git remote get-url origin",
            "git remote get-url --all origin",
            "git remote show -n origin",
        ):
            r = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "allow", f"should allow read-only git remote: {cmd!r}")

        for cmd in (
            "git remote add upstream https://example.com/repo.git",
            "git remote set-url origin https://example.com/repo.git",
            "git remote remove origin",
            "git remote -v add upstream https://example.com/repo.git",
            "git remote prune origin",
        ):
            r = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "deny", f"should deny write git remote: {cmd!r}")

        # Read-only `gh api` (GET/HEAD) allowed; POST/PATCH/DELETE, implicit POST via -f/-F/--input, and graphql blocked
        for cmd in (
            "gh api repos/org/repo/pulls/1/comments",
            "gh api repos/org/repo/issues/1/comments --paginate --jq '.[].body'",
            "gh api -X GET search/issues -f q='repo:org/repo is:open'",
            "gh api --method=HEAD repos/org/repo",
            "gh api -H 'Accept: application/vnd.github.v3.raw+json' repos/org/repo/contents/README.md",
        ):
            r = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "allow", f"should allow read-only gh api: {cmd!r}")

        for cmd in (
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
        ):
            r = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "deny", f"should deny non-readonly gh api: {cmd!r}")

        # `orca orchestration task-update`: passive `--note`/`--note-file` only; `--id`/`--status`/`--result`/`--run` stay blocked
        for cmd in (
            'orca orchestration task-update --from orca_session_id:abc --note "running tests"',
            'orca orchestration task-update --note="done step 1" --json',
            "orca orchestration task-update --note-file /tmp/note.txt",
        ):
            r = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "allow", f"should allow worker task-update --note: {cmd!r}")

        for cmd in (
            "orca orchestration task-update --id task_1 --status completed",
            'orca orchestration task-update --id task_1 --note "spoof"',
            'orca orchestration task-update --status failed --note "bad"',
            'orca orchestration task-update --status=completed --note="bad"',
            'orca orchestration task-update --result cancelled --note "bad"',
            'orca orchestration task-update --run run_1 --note "bad"',
            "orca orchestration task-update --from orca_session_id:abc",
        ):
            r = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "deny", f"should deny mutating task-update for worker: {cmd!r}")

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
