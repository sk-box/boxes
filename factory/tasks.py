"""Task lifecycle and `.factory/tasks.json` persistence.

Hides:
- `tasks.json` file location, schema, and status strings
- Worktree creation and teardown (local git vs Orca)
- Deterministic check execution and branch commits
- Unified task closing (`merged-local` | `merged-pr` | `discarded`) with lossless branch safety check
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

from factory import agents, layout

CLOSED_STATUSES = frozenset({"merged", "discarded"})


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")[:32] or "task"


def _run(cmd: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=check)


def _tasks_file(repo: Path) -> Path:
    return layout.state_file(repo, "tasks.json")


def load_tasks(repo: Path) -> dict[str, dict[str, Any]]:
    return layout.load_dict(_tasks_file(repo))


def save_tasks(repo: Path, tasks: dict[str, dict[str, Any]]) -> None:
    layout.save_json(_tasks_file(repo), tasks)


def open_tasks(repo: Path) -> dict[str, str]:
    tasks = load_tasks(repo)
    return {k: str(v.get("status") or "") for k, v in tasks.items() if isinstance(v, dict) and v.get("status") not in CLOSED_STATUSES}


def open_task_records(repo: Path) -> dict[str, dict[str, Any]]:
    tasks = load_tasks(repo)
    return {k: v for k, v in tasks.items() if isinstance(v, dict) and v.get("status") not in CLOSED_STATUSES}


def counts(repo: Optional[Path]) -> dict[str, int]:
    if not repo:
        return {"running": 0, "ready": 0}
    vals = [v for v in load_tasks(repo).values() if isinstance(v, dict)]
    return {
        "running": sum(1 for t in vals if t.get("status") == "open"),
        "ready": sum(1 for t in vals if t.get("status") == "ready_for_merge"),
    }


def find_by_worktree(repo: Path, wt_path: Optional[Path]) -> Optional[dict[str, Any]]:
    if not wt_path:
        return None
    target = os.path.realpath(str(wt_path))
    for rec in load_tasks(repo).values():
        if not isinstance(rec, dict):
            continue
        p = rec.get("worktreePath")
        if p and os.path.realpath(str(p)) == target:
            return rec
    return None


def record_worker_agent(repo: Path, task_id: str, agent: str) -> None:
    tasks = load_tasks(repo)
    task = tasks.get(task_id)
    if isinstance(task, dict):
        task["workerAgent"] = agent
        save_tasks(repo, tasks)


def _extract_orca_wt(data: Any) -> tuple[Optional[str], Optional[str]]:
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


def init_repo(
    repo: Path,
    default_branch: str = "main",
    branch_prefix: str = "factory/",
    protected_branches: Optional[list[str]] = None,
    checks: Optional[list[str]] = None,
    work_dir: Optional[str] = None,
) -> dict[str, Any]:
    repo = repo.resolve()
    if not (repo / ".git").exists():
        raise SystemExit(f"Not a git repository: {repo}")

    cfg_path = layout.config_path(repo)
    if not cfg_path.exists():
        cfg: dict[str, Any] = {
            "defaultBranch": default_branch,
            "branchPrefix": branch_prefix,
            "protectedBranches": list(protected_branches or []),
            "checks": list(checks or []),
        }
        if work_dir:
            cfg["workDir"] = work_dir
        layout.save_json(cfg_path, cfg)

    agents.wire_hooks(repo)
    layout.exclude_wiring(repo)

    return {
        "status": "initialized",
        "repo": str(repo),
        "config": str(cfg_path),
        "docsDir": str(layout.docs_dir(repo)),
        "codexTrust": agents.trust_codex_hooks(repo),
    }


def start_task(
    repo: Path,
    task_id: str,
    title: str,
    branch: Optional[str] = None,
    base_branch: Optional[str] = None,
    mode: str = "local",
    checks: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Create an isolated worktree, wire hooks, and register the task."""
    repo = repo.resolve()
    cfg = layout.load_config(repo)
    tasks = load_tasks(repo)

    if task_id in tasks and tasks[task_id].get("status") not in CLOSED_STATUSES:
        raise SystemExit(f"Task already active (`{tasks[task_id].get('status')}`): {task_id}")

    prefix = str(cfg.get("branchPrefix", "factory/"))
    base = base_branch or cfg.get("defaultBranch") or "HEAD"
    br = branch or f"{prefix}{task_id}-{_slug(title)}"
    wt_path = (repo.parent / f"{repo.name}-worktrees" / f"{task_id}-{_slug(title)}").resolve()
    orca_wt_id: Optional[str] = None

    if mode == "orca":
        orca_bin = shutil.which("orca")
        if not orca_bin:
            raise SystemExit("`orca` CLI not found on PATH.")
        cmd = [orca_bin, "worktree", "create", "--repo", f"path:{repo}", "--name", f"{task_id}-{_slug(title)}", "--branch", br, "--no-parent", "--json"]
        if base and base != "HEAD":
            cmd.extend(["--base-branch", base])
        res = _run(cmd, cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"orca worktree create failed: {res.stderr or res.stdout}")
        p_str, orca_wt_id = _extract_orca_wt(json.loads(res.stdout))
        if not p_str:
            raise SystemExit(f"Could not parse worktree path from orca output: {res.stdout[:400]}")
        wt_path = Path(p_str).resolve()
    else:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        res = _run(["git", "worktree", "add", "-b", br, str(wt_path), base], cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"git worktree add failed: {res.stderr or res.stdout}")

    layout.exclude_wiring(repo)
    agents.wire_hooks(wt_path)

    task_checks = list(checks) if checks else list(cfg.get("checks") or [])
    rec: dict[str, Any] = {
        "taskId": task_id,
        "title": title,
        "status": "open",
        "branch": br,
        "worktreePath": str(wt_path),
        "orcaWorktreeId": orca_wt_id,
        "mode": mode,
        "checks": task_checks,
        "startedAt": _now(),
    }
    tasks[task_id] = rec
    save_tasks(repo, tasks)

    # Display-only launch hint (not persisted in tasks.json)
    return {
        **rec,
        "launchHint": f'{layout.GIT_BIN} launch --repo "{repo}" --role worker --task {task_id} --spec-file <spec-file>',
    }


def finish_task(
    repo: Path,
    task_id: str,
    message: Optional[str] = None,
    checks_override: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Run deterministic checks and commit on the task branch (keeping worktree alive for review/OK)."""
    repo = repo.resolve()
    cfg = layout.load_config(repo)
    tasks = load_tasks(repo)
    task = tasks.get(task_id)
    if not task:
        raise SystemExit(f"Unknown task: {task_id}")

    wt_path = Path(task["worktreePath"])
    cur_branch = _run(["git", "branch", "--show-current"], cwd=wt_path, check=False).stdout.strip()
    expected_branch = str(task.get("branch") or "")
    if expected_branch and cur_branch != expected_branch:
        raise SystemExit(
            f"Worktree `{wt_path}` is on `{cur_branch or '(detached HEAD)'}`, expected branch `{expected_branch}`."
        )

    checks = list(checks_override) if checks_override else list(task.get("checks") or cfg.get("checks") or [])
    pre_merge_checks = [] if checks_override else [c for c in (task.get("preMergeChecks") or cfg.get("preMergeChecks") or []) if c not in checks]

    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    for cmd, limit, label in [
        *((c, 120, "Check") for c in checks),
        *((c, 600, "Pre-merge check") for c in pre_merge_checks),
    ]:
        res = subprocess.run(cmd, shell=True, cwd=str(wt_path), env=run_env, capture_output=True, text=True, timeout=limit)
        if res.returncode != 0:
            out = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[-1000:]
            raise SystemExit(f"{label} failed (`{cmd}`):\n{out}")

    _run(["git", "add", "-A"], cwd=wt_path)
    _run(["git", "reset", "-q", "HEAD", "--", *layout.FINISH_UNSTAGE_PATHS], cwd=wt_path, check=False)
    if not _run(["git", "diff", "--cached", "--name-only"], cwd=wt_path).stdout.strip():
        raise SystemExit(f"No changes to commit in {wt_path}")

    _run(["git", "commit", "-m", message or f"feat({task_id}): {task['title']}"], cwd=wt_path)
    sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path).stdout.strip()

    task["status"] = "ready_for_merge"
    task["commitSha"] = sha
    task["finishedAt"] = _now()
    save_tasks(repo, tasks)
    return task


def _remove_worktree(repo: Path, task: dict[str, Any]) -> bool:
    wt_path = Path(task["worktreePath"]) if task.get("worktreePath") else None
    orca_bin = shutil.which("orca") if os.environ.get("FACTORY_ORCA_LIVE") != "0" else None
    removed = False
    if task.get("mode") == "orca" and orca_bin and task.get("orcaWorktreeId"):
        res = _run([orca_bin, "worktree", "rm", "--worktree", f"id:{task['orcaWorktreeId']}", "--force", "--json"], cwd=repo, check=False)
        removed = res.returncode == 0
    if wt_path and wt_path.exists():
        res = _run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo, check=False)
        removed = removed or (res.returncode == 0)
    _run(["git", "worktree", "prune"], cwd=repo, check=False)
    return removed


def _is_factory_wiring_status_line(line: str) -> bool:
    rel = line[3:].strip() if len(line) > 3 else line.strip()
    if " -> " in rel:
        rel = rel.split(" -> ", 1)[1].strip()
    rel = rel.strip('"')
    return any(rel == p or rel.startswith(p + "/") for p in layout.FINISH_UNSTAGE_PATHS)


def _uncommitted_files(wt_path: Optional[Path]) -> list[str]:
    if not wt_path or not wt_path.is_dir():
        return []
    st = _run(["git", "status", "--porcelain"], cwd=wt_path, check=False).stdout
    return [ln for ln in st.splitlines() if ln.strip() and not _is_factory_wiring_status_line(ln)]


def _check_branch_loss(repo: Path, branch: str, base: str, wt_path: Optional[Path], outcome: str) -> tuple[Optional[str], dict[str, Any]]:
    """Return `(safe_reason, would_lose)`. If `safe_reason` is non-None, deleting loses nothing."""
    git = lambda *a: _run(["git", *a], cwd=repo, check=False)

    uncommitted = _uncommitted_files(wt_path)
    branch_exists = git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    if not branch_exists:
        if uncommitted:
            return None, {"uncommittedFiles": uncommitted}
        return "branch already removed", {}

    in_base = git("merge-base", "--is-ancestor", branch, base).returncode == 0
    merged = git("merge-tree", "--write-tree", base, branch)
    base_tree = git("rev-parse", f"{base}^{{tree}}").stdout.strip()
    no_op = merged.returncode == 0 and merged.stdout.split()[:1] == [base_tree]

    # Exclude the branch itself and its own remote-tracking refs (`refs/remotes/*/<branch>`).
    kept_by: list[str] = []
    if outcome == "discarded":
        for full_ref in git("for-each-ref", "--contains", branch, "--format=%(refname)").stdout.split():
            if full_ref == f"refs/heads/{branch}":
                continue
            if full_ref.startswith("refs/remotes/") and (full_ref.endswith(f"/{branch}") or full_ref.endswith("/HEAD")):
                continue
            kept_by.append(full_ref.removeprefix("refs/heads/").removeprefix("refs/remotes/"))

    if not uncommitted:
        if in_base:
            return f"its commits are in {base}", {}
        if no_op:
            return f"merging it into {base} changes nothing", {}
        if kept_by:
            return f"its commits are still on {kept_by[0]}", {}

    lost: dict[str, Any] = {}
    if uncommitted:
        lost["uncommittedFiles"] = uncommitted
    if not (in_base or no_op or kept_by):
        fork = git("merge-base", base, branch).stdout.strip()
        changed = git("diff", "--name-only", fork, branch).stdout.splitlines() if fork else []
        commits = [c for c in git("log", "--format=%h %ad %s", "--date=short", f"{base}..{branch}").stdout.strip().splitlines() if c]
        diff_files = [f for f in changed if f and git("diff", "--quiet", base, branch, "--", f).returncode != 0]
        lost["commitsNotIn"] = base
        lost["commits"] = commits
        lost["filesThatDifferFromBase"] = diff_files
    return None, lost


def close_task(
    repo: Path,
    task_id: str,
    outcome: str,
    into: Optional[str] = None,
    pr: Optional[str] = None,
    merge_sha: Optional[str] = None,
    keep_worktree: bool = False,
    force: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Close a task via one unified lifecycle transition (`merged-local` | `merged-pr` | `discarded`).

    Always cleans up worktree, branch, and `docs_dir/active/<task>` (unless `keep_worktree=True` on local merge).
    Refuses to drop unmerged/uncommitted work unless `force=True`.
    """
    if outcome not in ("merged-local", "merged-pr", "discarded"):
        raise SystemExit(f"Unknown outcome: {outcome}")

    repo = repo.resolve()
    cfg = layout.load_config(repo)
    tasks = load_tasks(repo)
    task = tasks.get(task_id)
    if not task:
        raise SystemExit(f"Unknown task: {task_id}")

    target = into or str(cfg.get("defaultBranch") or "main")
    protected = set(cfg.get("protectedBranches") or [])
    branch = str(task.get("branch") or "")
    wt_path = Path(task["worktreePath"]) if task.get("worktreePath") else None

    if outcome == "merged-local":
        if task.get("status") != "ready_for_merge":
            raise SystemExit(f"Task `{task_id}` is `{task.get('status')}`; run `factory-git finish` first.")
        if target in protected:
            raise SystemExit(f"Refusing to merge directly into protected branch `{target}`. Open a PR after explicit approval.")

        uncommitted = _uncommitted_files(wt_path)
        if uncommitted and not force:
            return 1, {
                "closed": False,
                "taskId": task_id,
                "branch": branch,
                "outcome": outcome,
                "wouldLose": {"uncommittedFiles": uncommitted},
                "next": "Worktree has uncommitted changes. Re-run `factory-git finish` first, or pass --force to discard them.",
            }

        co = _run(["git", "checkout", target], cwd=repo, check=False)
        if co.returncode != 0:
            raise SystemExit(f"git checkout `{target}` failed: {((co.stderr or '') + chr(10) + (co.stdout or '')).strip()[:600]}")

        mg = _run(["git", "merge", "--no-ff", branch, "-m", f"Merge {branch}: {task['title']}"], cwd=repo, check=False)
        if mg.returncode != 0:
            _run(["git", "merge", "--abort"], cwd=repo, check=False)
            detail = ((mg.stderr or "") + "\n" + (mg.stdout or "")).strip()[:800]
            raise SystemExit(f"git merge `{branch}` into `{target}` failed (aborted cleanly):\n{detail}")

        branch_deleted = False
        worktree_removed = False
        docs_cleaned = False
        if not keep_worktree:
            worktree_removed = _remove_worktree(repo, task)
            if branch and branch != target and branch not in protected:
                branch_deleted = _run(["git", "branch", "-d", branch], cwd=repo, check=False).returncode == 0
            docs_cleaned = layout.cleanup_task_docs(repo, task_id, cfg)

        task["status"] = "merged"
        task["mergedInto"] = target
        task["mergedAt"] = _now()
        save_tasks(repo, tasks)
        return 0, {**task, "outcome": outcome, "worktreeRemoved": worktree_removed, "branchDeleted": branch_deleted, "docsCleaned": docs_cleaned}

    # `merged-pr` or `discarded`: verify nothing is unexpectedly lost BEFORE touching worktree/branch
    safe_reason, would_lose = _check_branch_loss(repo, branch, target, wt_path, outcome)
    if not safe_reason and not force:
        return 1, {
            "closed": False,
            "taskId": task_id,
            "branch": branch,
            "outcome": outcome,
            "wouldLose": would_lose,
            "next": "Unmerged or uncommitted work would be lost. Re-run with --force only after the user confirms discarding it (or pull the merged target branch first).",
        }

    worktree_removed = _remove_worktree(repo, task)
    branch_deleted = False
    if branch and branch != target and branch not in protected:
        exists = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo, check=False).returncode == 0
        if exists:
            res = _run(["git", "branch", "-D", branch], cwd=repo, check=False)
            if res.returncode != 0:
                raise SystemExit(f"git could not delete `{branch}`: {res.stderr.strip()}")
            branch_deleted = True

    docs_cleaned = layout.cleanup_task_docs(repo, task_id, cfg)

    task["status"] = "discarded" if outcome == "discarded" else "merged"
    if outcome == "merged-pr":
        task["mergedInto"] = target
        task["mergedAt"] = _now()
    else:
        task["discardedAt"] = _now()
    if pr:
        task["pr"] = pr
    if merge_sha:
        task["mergeCommitSha"] = merge_sha
    save_tasks(repo, tasks)

    return 0, {
        **task,
        "outcome": outcome,
        "worktreeRemoved": worktree_removed,
        "branchDeleted": branch_deleted,
        "branchDeleteReason": safe_reason or "forced on request",
        "docsCleaned": docs_cleaned,
        **({"discarded": would_lose} if would_lose else {}),
    }
