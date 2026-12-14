#!/usr/bin/env python3
"""RBAC, path boundary, and role-scope policy tests."""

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
    CONCIERGE,
    FGIT,
    GIT_AGENT,
    ROOT,
    SIDE,
    WORKER,
    FactoryTestCase,
    _declare,
    _fgit,
    _git,
    _hook,
)


class TestPolicyRbac(FactoryTestCase):
    def test_non_factory_repo_passes_through(self) -> None:
        other = self.base / "other"
        other.mkdir()
        res = _hook("PreToolUse", {"cwd": str(other), "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m ok"}}})
        self.assertEqual(res["decision"], "allow")
        claude_res = _hook("PreToolUse", {"cwd": str(other), "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git commit -m ok"}})
        self.assertEqual(claude_res, {})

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


if __name__ == "__main__":
    unittest.main()
