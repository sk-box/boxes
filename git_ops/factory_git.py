#!/usr/bin/env python3
"""Minimal Git / Worktree Layer CLI (4 commands: init, start, finish, status)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

ENGINE_ROOT = Path(__file__).resolve().parent.parent
HOOK_BIN = ENGINE_ROOT / "bin" / "factory-hook"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")[:32] or "task"


def _run(cmd: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=check)


def _load_json(path: Path, default: Any) -> Any:
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _tasks_file(repo: Path) -> Path:
    return repo / ".factory" / "tasks.json"


def _extract_orca_wt(data: Any) -> tuple[Optional[str], Optional[str]]:
    """Return (path, id) from `orca worktree create --json`."""
    if not isinstance(data, dict):
        return None, None
    wt = data.get("worktree")
    if isinstance(wt, dict) and isinstance(wt.get("path"), str):
        return wt["path"], wt.get("id")
    if isinstance(data.get("worktreePath"), str):
        return data["worktreePath"], data.get("worktreeId")
    if isinstance(data.get("result"), dict):
        return _extract_orca_wt(data["result"])
    return None, None


DEFAULT_AGENT_PROFILES = {
    "claude": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
    "codex": {"agent": "codex", "model": "gpt-6-astra", "effort": "high"},
}
QUOTA_SWITCH_THRESHOLD = 85


def _provider_used_percent(rl: dict[str, Any]) -> Optional[int]:
    if not isinstance(rl, dict) or rl.get("status") != "ok":
        return None
    vals = []
    for k in ("session", "weekly"):
        w = rl.get(k)
        if isinstance(w, dict) and isinstance(w.get("usedPercent"), (int, float)):
            vals.append(int(w["usedPercent"]))
    return max(vals) if vals else 0


def pick_worker_profile(rate_limits: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Default to Claude Opus 5.5 high; switch to Codex Astra high if Claude >= 85%."""
    if rate_limits is None:
        orca_bin = shutil.which("orca")
        if orca_bin:
            res = subprocess.run([orca_bin, "account", "list", "--json"], capture_output=True, text=True, check=False, timeout=15)
            if res.returncode == 0:
                try:
                    rate_limits = json.loads(res.stdout).get("result", {}).get("rateLimits", {})
                except json.JSONDecodeError:
                    rate_limits = {}
    rate_limits = rate_limits or {}

    claude_pct = _provider_used_percent(rate_limits.get("claude", {}))
    codex_pct = _provider_used_percent(rate_limits.get("codex", {}))

    chosen = "claude"
    ask_user = False
    reason = "default (claude)"

    if claude_pct is not None and claude_pct >= QUOTA_SWITCH_THRESHOLD:
        if codex_pct is not None and codex_pct < QUOTA_SWITCH_THRESHOLD:
            chosen = "codex"
            reason = f"claude at {claude_pct}% (>= {QUOTA_SWITCH_THRESHOLD}%), falling back to codex ({codex_pct}%)"
        else:
            ask_user = True
            reason = f"both claude ({claude_pct}%) and codex ({codex_pct}%) are near limit (>= {QUOTA_SWITCH_THRESHOLD}%)"
    elif claude_pct is None and codex_pct is not None:
        chosen = "codex"
        reason = "claude quota unavailable, using codex"

    prof = dict(DEFAULT_AGENT_PROFILES[chosen])
    return {
        "recommended": prof,
        "flags": f"--agent {prof['agent']} --model {prof['model']} --effort {prof['effort']}",
        "askUser": ask_user,
        "reason": reason,
        "usage": {"claudeUsedPercent": claude_pct, "codexUsedPercent": codex_pct},
    }


def _write_claude_local_hooks(target_dir: Path) -> None:
    """Wire thin Claude Code local hooks (untracked) so Claude workers share the exact same hook gate."""
    _save_json(
        target_dir / ".claude" / "settings.local.json",
        {
            "hooks": {
                "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"{HOOK_BIN} PreToolUse", "timeout": 15}]}],
                "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"{HOOK_BIN} PostToolUse", "timeout": 20}]}],
                "Stop": [{"hooks": [{"type": "command", "command": f"{HOOK_BIN} Stop", "timeout": 120}]}],
            }
        },
    )


def _append_ignore_lines(ignore_file: Path, lines: list[str]) -> None:
    ignore_file.parent.mkdir(parents=True, exist_ok=True)
    existing = ignore_file.read_text(encoding="utf-8") if ignore_file.is_file() else ""
    existing_set = set(existing.splitlines())
    to_add = [ln for ln in lines if ln not in existing_set]
    if to_add:
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        ignore_file.write_text(existing + prefix + "\n".join(to_add) + "\n", encoding="utf-8")


def cmd_init(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    if not (repo / ".git").exists():
        raise SystemExit(f"Not a git repository: {repo}")

    cfg_path = repo / "factory.json"
    if not cfg_path.exists():
        _save_json(
            cfg_path,
            {
                "mode": args.mode,
                "defaultBranch": args.default_branch,
                "branchPrefix": args.branch_prefix,
                "protectedBranches": args.protected_branch or [],
                "checks": args.check or [],
            },
        )

    _save_json(
        repo / ".factory" / "role.json",
        {"role": "concierge", "allowedRoot": str(repo), "mainRepoRoot": str(repo), "createdAt": _now()},
    )

    _save_json(
        repo / ".agents" / "hooks.json",
        {
            "software-factory": {
                "SessionStart": [{"type": "command", "command": f"{HOOK_BIN} SessionStart", "timeout": 10}],
                "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"{HOOK_BIN} PreToolUse", "timeout": 15}]}],
                "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"{HOOK_BIN} PostToolUse", "timeout": 20}]}],
                "PreInvocation": [{"type": "command", "command": f"{HOOK_BIN} PreInvocation", "timeout": 10}],
                "Stop": [{"type": "command", "command": f"{HOOK_BIN} Stop", "timeout": 120}],
            }
        },
    )

    if args.local_only:
        git_dir = Path(_run(["git", "rev-parse", "--git-common-dir"], cwd=repo).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = (repo / git_dir).resolve()
        _append_ignore_lines(git_dir / "info" / "exclude", [".factory/", "factory.json", ".agents/hooks.json", ".claude/settings.local.json"])
    else:
        _append_ignore_lines(repo / ".gitignore", [".factory/", ".claude/settings.local.json"])

    print(
        json.dumps(
            {
                "status": "initialized",
                "repo": str(repo),
                "config": str(cfg_path),
                "localOnly": bool(args.local_only),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    """Create isolated worktree and stamp `.factory/role.json` for a worker."""
    repo = Path(args.repo).resolve()
    cfg = _load_json(repo / "factory.json", {"mode": "enforce", "defaultBranch": "main", "branchPrefix": "factory/", "checks": []})
    tasks = _load_json(_tasks_file(repo), {})

    task_id = args.task
    if task_id in tasks and tasks[task_id].get("status") == "open":
        raise SystemExit(f"Task already open: {task_id}")

    prefix = str(cfg.get("branchPrefix", "factory/"))
    base_branch = args.base_branch or cfg.get("defaultBranch") or "HEAD"
    branch = args.branch or f"{prefix}{task_id}-{_slug(args.title)}"
    wt_path = (repo.parent / f"{repo.name}-worktrees" / f"{task_id}-{_slug(args.title)}").resolve()
    orca_wt_id: Optional[str] = None

    if args.mode == "orca":
        orca_bin = shutil.which("orca")
        if not orca_bin:
            raise SystemExit("`orca` CLI not found on PATH.")
        # Always create the worktree WITHOUT --agent so the concierge launches a supervised
        # worker via `orca orchestration worker-start --worktree id:<orcaWorktreeId>` (avoiding run_required).
        cmd = [orca_bin, "worktree", "create", "--repo", f"path:{repo}", "--name", f"{task_id}-{_slug(args.title)}", "--branch", branch, "--no-parent", "--json"]
        if base_branch and base_branch != "HEAD":
            cmd.extend(["--base-branch", base_branch])
        res = _run(cmd, cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"orca worktree create failed: {res.stderr or res.stdout}")
        p_str, orca_wt_id = _extract_orca_wt(json.loads(res.stdout))
        if not p_str:
            raise SystemExit(f"Could not parse worktree path from orca output: {res.stdout[:400]}")
        wt_path = Path(p_str).resolve()
    else:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        res = _run(["git", "worktree", "add", "-b", branch, str(wt_path), base_branch], cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"git worktree add failed: {res.stderr or res.stdout}")

    checks = args.check or cfg.get("checks") or []
    _save_json(wt_path / ".factory" / "config.json", cfg)
    _save_json(
        wt_path / ".factory" / "role.json",
        {
            "role": "worker",
            "taskId": task_id,
            "branch": branch,
            "allowedRoot": str(wt_path),
            "mainRepoRoot": str(repo),
            "checks": checks,
            "startedAt": _now(),
        },
    )
    if (repo / ".agents" / "hooks.json").is_file() and not (wt_path / ".agents" / "hooks.json").is_file():
        (wt_path / ".agents").mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo / ".agents" / "hooks.json", wt_path / ".agents" / "hooks.json")
    _write_claude_local_hooks(wt_path)

    rec = {
        "taskId": task_id,
        "title": args.title,
        "status": "open",
        "branch": branch,
        "worktreePath": str(wt_path),
        "orcaWorktreeId": orca_wt_id,
        "mode": args.mode,
        "checks": checks,
        "startedAt": _now(),
    }
    if orca_wt_id:
        if args.agent and args.agent in DEFAULT_AGENT_PROFILES:
            p = DEFAULT_AGENT_PROFILES[args.agent]
            flags = f"--agent {p['agent']} --model {p['model']} --effort {p['effort']}"
        elif args.agent:
            flags = f"--agent {args.agent}"
        else:
            q = pick_worker_profile()
            flags = q["flags"]
            rec["quota"] = q
        rec["nextStep"] = (
            f'orca orchestration worker-start --environment local '
            f'--worktree "id:{orca_wt_id}" {flags} '
            f'--task-title "{args.title}" --spec-file <spec-file>'
        )
    tasks[task_id] = rec
    _save_json(_tasks_file(repo), tasks)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


def cmd_finish(args: argparse.Namespace) -> int:
    """Run checks in worktree and commit to task branch, keeping worktree open for review/verification."""
    repo = Path(args.repo).resolve()
    tasks = _load_json(_tasks_file(repo), {})
    task = tasks.get(args.task)
    if not task:
        raise SystemExit(f"Unknown task: {args.task}")

    wt_path = Path(task["worktreePath"])
    checks = args.check or task.get("checks") or []

    # 1. Run deterministic checks before touching git history
    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    for cmd in checks:
        res = subprocess.run(cmd, shell=True, cwd=str(wt_path), env=run_env, capture_output=True, text=True, timeout=120)
        if res.returncode != 0:
            raise SystemExit(f"Check failed (`{cmd}`):\n{(res.stderr or res.stdout).strip()[-1000:]}")

    # 2. Stage & commit excluding runtime files (keep worktree & branch alive for human OK)
    _run(["git", "add", "-A"], cwd=wt_path)
    _run(["git", "reset", "-q", "HEAD", "--", ".factory", ".agents/hooks.json", ".claude/settings.local.json"], cwd=wt_path, check=False)
    if not _run(["git", "diff", "--cached", "--name-only"], cwd=wt_path).stdout.strip():
        raise SystemExit(f"No changes to commit in {wt_path}")

    _run(["git", "commit", "-m", args.message or f"feat({args.task}): {task['title']}"], cwd=wt_path)
    sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path).stdout.strip()

    task["status"] = "ready_for_merge"
    task["commitSha"] = sha
    task["finishedAt"] = _now()
    _save_json(_tasks_file(repo), tasks)
    print(json.dumps(task, ensure_ascii=False, indent=2))
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    """Merge a `ready_for_merge` task into target branch and clean up worktree (call after human OK)."""
    repo = Path(args.repo).resolve()
    cfg = _load_json(repo / "factory.json", {"defaultBranch": "main"})
    tasks = _load_json(_tasks_file(repo), {})
    task = tasks.get(args.task)
    if not task:
        raise SystemExit(f"Unknown task: {args.task}")
    if task.get("status") != "ready_for_merge":
        raise SystemExit(f"Task `{args.task}` is `{task.get('status')}`; run `factory-git finish` first.")

    target = args.into or cfg.get("defaultBranch", "main")
    protected = set(cfg.get("protectedBranches") or [])
    if target in protected:
        raise SystemExit(f"Refusing to merge directly into protected branch `{target}`. Open a PR after explicit approval.")
    wt_path = Path(task["worktreePath"])

    _run(["git", "checkout", target], cwd=repo)
    _run(["git", "merge", "--no-ff", task["branch"], "-m", f"Merge {task['branch']}: {task['title']}"], cwd=repo)

    cleaned = False
    if not args.keep_worktree:
        orca_bin = shutil.which("orca")
        if task.get("mode") == "orca" and orca_bin and task.get("orcaWorktreeId"):
            _run([orca_bin, "worktree", "rm", "--worktree", f"id:{task['orcaWorktreeId']}", "--force", "--json"], cwd=repo, check=False)
        else:
            _run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo, check=False)
        _run(["git", "branch", "-d", task["branch"]], cwd=repo, check=False)
        cleaned = True

    task["status"] = "merged"
    task["mergedInto"] = target
    task["cleanedUp"] = cleaned
    task["mergedAt"] = _now()
    _save_json(_tasks_file(repo), tasks)
    print(json.dumps(task, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    cfg = _load_json(repo / "factory.json", {})
    tasks = _load_json(_tasks_file(repo), {})
    print(json.dumps({"repo": str(repo), "config": cfg, "tasks": list(tasks.values())}, ensure_ascii=False, indent=2))
    return 0


def cmd_quota(args: argparse.Namespace) -> int:
    print(json.dumps(pick_worker_profile(), ensure_ascii=False, indent=2))
    return 0


def cmd_register_session(args: argparse.Namespace) -> int:
    """Register an Orca session/pane ID in `.factory/sessions.json` (e.g. resident ROLE=git agent)."""
    repo = Path(args.repo).resolve()
    sfile = repo / ".factory" / "sessions.json"
    sessions = _load_json(sfile, {})
    entry = {
        "role": args.role,
        "dispatchId": args.dispatch_id,
        "sessionId": args.session_id,
        "paneKey": args.pane_key,
        "registeredAt": _now(),
    }
    for key in (args.session_id, args.pane_key):
        if key:
            sessions[key] = entry
    if args.role == "git":
        _save_json(repo / ".factory" / "git-agent.json", entry)
    _save_json(sfile, sessions)
    print(json.dumps(entry, ensure_ascii=False, indent=2))
    return 0


def cmd_git_agent(args: argparse.Namespace) -> int:
    """Print registered resident Git/GitHub session info (or null if not started yet)."""
    repo = Path(args.repo).resolve()
    info = _load_json(repo / ".factory" / "git-agent.json", None)
    print(json.dumps({"repo": str(repo), "gitAgent": info}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="factory-git", description="Minimal Git / Worktree layer for Software Factory")
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("repo")
    p_init.add_argument("--mode", choices=("audit", "enforce"), default="enforce")
    p_init.add_argument("--default-branch", default="main")
    p_init.add_argument("--branch-prefix", default="factory/")
    p_init.add_argument("--protected-branch", action="append", default=[])
    p_init.add_argument("--local-only", action="store_true", help="Exclude factory files via .git/info/exclude instead of .gitignore")
    p_init.add_argument("--check", action="append", default=[])
    p_init.set_defaults(func=cmd_init)

    p_start = sub.add_parser("start")
    p_start.add_argument("--repo", required=True)
    p_start.add_argument("--task", required=True)
    p_start.add_argument("--title", required=True)
    p_start.add_argument("--branch", default=None)
    p_start.add_argument("--base-branch", default=None)
    p_start.add_argument("--mode", choices=("local", "orca"), default="local")
    p_start.add_argument("--agent", default=None)
    p_start.add_argument("--prompt", default=None)
    p_start.add_argument("--check", action="append", default=[])
    p_start.set_defaults(func=cmd_start)

    p_fin = sub.add_parser("finish", help="Run checks and commit on task branch (keeps worktree open for review)")
    p_fin.add_argument("--repo", required=True)
    p_fin.add_argument("--task", required=True)
    p_fin.add_argument("--message", default=None)
    p_fin.add_argument("--check", action="append", default=[])
    p_fin.set_defaults(func=cmd_finish)

    p_mrg = sub.add_parser("merge", help="Merge ready_for_merge task into target branch and clean up worktree")
    p_mrg.add_argument("--repo", required=True)
    p_mrg.add_argument("--task", required=True)
    p_mrg.add_argument("--into", default=None)
    p_mrg.add_argument("--keep-worktree", action="store_true")
    p_mrg.set_defaults(func=cmd_merge)

    p_st = sub.add_parser("status")
    p_st.add_argument("--repo", required=True)
    p_st.set_defaults(func=cmd_status)

    p_q = sub.add_parser("quota", help="Inspect Orca rateLimits and show recommended agent/model flags")
    p_q.set_defaults(func=cmd_quota)

    p_reg = sub.add_parser("register-session", help="Register a resident session (e.g. ROLE=git) in .factory/sessions.json")
    p_reg.add_argument("--repo", required=True)
    p_reg.add_argument("--role", choices=("git", "side", "concierge", "worker"), required=True)
    p_reg.add_argument("--session-id", default=None, help="ORCA_AGENT_SESSION_ID / orcaSessionId")
    p_reg.add_argument("--pane-key", default=None, help="ORCA_PANE_KEY")
    p_reg.add_argument("--dispatch-id", default=None, help="Orca orchestration dispatchId for `send --to dispatch:<id>`")
    p_reg.set_defaults(func=cmd_register_session)

    p_ga = sub.add_parser("git-agent", help="Show the registered resident Git/GitHub session for this repo")
    p_ga.add_argument("--repo", required=True)
    p_ga.set_defaults(func=cmd_git_agent)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
