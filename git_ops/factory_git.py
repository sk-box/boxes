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
                "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"{HOOK_BIN} PreToolUse", "timeout": 15}]}],
                "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"{HOOK_BIN} PostToolUse", "timeout": 20}]}],
                "PreInvocation": [{"type": "command", "command": f"{HOOK_BIN} PreInvocation", "timeout": 10}],
                "Stop": [{"type": "command", "command": f"{HOOK_BIN} Stop", "timeout": 60}],
            }
        },
    )

    gi = repo / ".gitignore"
    existing = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    if ".factory/" not in existing.splitlines():
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        gi.write_text(existing + prefix + ".factory/\n", encoding="utf-8")

    print(json.dumps({"status": "initialized", "repo": str(repo), "config": str(cfg_path)}, ensure_ascii=False, indent=2))
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    """Create isolated worktree and stamp `.factory/role.json` for a worker."""
    repo = Path(args.repo).resolve()
    cfg = _load_json(repo / "factory.json", {"mode": "enforce", "defaultBranch": "main", "checks": []})
    tasks = _load_json(_tasks_file(repo), {})

    task_id = args.task
    if task_id in tasks and tasks[task_id].get("status") == "open":
        raise SystemExit(f"Task already open: {task_id}")

    branch = args.branch or f"factory/{task_id}-{_slug(args.title)}"
    wt_path = (repo.parent / f"{repo.name}-worktrees" / f"{task_id}-{_slug(args.title)}").resolve()
    orca_wt_id: Optional[str] = None

    if args.mode == "orca":
        orca_bin = shutil.which("orca")
        if not orca_bin:
            raise SystemExit("`orca` CLI not found on PATH.")
        # Always create the worktree WITHOUT --agent so the concierge launches a supervised
        # worker via `orca orchestration worker-start --worktree id:<orcaWorktreeId>` (avoiding run_required).
        cmd = [orca_bin, "worktree", "create", "--repo", f"path:{repo}", "--name", f"{task_id}-{_slug(args.title)}", "--branch", branch, "--no-parent", "--json"]
        if args.base_branch:
            cmd.extend(["--base-branch", args.base_branch])
        res = _run(cmd, cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"orca worktree create failed: {res.stderr or res.stdout}")
        p_str, orca_wt_id = _extract_orca_wt(json.loads(res.stdout))
        if not p_str:
            raise SystemExit(f"Could not parse worktree path from orca output: {res.stdout[:400]}")
        wt_path = Path(p_str).resolve()
    else:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        res = _run(["git", "worktree", "add", "-b", branch, str(wt_path), args.base_branch or "HEAD"], cwd=repo, check=False)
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
        agent = args.agent or "antigravity"
        rec["nextStep"] = (
            f'orca orchestration worker-start --environment local '
            f'--worktree "id:{orca_wt_id}" --agent {agent} '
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
    _run(["git", "reset", "-q", "HEAD", "--", ".factory", ".agents/hooks.json"], cwd=wt_path, check=False)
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


def main() -> int:
    p = argparse.ArgumentParser(prog="factory-git", description="Minimal Git / Worktree layer for Software Factory")
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("repo")
    p_init.add_argument("--mode", choices=("audit", "enforce"), default="enforce")
    p_init.add_argument("--default-branch", default="main")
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

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
