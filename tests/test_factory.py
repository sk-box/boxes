#!/usr/bin/env python3
"""Minimal test suite for slim software-factory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "bin" / "factory-hook"
FGIT = ROOT / "bin" / "factory-git"


CONCIERGE = "concierge-session"


def _declare(repo: Path, token: str = "urc", session: str = CONCIERGE) -> dict:
    """What a user does in a fresh tab: type the role token as the first message."""
    return _hook("UserPromptSubmit", {"cwd": str(repo), "hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": token})


def _git(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *cmd], cwd=str(cwd), capture_output=True, text=True, check=True)


def _fgit(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    # tests must not touch the real Codex config
    return subprocess.run([str(FGIT), *args], capture_output=True, text=True, check=check, env={**os.environ, "FACTORY_CODEX_TRUST": "0", "FACTORY_ORCA_LIVE": "0"})


def _hook(event: str, payload: dict, env_extra: dict[str, str] | None = None) -> dict:
    env = dict(os.environ)
    env.pop("FACTORY_ROLE", None)
    env.pop("FACTORY_ALLOWED_ROOT", None)
    if env_extra:
        env.update(env_extra)
    env.pop("ORCA_AGENT_SESSION_ID", None) if not (env_extra and "ORCA_AGENT_SESSION_ID" in env_extra) else None
    env.pop("ORCA_PANE_KEY", None) if not (env_extra and "ORCA_PANE_KEY" in env_extra) else None
    if "conversationId" not in payload:
        payload = {"session_id": CONCIERGE, **payload}  # tests speak as the declared concierge unless they say otherwise
    res = subprocess.run([str(HOOK), event], input=json.dumps(payload), capture_output=True, text=True, env=env, check=True)
    return json.loads(res.stdout)


class TestMinimalFactory(unittest.TestCase):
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

    def test_four_roles_rbac_and_git_gate(self) -> None:
        # concierge: no source edit, no git write, no hidden subagents, can write .factory/
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "app.py")}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "write_file", "args": {"Path": str(self.repo / ".factory/handoff.md")}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m no"}}})["decision"], "deny")
        sub_deny = _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "invoke_subagent", "args": {"Prompt": "research"}}})
        self.assertEqual(sub_deny["decision"], "deny")
        self.assertIn("orca orchestration worker-start", sub_deny["reason"])

        # Regression: quoted >=2, ->, and multiline specs must NOT trigger false shell-redirection deny
        quoted_ok = _hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": 'orca orchestration worker-start --spec "urs\nCheck count >=2 -> return JSON;\nno git commit inside spec"'
                    },
                },
            },
        )
        self.assertEqual(quoted_ok["decision"], "allow")
        # Spec without a role token on line 1 is blocked by SPEC-GATE
        no_token = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": 'orca orchestration worker-start --spec "just do something"'}}},
        )
        self.assertEqual(no_token["decision"], "deny")
        self.assertIn("SPEC-GATE", no_token["reason"])

        # Regression: rm -rf /tmp/bench is safe, while rm -rf / and rm -rf ~ remain blocked
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/vt_bench"}}})["decision"],
            "allow",
        )
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /"}}})["decision"],
            "deny",
        )
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf ~/"}}})["decision"],
            "deny",
        )
        # Regression: python `if x > 0:` must not be misread as redirection to `0:`
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": 'python3 -c "if x > 0: print(x)"'}}})["decision"],
            "allow",
        )

        # side: no source edit, no orca spawn
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "orca worktree create --name x"}}}, {"FACTORY_ROLE": "side"})["decision"], "deny")

        # git: allows git commit, blocks --force
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m ok"}}}, {"FACTORY_ROLE": "git"})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}}}, {"FACTORY_ROLE": "git"})["decision"], "deny")

        # worker: edits inside worktree only, blocks git/gh/outside/tamper (incl. Claude payload)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-1", "--title", "Mul"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw")  # a worker is a worker because it says so, not because of the folder
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "edit_file", "args": {"Path": str(wt / "app.py")}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "app.py")}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "write_file", "args": {"Path": str(wt / ".factory/role.json")}}})["decision"], "deny")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest && git push origin HEAD"}}})["decision"], "deny")
        claude_deny = _hook("PreToolUse", {"cwd": str(wt), "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "gh pr create"}})
        self.assertEqual(claude_deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertTrue((wt / ".claude" / "settings.local.json").is_file())
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "run_command", "args": {"CommandLine": "git status && git diff"}}})["decision"], "allow")
        # Regression: read-only git (worktree list, ls-tree, branch --show-current, merge-base) and artifactDirectoryPath writes must be allowed
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "git worktree list && git ls-tree -r HEAD && git branch --show-current && git merge-base main HEAD"}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "run_command", "args": {"CommandLine": "git branch new-branch"}}})["decision"], "deny")
        art_dir = self.base / "brain" / "conv-1"
        art_dir.mkdir(parents=True)
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(wt), "artifactDirectoryPath": str(art_dir), "toolCall": {"name": "write_file", "args": {"Path": str(art_dir / "review-report.md")}}})["decision"],
            "allow",
        )

        # Resident ROLE=git session resolved via ORCA_AGENT_SESSION_ID on main repo
        _fgit(["register-session", "--repo", str(self.repo), "--role", "git", "--session-id", "orca-git-sess-1", "--dispatch-id", "ctx_git_1"])
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "gh issue create --title test"}}})["decision"],
            "deny",
        )
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "gh issue create --title test"}}, "session_id": "git-own-id"}, {"ORCA_AGENT_SESSION_ID": "orca-git-sess-1"})["decision"],
            "allow",
        )
        # Regression: workers MUST be able to report completion / ask questions back to concierge
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "run_command", "args": {"CommandLine": "orca orchestration send --to run:1 --type worker_done --body ok"}}})["decision"],
            "allow",
        )
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "run_command", "args": {"CommandLine": "orca orchestration worker-start --worktree current --spec rogue"}}})["decision"],
            "deny",
        )

    def test_audit_mode_context_guard_and_stop_gate(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-2", "--title", "Gates"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw")  # a worker is a worker because it says so, not because of the folder

        # Stop gate rejects failing test, accepts after fix
        (wt / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.assertEqual(_hook("Stop", {"cwd": str(wt), "executionNum": 0})["decision"], "continue")
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        self.assertEqual(_hook("Stop", {"cwd": str(wt), "executionNum": 0})["decision"], "")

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

        # Audit mode logs without blocking role violations, still blocks hard safety
        cfg = json.loads((self.repo / "factory.json").read_text(encoding="utf-8"))
        cfg["mode"] = "audit"
        (self.repo / "factory.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "app.py")}}})["decision"], "allow")
        self.assertEqual(_hook("PreToolUse", {"cwd": str(self.repo), "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force"}}})["decision"], "deny")

    def test_e2e_start_edit_finish_merge_cleanup(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-3", "--title", "Add mul"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw")  # a worker is a worker because it says so, not because of the folder
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")

        # 1. finish runs checks and commits on branch while keeping worktree open for review
        ready = json.loads(_fgit(["finish", "--repo", str(self.repo), "--task", "T-3"]).stdout)
        self.assertEqual(ready["status"], "ready_for_merge")
        self.assertTrue(wt.exists())

        # 2. merge runs after human OK: merges into main & removes worktree
        done = json.loads(_fgit(["merge", "--repo", str(self.repo), "--task", "T-3", "--into", "main"]).stdout)
        self.assertEqual(done["status"], "merged")
        self.assertTrue(done["cleanedUp"])
        self.assertFalse(wt.exists())
        self.assertIn("def mul", (self.repo / "app.py").read_text(encoding="utf-8"))
        self.assertNotIn(".factory/role.json", _git(["ls-files"], self.repo).stdout.splitlines())

    def test_local_only_team_repo_protected_branch_and_session_start(self) -> None:
        team = self.base / "team-repo"
        team.mkdir()
        _git(["init", "-b", "main"], team)
        _git(["config", "user.email", "test@example.com"], team)
        _git(["config", "user.name", "Test"], team)
        (team / "README.md").write_text("# team\n", encoding="utf-8")
        _git(["add", "-A"], team)
        _git(["commit", "-m", "init"], team)
        _git(["checkout", "-b", "dev"], team)

        _fgit([
            "init", str(team),
            "--local-only",
            "--default-branch", "dev",
            "--branch-prefix", "sk-box/",
            "--protected-branch", "main",
        ])
        _declare(team)
        # git status MUST stay completely clean (zero untracked factory files)
        self.assertEqual(_git(["status", "--short"], team).stdout.strip(), "")

        # SessionStart injects the shared role guide + this repo's own rules (local, untracked)
        (team / ".factory" / "project-rule.md").write_text("TEAM GUIDE", encoding="utf-8")
        ss = _hook("SessionStart", {"cwd": str(team)})
        ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("TEAM GUIDE", ss_msg)
        # every role gets the same writing principles, between its role guide and the repo's own rules
        self.assertLess(ss_msg.index("# 窓口（concierge）"), ss_msg.index("# 伝え方（全役割共通）"))
        self.assertLess(ss_msg.index("# 伝え方（全役割共通）"), ss_msg.index("TEAM GUIDE"))
        self.assertNotIn("share-deploy.md", ss_msg)

        # A Claude Code session gets the same guide, in Claude's SessionStart output shape
        cc = _hook("SessionStart", {"cwd": str(team), "hook_event_name": "SessionStart", "source": "startup"})
        self.assertEqual(cc["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertEqual(cc["hookSpecificOutput"]["additionalContext"], ss_msg)

        # Direct push to protected branch `main` is blocked even for ROLE=git
        push_main = _hook(
            "PreToolUse",
            {"cwd": str(team), "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}}},
            {"FACTORY_ROLE": "git"},
        )
        self.assertEqual(push_main["decision"], "deny")

        # start uses branchPrefix `sk-box/` from `dev`, and merge into `main` is refused
        t = json.loads(_fgit(["start", "--repo", str(team), "--task", "560", "--title", "fix auth"]).stdout)
        self.assertEqual(t["branch"], "sk-box/560-fix-auth")
        wt = Path(t["worktreePath"])
        _declare(wt, "urw")  # a worker is a worker because it says so, not because of the folder

        # Claude local hooks include SessionStart, and rewriting them keeps other local settings
        cc_file = wt / ".claude" / "settings.local.json"
        self.assertIn("SessionStart", json.loads(cc_file.read_text(encoding="utf-8"))["hooks"])
        cc_file.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}}), encoding="utf-8")
        sys.path.insert(0, str(ROOT / "git_ops"))
        import factory_git as fg

        fg._wire_hooks(wt)
        rewritten = json.loads(cc_file.read_text(encoding="utf-8"))
        self.assertEqual(rewritten["permissions"], {"allow": ["Bash(ls:*)"]})
        self.assertEqual(set(rewritten["hooks"]), {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"})

        (wt / "README.md").write_text("# updated\n", encoding="utf-8")
        _fgit(["finish", "--repo", str(team), "--task", "560"])
        bad_merge = _fgit(["merge", "--repo", str(team), "--task", "560", "--into", "main"], check=False)
        self.assertNotEqual(bad_merge.returncode, 0)
        self.assertIn("protected branch", bad_merge.stderr)

    def test_same_factory_for_every_agent(self) -> None:
        """The main repo and a worktree get the same hook wiring for Antigravity and Claude, and the hook decides the same."""
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-9", "--title", "parity"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw")  # a worker is a worker because it says so, not because of the folder
        for place in (self.repo, wt):
            agy = json.loads((place / ".agents" / "hooks.json").read_text(encoding="utf-8"))["software-factory"]
            claude_cfg = json.loads((place / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            # Claude Code has no PreInvocation event; every other factory event must be wired for both
            self.assertEqual(set(agy) - {"PreInvocation"}, set(claude_cfg["hooks"]) - {"UserPromptSubmit"}, place)
            codex = json.loads((place / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(set(codex), {"hooks"})  # Codex rejects unknown top-level keys
            self.assertEqual(set(codex["hooks"]), set(claude_cfg["hooks"]), place)
            # Claude-only behavior plugins are off inside a factory repo
            self.assertEqual(claude_cfg["enabledPlugins"], {"ponytail@ponytail": False, "i-have-adhd@i-have-adhd": False})

        outside = str(self.repo / "app.py")
        agy_deny = _hook("PreToolUse", {"cwd": str(wt), "toolCall": {"name": "write_file", "args": {"Path": outside}}})
        claude_deny = _hook("PreToolUse", {"cwd": str(wt), "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": outside}})
        self.assertEqual(agy_deny["decision"], "deny")
        # Codex edits through apply_patch; the same path rule applies to the paths inside the patch
        patch = lambda path: {"cwd": str(wt), "hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": f"*** Begin Patch\n*** Update File: {path}\n@@\n+x\n*** End Patch"}}
        self.assertEqual(_hook("PreToolUse", patch(outside))["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(_hook("PreToolUse", patch("app.py")), {})
        self.assertEqual(claude_deny["hookSpecificOutput"]["permissionDecision"], "deny")

        # Each agent may write to its own scratch area; device redirects and read-only git are not writes
        scratch = os.path.realpath(f"/tmp/claude-{os.getuid()}") + "/proj/session/scratchpad/note.md"
        for cmd_payload in (
            {"tool_name": "Write", "tool_input": {"file_path": scratch}},
            {"tool_name": "Bash", "tool_input": {"command": "cat <<'EOF' > /dev/fd/1\nhi\nEOF"}},
            {"tool_name": "Bash", "tool_input": {"command": "git check-ignore -v app.py"}},
        ):
            res = _hook("PreToolUse", {"cwd": str(wt), "hook_event_name": "PreToolUse", **cmd_payload})
            self.assertEqual(res, {}, cmd_payload)

    def test_a_session_is_what_it_declares(self) -> None:
        edit = lambda sid: _hook("PreToolUse", {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Write", "tool_input": {"file_path": str(self.repo / "app.py")}})
        start = lambda sid: _hook("SessionStart", {"cwd": str(self.repo), "hook_event_name": "SessionStart", "session_id": sid, "source": "startup"})

        # an undeclared session in the main checkout is plain work: no guide, no role restrictions
        self.assertEqual(start("plain"), {})
        self.assertEqual(edit("plain"), {})

        # typing the token makes it the concierge: the guide arrives with that prompt, and the role sticks
        said = _declare(self.repo, "urc", "tab-1")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("窓口（concierge）", said)
        self.assertEqual(edit("tab-1")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("窓口（concierge）", start("tab-1")["hookSpecificOutput"]["additionalContext"])  # e.g. after compaction
        self.assertEqual(_declare(self.repo, "続きお願い", "tab-1"), {})  # an ordinary prompt changes nothing

        # a spawned session carries its token inside a longer spec; a word that merely contains it does not count
        spec = "You are a dispatched worker.\n=== TASK ===\nurs\n主題：ナレッジの定義"
        side_ctx = _declare(self.repo, spec, "tab-2")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("横道（side）", side_ctx)
        self.assertIn("# 伝え方（全役割共通）", side_ctx)
        self.assertEqual(_declare(self.repo, "please check the urc value in ours", "tab-3"), {})

        # Antigravity has no prompt in the hook input; the token is read from its transcript
        tp = self.base / "transcript.jsonl"
        tp.write_text(json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nurc\n</USER_REQUEST>"}) + "\n", encoding="utf-8")
        agy = _hook("PreInvocation", {"cwd": str(self.repo), "conversationId": "agy-1", "transcriptPath": str(tp)})
        self.assertIn("窓口（concierge）", agy["injectSteps"][1]["systemMessage"]["systemMessage"])

    def test_new_concierge_takes_over(self) -> None:
        sessions = self.repo / ".factory" / "sessions.json"
        _fgit(["register-session", "--repo", str(self.repo), "--role", "git", "--session-id", "old-git", "--dispatch-id", "ctx_1"])
        # a new tab that has not said `urc` cannot take over
        refused = _fgit(["takeover", "--repo", str(self.repo), "--session-id", "new-tab"], check=False)
        self.assertNotEqual(refused.returncode, 0)
        _declare(self.repo, "urc", "new-tab")
        out = json.loads(_fgit(["takeover", "--repo", str(self.repo), "--session-id", "new-tab"]).stdout)
        # the previous concierge and its resident Git session are retired; only the new concierge remains
        self.assertEqual(out["retired"], {CONCIERGE: "concierge", "old-git": "git"})
        self.assertEqual({k: v["role"] for k, v in json.loads(sessions.read_text(encoding="utf-8")).items()}, {"new-tab": "concierge"})
        self.assertIsNone(json.loads(_fgit(["git-agent", "--repo", str(self.repo)]).stdout)["gitAgent"])

    def test_concierge_edits_everything_but_product_source(self) -> None:
        write = lambda path: _hook("PreToolUse", {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": str(path)}})
        denied = lambda r: r.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-5", "--title", "src"]).stdout)
        (self.repo / ".gitignore").write_text((self.repo / ".gitignore").read_text(encoding="utf-8") + "records/\n", encoding="utf-8")
        records = self.base / "records-repo"
        records.mkdir()
        _git(["init", "-b", "main"], records)

        # product source goes through a worker: tracked files, new files the repo would track, any worktree, the factory itself
        self.assertTrue(denied(write(self.repo / "app.py")))
        self.assertTrue(denied(write(self.repo / "new_module.py")))
        self.assertTrue(denied(write(Path(t["worktreePath"]) / "app.py")))
        self.assertTrue(denied(write(ROOT / "roles" / "concierge.md")))
        # everything else is the concierge's own to edit on the spot
        self.assertFalse(denied(write(self.repo / "records" / "sent-log.txt")))  # ignored by the repo
        self.assertFalse(denied(write(records / "customers.txt")))  # a separate repo the factory does not manage
        self.assertFalse(denied(write(self.base / "shared-skill" / "SKILL.md")))  # outside every repo

    def test_delete_branch_only_when_nothing_is_lost(self) -> None:
        delete = lambda name, *extra: _fgit(["delete-branch", "--repo", str(self.repo), "--branch", name, *extra], check=False)

        # squash-merged: the same change is on main as a different commit, so `git branch -d` would refuse
        _git(["checkout", "-q", "-b", "squashed"], self.repo)
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n", encoding="utf-8")
        _git(["commit", "-qam", "add sub"], self.repo)
        _git(["checkout", "-q", "main"], self.repo)
        _git(["merge", "-q", "--squash", "squashed"], self.repo)
        _git(["commit", "-qm", "add sub (squashed)"], self.repo)
        self.assertNotEqual(subprocess.run(["git", "branch", "-d", "squashed"], cwd=self.repo, capture_output=True).returncode, 0)
        self.assertTrue(json.loads(delete("squashed").stdout)["deleted"])

        # unmerged work: refused, with what would be lost; deleted only on an explicit discard
        _git(["checkout", "-q", "-b", "abandoned"], self.repo)
        (self.repo / "draft.py").write_text("x = 1\n", encoding="utf-8")
        _git(["add", "draft.py"], self.repo)
        _git(["commit", "-qm", "draft"], self.repo)
        _git(["checkout", "-q", "main"], self.repo)
        refused = delete("abandoned")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(json.loads(refused.stdout)["wouldLose"]["filesThatDifferFromBase"], ["draft.py"])
        self.assertIn("abandoned", _git(["branch", "--list"], self.repo).stdout)
        self.assertTrue(json.loads(delete("abandoned", "--discard").stdout)["deleted"])
        # the base branch itself is never deleted
        self.assertNotEqual(delete("main").returncode, 0)

    def test_agent_clis_started_by_product_code_are_not_factory_sessions(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-7", "--title", "llm"]).stdout)
        wt = Path(t["worktreePath"])
        worker_env = {"ORCA_AGENT_SESSION_ID": "orca-tab-of-the-worker"}
        said = _hook("UserPromptSubmit", {"cwd": str(wt), "hook_event_name": "UserPromptSubmit", "session_id": "worker-own", "prompt": "urw"}, worker_env)
        self.assertIn("ワーカー（worker）", said["hookSpecificOutput"]["additionalContext"])
        (wt / "test_app.py").write_text("raise SystemExit(1)\n", encoding="utf-8")  # checks now fail

        # the worker itself is held to the checks when it stops
        self.assertEqual(_hook("Stop", {"cwd": str(wt), "hook_event_name": "Stop", "session_id": "worker-own"}, worker_env)["decision"], "block")
        # a test or the product's own code calls an LLM through an agent CLI: same folder, same Orca tab, another session.
        # It gets no role guide, is not held to the checks, and is not restricted.
        child = lambda event, **extra: _hook(event, {"cwd": str(wt), "hook_event_name": event, "session_id": "llm-call-from-a-test", **extra}, worker_env)
        self.assertEqual(child("SessionStart", source="startup"), {})
        self.assertEqual(child("UserPromptSubmit", prompt="次の記録から事実を JSON で返して"), {})
        self.assertEqual(child("Stop"), {})
        self.assertEqual(child("PreToolUse", tool_name="Write", tool_input={"file_path": str(self.repo / "app.py")}), {})

    def test_redirect_to_a_variable_path_is_resolved(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-8", "--title", "probe"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw")
        bash = lambda cmd: _hook("PreToolUse", {"cwd": str(wt), "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}})
        scratch = os.path.realpath(f"/tmp/claude-{os.getuid()}") + "/p/s/scratchpad"
        self.assertEqual(bash(f"S={scratch}; P=$S/probe; echo x > $P/checks.log"), {})  # resolves to the scratch area
        self.assertEqual(bash(f"O={self.repo}; echo x > $O/app.py")["hookSpecificOutput"]["permissionDecision"], "deny")  # resolves outside the worktree
        self.assertEqual(bash("echo x > $UNKNOWN_FACTORY_TEST_VAR/out.log"), {})  # cannot be resolved: not judged

    def test_heredoc_bodies_and_subshell_dev_null_are_not_false_redirections(self) -> None:
        bash = lambda cmd, role_env=None: _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}},
            role_env,
        )
        # Markdown blockquotes inside heredocs (top-level or inside $(...)) must not be treated as `> target`
        self.assertEqual(bash("cat <<'EOF' > .factory/note.md\n> STEP 1\n> できた\nEOF"), {})
        self.assertEqual(bash('orca orchestration send --to dispatch:ctx_1 --subject hi --body "$(cat <<\'EOF\'\n> できた\nEOF\n)"'), {})
        # A real redirect on the heredoc header line to a forbidden file is STILL blocked
        self.assertEqual(bash("cat <<'EOF' > app.py\nhello\nEOF")["hookSpecificOutput"]["permissionDecision"], "deny")
        # Subshell redirects to /dev/null must not capture the closing `)` as `/dev/null)` or `/dev/null))`
        self.assertEqual(bash("echo $(git status 2>/dev/null)", {"FACTORY_ROLE": "git"}), {})
        self.assertEqual(bash("((git status 2>/dev/null))", {"FACTORY_ROLE": "git"}), {})
        # Real write inside a subshell is STILL blocked
        self.assertEqual(bash("(echo x > app.py)")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_git_agent_resolves_true_orca_session_id_in_either_order(self) -> None:
        sys.path.insert(0, str(ROOT / "git_ops"))
        import factory_git as fg

        # Order 1: `urg` declares first (knowing its true ORCA_AGENT_SESSION_ID), then concierge registers with a structworker handle
        _hook(
            "UserPromptSubmit",
            {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "session_id": "claude-git-1", "prompt": "urg"},
            {"ORCA_AGENT_SESSION_ID": "orca-git-real-1", "FACTORY_ORCA_LIVE": "0"},
        )
        sessions = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(
            fg._resolve_git_orca_session_id(sessions, "structworker-uuid-1", "ctx_1", {"orca-git-real-1"}),
            "orca-git-real-1",
        )
        # Once claimed by ctx_1, a newer dispatch (ctx_2) whose `urg` has not declared yet must NOT steal orca-git-real-1
        sessions["orca-git-real-1"]["dispatchId"] = "ctx_1"
        self.assertIsNone(fg._resolve_git_orca_session_id(sessions, "structworker-uuid-2", "ctx_2", {"orca-git-real-1"}))

        # Order 2: concierge registers first (with structworker handle), then `urg` declares and backfills `orcaSessionId`
        ga_path = self.repo / ".factory" / "git-agent.json"
        ga_path.write_text(json.dumps({"role": "git", "dispatchId": "ctx_2", "sessionId": "structworker-uuid-2"}), encoding="utf-8")
        _hook(
            "UserPromptSubmit",
            {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "session_id": "claude-git-2", "prompt": "urg"},
            {"ORCA_AGENT_SESSION_ID": "orca-git-real-2", "FACTORY_ORCA_LIVE": "0"},
        )
        ga = json.loads(ga_path.read_text(encoding="utf-8"))
        self.assertEqual(ga["dispatchId"], "ctx_2")
        self.assertEqual(ga["sessionId"], "orca-git-real-2")
        self.assertEqual(ga["orcaSessionId"], "orca-git-real-2")
        self.assertEqual(ga["terminalId"], "structworker-uuid-2")

    def test_discussion_seat_requires_prior_context_and_allows_inline_visual_scratch(self) -> None:
        bash = lambda cmd, role_env=None: _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}},
            role_env,
        )
        # Missing "ここまでの経緯" -> blocked by SPEC-GATE (reproduces the real plusone failure)
        bad_spec = self.base / "bad-discussion.md"
        bad_spec.write_text(
            "urs\n# 議論の席：レポート媒体ひも付けのDB設計\n"
            "## 主題\nレポート媒体のひも付け\n## 決まっていないこと\nlookupの持ち方\n"
            "`/Users/skbox/orca/software-factory/roles/side.md` の議論の席として動く。\n",
            encoding="utf-8",
        )
        res_bad = bash(f'orca orchestration worker-start --worktree current --keep-open --task-title "議論：DB設計" --spec-file "{bad_spec}"')
        self.assertEqual(res_bad["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("SPEC-GATE", res_bad["hookSpecificOutput"]["permissionDecisionReason"])

        # Empty "ここまでの経緯" heading -> also blocked
        empty_spec = self.base / "empty-discussion.md"
        empty_spec.write_text(
            "urs\n# 議論の席：DB設計\n## ここまでの経緯\n\n## 決まっていないこと\nテーブル分離\n",
            encoding="utf-8",
        )
        res_empty = bash(f'orca orchestration worker-start --worktree current --keep-open --spec-file "{empty_spec}"')
        self.assertEqual(res_empty["hookSpecificOutput"]["permissionDecision"], "deny")

        # Substantive "ここまでの経緯" (heading or inline bullet) -> allowed
        good_spec = self.base / "good-discussion.md"
        good_spec.write_text(
            "urs\n# 議論の席：レポート媒体ひも付けのDB設計\n"
            "## ここまでの経緯\n"
            "- 窓口で2往復議論。本題はsourceを1テーブルに混ぜる危うさ vs 媒体別固有テーブルの分離（Lookupは副産物）。\n"
            "`/Users/skbox/orca/software-factory/roles/side.md` の議論の席として動く。\n",
            encoding="utf-8",
        )
        self.assertEqual(bash(f'orca orchestration worker-start --worktree current --keep-open --task-title "議論：DB設計" --spec-file "{good_spec}"'), {})
        self.assertEqual(
            bash('orca orchestration worker-start --worktree current --keep-open --spec "urs\n議論の席として動く\n- **ここまでの経緯**：初回立ち上げ（事前の往復なし、主題から入る）"'),
            {},
        )

        # Ordinary non-discussion side spec does not require "ここまでの経緯"
        research_spec = self.base / "research.md"
        research_spec.write_text("urs\n# 調査：既存APIの呼び出し箇所を確認\n", encoding="utf-8")
        self.assertEqual(bash(f'orca orchestration worker-start --worktree current --spec-file "{research_spec}"'), {})

        # Read-only `git ls-remote` and Orca inline visual chat-scratch writes are allowed for `side`
        self.assertEqual(bash("git ls-remote origin dev", {"FACTORY_ROLE": "side"}), {})
        visual_html = os.path.expanduser("~/Library/Application Support/orca/chat-scratch/test-session/er-diagram.html")
        self.assertEqual(
            _hook(
                "PreToolUse",
                {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": visual_html}},
                {"FACTORY_ROLE": "side"},
            ),
            {},
        )

    def test_work_documents_go_to_the_configured_folder(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["workDir"] = "notes/work"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        work = os.path.realpath(self.repo / "notes" / "work")

        def write(cwd: Path, path: str) -> dict:
            return _hook("PreToolUse", {"cwd": str(cwd), "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": path}})

        # concierge: only fixed factory work files are writable inside workDir; arbitrary/disposable files go to /tmp/factory/<repo>
        deny = lambda r: r["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(write(self.repo, f"{work}/handoff.md"), {})
        self.assertEqual(deny(write(self.repo, f"{work}/share-deploy.md")), "deny")
        self.assertEqual(write(self.repo, f"{work}/decisions/auth.md"), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-1/spec.md"), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-1/spec.html"), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-1/draft.md"), {})
        self.assertEqual(write(self.repo, f"{work}/active/T-1/report.md"), {})
        self.assertEqual(deny(write(self.repo, f"{work}/T-1/spec.md")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-1/random.html")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-1/git-finish2.md")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/active/T-1/run-trial.ts")), "deny")
        self.assertEqual(deny(write(self.repo, f"{work}/random.json")), "deny")
        self.assertEqual(write(self.repo, f"/tmp/factory/{self.repo.name}/git-finish.md"), {})
        self.assertEqual(write(self.repo, f"/tmp/factory/{self.repo.name}/run-trial.ts"), {})
        self.assertEqual(write(self.repo, str(self.repo / "app.py"))["hookSpecificOutput"]["permissionDecision"], "deny")
        # `.factory/` is the factory's state: the only file a session may write there is the repo's own rules
        self.assertEqual(deny(write(self.repo, str(self.repo / ".factory" / "handoff.md"))), "deny")
        self.assertEqual(deny(write(self.repo, str(self.repo / ".factory" / "tasks.json"))), "deny")
        self.assertEqual(write(self.repo, str(self.repo / ".factory" / "project-rule.md")), {})
        # a worker or reviewer in a worktree writes its report to active/<task>/review.md, and disposable scratch to /tmp/factory/<repo>
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-1", "--title", "docs"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw")  # a worker is a worker because it says so, not because of the folder
        self.assertEqual(write(wt, f"{work}/active/T-1/review.md"), {})
        self.assertEqual(write(wt, f"{work}/active/T-1/spec.html"), {})
        self.assertEqual(write(wt, f"/tmp/factory/{self.repo.name}/probe.json"), {})
        self.assertEqual(deny(write(wt, f"{work}/active/T-1/probe.json")), "deny")
        self.assertEqual(deny(write(wt, str(wt / ".factory" / "report.md"))), "deny")  # reports go to the work folder
        self.assertEqual(deny(write(wt, str(wt / ".claude" / "settings.local.json"))), "deny")  # wiring is not hand-edited
        self.assertEqual(write(wt, str(wt / "app.py")), {})
        # closing a task removes workDir/active/<task>/ automatically
        active_t1 = Path(work) / "active" / "T-1"
        active_t1.mkdir(parents=True, exist_ok=True)
        (active_t1 / "spec.md").write_text("urw\n", encoding="utf-8")
        (active_t1 / "spec.html").write_text("<!doctype html>\n", encoding="utf-8")
        closed = json.loads(_fgit(["close-task", "--repo", str(self.repo), "--task", "T-1", "--pr", "https://example/pr/1"]).stdout)
        self.assertEqual(closed["status"], "merged")
        self.assertTrue(closed["workCleanedUp"])
        self.assertFalse(active_t1.exists())
        # every session is told both the work folder and the disposable tmp folder
        guide = _hook("SessionStart", {"cwd": str(self.repo)})["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(work, guide)
        self.assertIn(f"/tmp/factory/{self.repo.name}", guide)

    def test_quota_defaults_to_claude_and_falls_back_to_codex(self) -> None:
        sys.path.insert(0, str(ROOT / "git_ops"))
        import factory_git as fg

        # Under limit -> default claude opus 5.5 high
        q1 = fg.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 20}}, "codex": {"status": "ok", "weekly": {"usedPercent": 5}}})
        self.assertEqual(q1["recommended"]["agent"], "claude")
        self.assertEqual(q1["recommended"]["model"], "claude-opus-5-5")
        self.assertFalse(q1["askUser"])

        # Claude >= 85% -> fallback to codex gpt-6-astra high
        q2 = fg.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 90}}, "codex": {"status": "ok", "weekly": {"usedPercent": 15}}})
        self.assertEqual(q2["recommended"]["agent"], "codex")
        self.assertEqual(q2["recommended"]["model"], "gpt-6-astra")
        self.assertFalse(q2["askUser"])

        # Both >= 85% -> askUser=True
        q3 = fg.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 90}}, "codex": {"status": "ok", "weekly": {"usedPercent": 88}}})
        self.assertTrue(q3["askUser"])

    def test_factory_card_renders_escaped_orca_visual(self) -> None:
        card_bin = ROOT / "bin" / "factory-card"
        out_dir = self.base / "scratch"
        spec = {
            "title": "判断待ち",
            "decisions": [
                {
                    "title": "PR 出してよい？",
                    "tag": "Blocker 0",
                    "summary": ["#556 <script>alert(1)</script>"],
                    "choices": [{"label": "出す", "reply": "PR出して", "recommended": True}, {"label": "待つ", "reply": "待って"}],
                    "details": ["branch: sk-box/556"],
                }
            ],
        }
        res = subprocess.run(
            [str(card_bin), "--repo", str(self.repo), "--out-dir", str(out_dir)],
            input=json.dumps(spec),
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(res.stdout)
        self.assertTrue(data["directive"].startswith('::orca-visual{file="decision-card-'))
        html_body = Path(data["path"]).read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", html_body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_body)


if __name__ == "__main__":
    unittest.main()
