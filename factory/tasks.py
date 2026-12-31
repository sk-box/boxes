"""Task lifecycle, task-scoped Git/PR wrappers, disposable sandboxes, and `.factory/{tasks,sandboxes}.json` persistence.

Hides:
- `tasks.json` and `sandboxes.json` file locations, schemas, and status strings
- Worktree creation and teardown (local git vs Orca)
- Deterministic check execution, branch commits, and task-scoped `push` / `rebase` / `pr create` / `pr edit`
- Unified task closing (`merged-local` | `merged-pr` | `discarded`) with lossless branch safety check and safe target sync
- Disposable sandbox worktree creation (with optional uncommitted-change transfer) and immediate teardown
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Optional

from factory import agents, layout, preview
from factory.policy.style import find_markdown_bold

CLOSED_STATUSES = frozenset({"merged", "discarded"})
SHORT_TASK_ID_RE = re.compile(r"^(?:\d+|[A-Za-z]{1,6}-?\d+)$")
SANDBOX_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SANDBOX_TRANSFER_EXCLUDED_DIRS = frozenset({".git", ".factory", "node_modules"})
PR_URL_RE = re.compile(r"https?://\S+/pull/\d+")
LAND_PR_METHODS = frozenset({"squash", "merge", "rebase"})
LAND_LOCKFILE_BASENAMES = frozenset(
    {
        "pnpm-lock.yaml",
        "package-lock.json",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
        "uv.lock",
        "poetry.lock",
        "Cargo.lock",
        "Gemfile.lock",
        "go.sum",
        "composer.lock",
        "Pipfile.lock",
    }
)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _slug_or_empty(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")[:32]


def _slug(text: str) -> str:
    return _slug_or_empty(text) or "task"


def task_slug(task_id: str, title: str) -> str:
    """Build a non-redundant branch/worktree suffix from `task_id` and `title`.

    Descriptive task IDs (e.g. `avatar-voice-mvp-s1-2d-foundation`) and non-ASCII titles keep `task_id` as-is.
    Short numeric/ticket IDs (e.g. `560`, `T-1`, `issue-750`) append only non-overlapping English title tokens.
    """
    tid = task_id.strip()
    if not tid or "/" in tid or "\\" in tid or ".." in tid or any(ch.isspace() for ch in tid):
        raise SystemExit(f"Invalid task id: {task_id!r}")
    title_slug = _slug_or_empty(title)
    if not title_slug or not SHORT_TASK_ID_RE.match(tid):
        return tid
    id_tokens = [t for t in re.split(r"[^a-z0-9]+", tid.lower()) if t]
    title_tokens = [t for t in title_slug.split("-") if t]
    if not title_tokens:
        return tid
    if len(title_tokens) <= len(id_tokens):
        for i in range(len(id_tokens) - len(title_tokens) + 1):
            if id_tokens[i : i + len(title_tokens)] == title_tokens:
                return tid
    overlap = 0
    for k in range(min(len(id_tokens), len(title_tokens)), 0, -1):
        if id_tokens[-k:] == title_tokens[:k]:
            overlap = k
            break
    remainder = title_tokens[overlap:]
    if not remainder:
        return tid
    suffix = "-".join(remainder)[:32].rstrip("-")
    return f"{tid}-{suffix}" if suffix else tid


def _run(
    cmd: list[str],
    cwd: Path,
    check: bool = True,
    env: Optional[dict[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=check, env=env)


def _is_merge_in_progress(wt_path: Path) -> bool:
    return _run(["git", "rev-parse", "--verify", "--quiet", "MERGE_HEAD"], cwd=wt_path, check=False).returncode == 0


def _is_rebase_in_progress(wt_path: Path) -> bool:
    git_dir_res = _run(["git", "rev-parse", "--git-dir"], cwd=wt_path, check=False)
    if git_dir_res.returncode != 0 or not git_dir_res.stdout.strip():
        return False
    gdir = Path(git_dir_res.stdout.strip())
    if not gdir.is_absolute():
        gdir = (wt_path / gdir).resolve()
    return (gdir / "rebase-merge").exists() or (gdir / "rebase-apply").exists()


def _require_no_in_progress_git_op(wt_path: Path, action: str) -> None:
    if _is_merge_in_progress(wt_path):
        raise SystemExit(
            f"Worktree `{wt_path}` has an unfinished merge in progress; complete (`git commit`) or abort (`git merge --abort`) it before `{action}`."
        )
    if _is_rebase_in_progress(wt_path):
        raise SystemExit(
            f"Worktree `{wt_path}` has an unfinished rebase in progress; complete (`git rebase --continue`) or abort (`git rebase --abort`) it before `{action}`."
        )


def _resolve_start_base(
    repo: Path,
    cfg: dict[str, Any],
    explicit_base: Optional[str],
    remote: str = "origin",
) -> str:
    """Resolve the starting ref for `start_task`, using fresh `origin/<defaultBranch>` as the source of truth."""
    explicit = (explicit_base or "").strip()
    if explicit:
        if "/" in explicit:
            cand_remote, cand_branch = explicit.split("/", 1)
            if cand_remote and cand_branch and _run(["git", "remote", "get-url", cand_remote], cwd=repo, check=False).returncode == 0:
                _run(["git", "fetch", cand_remote, cand_branch], cwd=repo, check=False)
        return explicit

    default_branch = str(cfg.get("defaultBranch") or "").strip()
    if not default_branch or default_branch == "HEAD":
        return "HEAD"

    has_remote = bool(remote) and _run(["git", "remote", "get-url", remote], cwd=repo, check=False).returncode == 0
    if not has_remote:
        return default_branch

    # Best-effort fetch & fast-forward local default branch without touching a dirty main checkout.
    _sync_merged_pr_base(repo, default_branch, remote=remote)

    remote_ref = f"{remote}/{default_branch}"
    if _run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote_ref}"], cwd=repo, check=False).returncode != 0:
        return default_branch
    if _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{default_branch}"], cwd=repo, check=False).returncode != 0:
        return remote_ref

    local_sha = _run(["git", "rev-parse", f"refs/heads/{default_branch}"], cwd=repo, check=False).stdout.strip()
    remote_sha = _run(["git", "rev-parse", f"refs/remotes/{remote_ref}"], cwd=repo, check=False).stdout.strip()
    if local_sha and remote_sha and local_sha != remote_sha:
        if _run(["git", "merge-base", "--is-ancestor", f"refs/heads/{default_branch}", f"refs/remotes/{remote_ref}"], cwd=repo, check=False).returncode == 0:
            return remote_ref
    return default_branch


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
    with layout.repo_lock(repo):
        tasks = load_tasks(repo)
        task = tasks.get(task_id)
        if isinstance(task, dict):
            task["workerAgent"] = agent
            save_tasks(repo, tasks)


def get_task_dispatch(repo: Path, task_id: str, role: str) -> Optional[str]:
    task = load_tasks(repo).get(task_id)
    if not isinstance(task, dict):
        return None
    dispatches = task.get("dispatches")
    if isinstance(dispatches, dict):
        val = dispatches.get(role)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def record_task_dispatch(repo: Path, task_id: str, role: str, dispatch_id: str) -> None:
    if not dispatch_id or not dispatch_id.strip():
        return
    with layout.repo_lock(repo):
        tasks = load_tasks(repo)
        task = tasks.get(task_id)
        if isinstance(task, dict):
            dispatches = task.get("dispatches")
            if not isinstance(dispatches, dict):
                dispatches = {}
            dispatches[role] = dispatch_id.strip()
            task["dispatches"] = dispatches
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
    autonomy: Optional[str] = None,
) -> dict[str, Any]:
    repo = layout.resolve_cli_repo(repo)

    resolved_autonomy = layout.normalize_autonomy(autonomy) if autonomy is not None else None
    cfg_path = layout.config_path(repo)
    if cfg_path.exists():
        has_config_overrides = (
            default_branch != "main"
            or branch_prefix != "factory/"
            or bool(protected_branches)
            or bool(checks)
            or work_dir is not None
            or autonomy is not None
        )
        if has_config_overrides:
            raise SystemExit(
                f"factory.json already exists in {repo}. "
                "Use `factory-git config set` to update existing configuration "
                "(or run `factory-git init` without config flags to only re-wire hooks)."
            )
    else:
        cfg: dict[str, Any] = {
            "defaultBranch": default_branch,
            "branchPrefix": branch_prefix,
            "protectedBranches": list(protected_branches or []),
            "checks": list(checks or []),
        }
        if work_dir:
            cfg["workDir"] = work_dir
        if resolved_autonomy is not None:
            cfg["autonomy"] = resolved_autonomy
        layout.save_json(cfg_path, cfg)

    agents.wire_hooks(repo)
    layout.exclude_wiring(repo)

    effective_cfg = layout.load_config(repo)
    return {
        "status": "initialized",
        "repo": str(repo),
        "config": str(cfg_path),
        "autonomy": layout.autonomy_mode(effective_cfg),
        "docsDir": str(layout.docs_dir(repo)),
        "codexTrust": agents.trust_codex_hooks(repo),
    }


def show_config(repo: Optional[Path]) -> dict[str, Any]:
    """Return the current `factory.json` configuration for `repo`."""
    resolved = layout.resolve_cli_repo(repo)
    cfg = layout.load_config(resolved)
    return {
        "repo": str(resolved),
        "configPath": str(layout.config_path(resolved)),
        "exists": layout.config_path(resolved).is_file(),
        "autonomy": layout.autonomy_mode(cfg),
        "docsDir": str(layout.docs_dir(resolved, cfg)),
        "config": cfg,
    }


def _dedupe_str_list(items: list[str]) -> list[str]:
    out: list[str] = []
    for raw in items:
        s = str(raw).strip()
        if s and s not in out:
            out.append(s)
    return out


def update_config(
    repo: Optional[Path],
    *,
    add_checks: Optional[list[str]] = None,
    remove_checks: Optional[list[str]] = None,
    clear_checks: bool = False,
    add_pre_merge_checks: Optional[list[str]] = None,
    remove_pre_merge_checks: Optional[list[str]] = None,
    clear_pre_merge_checks: bool = False,
    add_protected_branches: Optional[list[str]] = None,
    remove_protected_branches: Optional[list[str]] = None,
    branch_prefix: Optional[str] = None,
    default_branch: Optional[str] = None,
    work_dir: Optional[str] = None,
    autonomy: Optional[str] = None,
    preview_json: Optional[str] = None,
    clear_preview: bool = False,
) -> dict[str, Any]:
    """Safely validate and update `factory.json` under `repo_lock`."""
    resolved = layout.resolve_cli_repo(repo)
    cfg_path = layout.config_path(resolved)
    with layout.repo_lock(resolved):
        if not cfg_path.is_file():
            raise SystemExit(f"factory.json not found in {resolved} (run `factory-git init \"{resolved}\"` first).")
        cfg = layout.load_config(resolved)
        updated_keys: list[str] = []

        if clear_checks or add_checks or remove_checks:
            cur = [] if clear_checks else _dedupe_str_list(list(cfg.get("checks") or []))
            if remove_checks:
                rem = {str(x).strip() for x in remove_checks if str(x).strip()}
                cur = [c for c in cur if c not in rem]
            if add_checks:
                cur = _dedupe_str_list([*cur, *add_checks])
            cfg["checks"] = cur
            updated_keys.append("checks")

        if clear_pre_merge_checks or add_pre_merge_checks or remove_pre_merge_checks:
            cur = [] if clear_pre_merge_checks else _dedupe_str_list(list(cfg.get("preMergeChecks") or []))
            if remove_pre_merge_checks:
                rem = {str(x).strip() for x in remove_pre_merge_checks if str(x).strip()}
                cur = [c for c in cur if c not in rem]
            if add_pre_merge_checks:
                cur = _dedupe_str_list([*cur, *add_pre_merge_checks])
            if cur:
                cfg["preMergeChecks"] = cur
            else:
                cfg.pop("preMergeChecks", None)
            updated_keys.append("preMergeChecks")

        if add_protected_branches or remove_protected_branches:
            cur = _dedupe_str_list(list(cfg.get("protectedBranches") or []))
            if remove_protected_branches:
                rem = {str(x).strip() for x in remove_protected_branches if str(x).strip()}
                cur = [b for b in cur if b not in rem]
            if add_protected_branches:
                cur = _dedupe_str_list([*cur, *add_protected_branches])
            cfg["protectedBranches"] = cur
            updated_keys.append("protectedBranches")

        if branch_prefix is not None:
            val = branch_prefix.strip()
            if not val:
                raise SystemExit("`--branch-prefix` must not be empty.")
            cfg["branchPrefix"] = val
            updated_keys.append("branchPrefix")

        if default_branch is not None:
            val = default_branch.strip()
            if not val:
                raise SystemExit("`--default-branch` must not be empty.")
            cfg["defaultBranch"] = val
            updated_keys.append("defaultBranch")

        if work_dir is not None:
            val = work_dir.strip()
            if not val:
                raise SystemExit("`--work-dir` must not be empty.")
            cfg["workDir"] = val
            updated_keys.append("workDir")

        if autonomy is not None:
            cfg["autonomy"] = layout.normalize_autonomy(autonomy)
            updated_keys.append("autonomy")

        if clear_preview:
            cfg.pop("preview", None)
            updated_keys.append("preview")
        elif preview_json is not None:
            raw_str = preview_json.strip()
            p_candidate = Path(raw_str).expanduser()
            if p_candidate.is_file():
                raw_str = p_candidate.read_text(encoding="utf-8")
            try:
                parsed = json.loads(raw_str)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"Invalid `--preview-json`: {exc}")
            if not isinstance(parsed, dict):
                raise SystemExit("`--preview-json` must be a JSON object.")
            preview_obj = parsed.get("preview") if ("preview" in parsed and isinstance(parsed.get("preview"), dict) and "domain" not in parsed) else parsed
            preview.load_preview_config({"preview": preview_obj})
            cfg["preview"] = preview_obj
            updated_keys.append("preview")

        if not updated_keys:
            raise SystemExit("No configuration updates specified.")

        layout.save_json(cfg_path, cfg)
        return {
            "repo": str(resolved),
            "configPath": str(cfg_path),
            "updated": updated_keys,
            "autonomy": layout.autonomy_mode(cfg),
            "docsDir": str(layout.docs_dir(resolved, cfg)),
            "config": cfg,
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
    repo = layout.resolve_cli_repo(repo)
    with layout.repo_lock(repo):
        cfg = layout.load_config(repo)
        tasks = load_tasks(repo)

        if task_id in tasks and tasks[task_id].get("status") not in CLOSED_STATUSES:
            raise SystemExit(f"Task already active (`{tasks[task_id].get('status')}`): {task_id}")

        preview_plan = preview.plan_task_preview(repo, task_id, cfg, tasks)

        prefix = str(cfg.get("branchPrefix", "factory/"))
        base = _resolve_start_base(repo, cfg, base_branch)
        wt_slug = task_slug(task_id, title)
        br = branch or f"{prefix}{wt_slug}"
        wt_path = (repo.parent / f"{repo.name}-worktrees" / wt_slug).resolve()
        orca_wt_id: Optional[str] = None

        if mode == "orca":
            orca_bin = shutil.which("orca")
            if not orca_bin:
                raise SystemExit("`orca` CLI not found on PATH.")
            cmd = [orca_bin, "worktree", "create", "--repo", f"path:{repo}", "--name", wt_slug, "--branch", br, "--no-parent", "--json"]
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
            res = _run(["git", "worktree", "add", "--no-track", "-b", br, str(wt_path), base], cwd=repo, check=False)
            if res.returncode != 0:
                raise SystemExit(f"git worktree add failed: {res.stderr or res.stdout}")

        layout.exclude_wiring(repo)
        agents.wire_hooks(wt_path)

        base_sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path, check=False).stdout.strip()
        task_checks = list(checks) if checks else list(cfg.get("checks") or [])
        rec: dict[str, Any] = {
            "taskId": task_id,
            "title": title,
            "status": "open",
            "branch": br,
            "baseBranch": base,
            "baseSha": base_sha,
            "worktreePath": str(wt_path),
            "orcaWorktreeId": orca_wt_id,
            "mode": mode,
            "checks": task_checks,
            "startedAt": _now(),
        }
        try:
            preview_rec, preview_warning = preview.activate_task_preview(repo, task_id, wt_path, preview_plan)
            if preview_rec is not None:
                rec["preview"] = preview_rec
            tasks[task_id] = rec
            save_tasks(repo, tasks)
        except BaseException:
            if isinstance(rec.get("preview"), dict):
                try:
                    preview.teardown_task_preview(repo, cfg, rec)
                except Exception:
                    pass
            _remove_worktree(repo, rec)
            if br and br != base and br not in set(cfg.get("protectedBranches") or []):
                _run(["git", "branch", "-D", br], cwd=repo, check=False)
            raise
        if preview_warning:
            sys.stderr.write(f"[preview] {preview_warning}\n")

    # Display-only launch hint (not persisted in tasks.json)
    return {
        **rec,
        "launchHint": f'{layout.GIT_BIN} launch --repo "{repo}" --role worker [--playbook dev/frontend|dev/backend|dev/bugfix] --task {task_id} --spec-file <spec-file>',
    }


def finish_task(
    repo: Path,
    task_id: str,
    message: Optional[str] = None,
    checks_override: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Run deterministic checks and commit on the task branch (keeping worktree alive for review/OK)."""
    repo = layout.resolve_cli_repo(repo)
    cfg = layout.load_config(repo)
    tasks = load_tasks(repo)
    task = tasks.get(task_id)
    if not task:
        raise SystemExit(f"Unknown task: {task_id}")

    wt_path = Path(task["worktreePath"])
    _recover_landing_state_if_stale(repo, task_id, task, tasks, holds_repo_lock=False, holds_land_lock=False)
    cur_branch = _run(["git", "branch", "--show-current"], cwd=wt_path, check=False).stdout.strip()
    expected_branch = str(task.get("branch") or "")
    if expected_branch and cur_branch != expected_branch:
        raise SystemExit(
            f"Worktree `{wt_path}` is on `{cur_branch or '(detached HEAD)'}`, expected branch `{expected_branch}`."
        )
    _require_no_in_progress_git_op(wt_path, "finish")

    checks, pre_merge_checks = _effective_task_checks(task, cfg, checks_override=checks_override)

    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}

    def _run_check(cmd: str, limit: int, label: str) -> None:
        res = subprocess.run(cmd, shell=True, cwd=str(wt_path), env=run_env, capture_output=True, text=True, timeout=limit)
        if res.returncode != 0:
            out = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[-1000:]
            raise SystemExit(f"{label} failed (`{cmd}`):\n{out}")

    for cmd in checks:
        _run_check(cmd, 120, "Check")

    # Serialize preMergeChecks and the final commit/record section with `land` Step C via `premerge_lock`
    # (same lock order as `land`: premerge_lock -> repo_lock) so unrelated tasks never fail while another task lands,
    # while a same-task `finish` can never commit onto a detached temporary merge HEAD.
    with layout.premerge_lock(repo):
        for cmd in pre_merge_checks:
            _run_check(cmd, 600, "Pre-merge check")

        cur_tasks = load_tasks(repo)
        cur_task = cur_tasks.get(task_id)
        if not cur_task:
            raise SystemExit(f"Unknown task: {task_id}")
        if cur_task.get("status") in CLOSED_STATUSES:
            raise SystemExit(f"Task `{task_id}` is already `{cur_task.get('status')}`.")
        if isinstance(cur_task.get("landingRecovery"), dict):
            raise SystemExit(f"Task `{task_id}` has an interrupted `land` state; re-run after recovery.")

        cur_branch_now = _run(["git", "branch", "--show-current"], cwd=wt_path, check=False).stdout.strip()
        if expected_branch and cur_branch_now != expected_branch:
            raise SystemExit(
                f"Worktree `{wt_path}` is on `{cur_branch_now or '(detached HEAD)'}`, expected branch `{expected_branch}`."
            )
        _require_no_in_progress_git_op(wt_path, "finish")

        _run(["git", "add", "-A"], cwd=wt_path)
        _run(["git", "reset", "-q", "HEAD", "--", *layout.FINISH_UNSTAGE_PATHS], cwd=wt_path, check=False)
        has_staged = bool(_run(["git", "diff", "--cached", "--name-only"], cwd=wt_path).stdout.strip())
        already_committed = False
        if has_staged:
            _run(["git", "commit", "-m", message or f"feat({task_id}): {task['title']}"], cwd=wt_path)
        else:
            head_sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path).stdout.strip()
            base_sha = str(task.get("baseSha") or "").strip()
            if not base_sha:
                base_ref = str(task.get("baseBranch") or cfg.get("defaultBranch") or "")
                if base_ref:
                    base_sha = _run(["git", "rev-parse", "--verify", "--quiet", base_ref], cwd=wt_path, check=False).stdout.strip()
            has_task_commits = bool(task.get("commitSha")) or (bool(base_sha) and head_sha != base_sha)
            if not has_task_commits:
                raise SystemExit(f"No changes to commit in {wt_path}")
            already_committed = True
        sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path).stdout.strip()

        with layout.repo_lock(repo):
            fresh_tasks = load_tasks(repo)
            fresh_task = fresh_tasks.get(task_id, task)
            fresh_task["status"] = "ready_for_merge"
            fresh_task["commitSha"] = sha
            fresh_task["verifiedHeadSha"] = sha
            fresh_task["verifiedFullChecks"] = not bool(checks_override)
            fresh_task["verifiedChecks"] = checks
            fresh_task["verifiedPreMergeChecks"] = pre_merge_checks
            fresh_task["finishedAt"] = _now()
            fresh_tasks[task_id] = fresh_task
            save_tasks(repo, fresh_tasks)
            out: dict[str, Any] = dict(fresh_task)
            if already_committed:
                out["alreadyCommitted"] = True
            return out


def _require_active_task_worktree(
    repo: Path,
    task_id: str,
    cfg: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], Path, str]:
    tasks = load_tasks(repo)
    task = tasks.get(task_id)
    if not task:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("status") in CLOSED_STATUSES:
        raise SystemExit(f"Task `{task_id}` is already `{task.get('status')}`.")
    wt_raw = str(task.get("worktreePath") or "").strip()
    if not wt_raw or not Path(wt_raw).is_dir():
        raise SystemExit(f"Worktree directory not found for task `{task_id}`: {wt_raw or '(missing)'}")
    wt_path = Path(wt_raw)
    _recover_landing_state_if_stale(repo, task_id, task, tasks, holds_repo_lock=True, holds_land_lock=False)
    branch = str(task.get("branch") or "").strip()
    if not branch:
        raise SystemExit(f"Task `{task_id}` has no recorded branch.")
    cur_branch = _run(["git", "branch", "--show-current"], cwd=wt_path, check=False).stdout.strip()
    if cur_branch != branch:
        raise SystemExit(
            f"Worktree `{wt_path}` is on `{cur_branch or '(detached HEAD)'}`, expected branch `{branch}`."
        )
    protected = set(cfg.get("protectedBranches") or [])
    default_branch = str(cfg.get("defaultBranch") or "main")
    if branch in protected or branch == default_branch:
        raise SystemExit(f"Refusing to mutate protected/default branch `{branch}` via task wrapper.")
    return tasks, task, wt_path, branch


def _assert_no_markdown_bold_file(body_file: Path) -> None:
    if not body_file.is_file():
        raise SystemExit(f"PR body file not found: {body_file}")
    hits = find_markdown_bold(body_file.read_text(encoding="utf-8", errors="ignore"))
    if hits:
        sample = ", ".join(repr(h) for h in hits[:3])
        raise SystemExit(
            f"Markdown bold (`**...**` / `__...__`) is disallowed in PR bodies ({body_file}; found: {sample}). "
            "Use headings, bullet lists, or inline code instead."
        )


def _push_branch_locked(
    wt_path: Path,
    remote: str,
    branch: str,
    *,
    force_with_lease: bool = False,
) -> str:
    cmd = ["git", "push"]
    if force_with_lease:
        cmd.extend(["--force-with-lease", "--force-if-includes"])
    cmd.extend(["-u", remote, branch])
    res = _run(cmd, cwd=wt_path, check=False)
    if res.returncode != 0:
        detail = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:800]
        hint = ""
        if not force_with_lease and ("non-fast-forward" in detail or "fetch first" in detail or "rejected" in detail):
            hint = "\nHint: if this task branch was rebased onto upstream, retry with `--force-with-lease`."
        raise SystemExit(f"git push `{remote} {branch}` failed:\n{detail}{hint}")
    return _run(["git", "rev-parse", "HEAD"], cwd=wt_path).stdout.strip()


def push_task(
    repo: Path,
    task_id: str,
    remote: str = "origin",
    force_with_lease: bool = False,
) -> dict[str, Any]:
    """Push a task's registered feature branch from its isolated worktree under `repo_lock`."""
    repo = layout.resolve_cli_repo(repo)
    cfg = layout.load_config(repo)
    with layout.repo_lock(repo):
        tasks, task, wt_path, branch = _require_active_task_worktree(repo, task_id, cfg)
        _require_no_in_progress_git_op(wt_path, "push")
        sha = _push_branch_locked(wt_path, remote, branch, force_with_lease=force_with_lease)
        task["commitSha"] = sha
        task["remote"] = remote
        task["pushedAt"] = _now()
        tasks[task_id] = task
        save_tasks(repo, tasks)
        return {
            **task,
            "pushed": True,
            "forceWithLease": force_with_lease,
            "remote": remote,
            "branch": branch,
            "commitSha": sha,
        }


def rebase_task(
    repo: Path,
    task_id: str,
    onto: Optional[str] = None,
    remote: str = "origin",
    fetch: bool = True,
) -> dict[str, Any]:
    """Rebase a task's branch inside its isolated worktree under `repo_lock`, auto-aborting on conflict."""
    repo = layout.resolve_cli_repo(repo)
    cfg = layout.load_config(repo)
    default_branch = str(cfg.get("defaultBranch") or "main")

    with layout.repo_lock(repo):
        tasks, task, wt_path, branch = _require_active_task_worktree(repo, task_id, cfg)
        _require_no_in_progress_git_op(wt_path, "rebase")
        uncommitted = _uncommitted_files(wt_path)
        if uncommitted:
            raise SystemExit(
                f"Worktree `{wt_path}` has uncommitted changes; commit or clean them before rebasing:\n"
                + "\n".join(uncommitted[:10])
            )

        has_remote = bool(remote) and _run(["git", "remote", "get-url", remote], cwd=wt_path, check=False).returncode == 0
        if fetch and has_remote:
            fetch_target = default_branch
            if onto and onto.startswith(f"{remote}/"):
                fetch_target = onto.split("/", 1)[1]
            fres = _run(["git", "fetch", remote, fetch_target], cwd=wt_path, check=False)
            if fres.returncode != 0:
                detail = ((fres.stderr or "") + "\n" + (fres.stdout or "")).strip()[:600]
                raise SystemExit(f"git fetch `{remote} {fetch_target}` failed:\n{detail}")

        target_ref = (onto or "").strip()
        if not target_ref:
            remote_ref = f"{remote}/{default_branch}"
            if has_remote and _run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote_ref}"], cwd=wt_path, check=False).returncode == 0:
                target_ref = remote_ref
            else:
                target_ref = default_branch

        rres = _run(["git", "rebase", target_ref], cwd=wt_path, check=False)
        if rres.returncode != 0:
            _run(["git", "rebase", "--abort"], cwd=wt_path, check=False)
            detail = ((rres.stderr or "") + "\n" + (rres.stdout or "")).strip()[:800]
            raise SystemExit(
                f"git rebase `{branch}` onto `{target_ref}` failed (aborted cleanly):\n{detail}\n"
                f"Hint: delegate in-place conflict resolution in `{wt_path}` to `worker` "
                f"(using standard local `git fetch` + `git rebase {target_ref}` or `git merge {target_ref}`), "
                f"then run `factory-git finish --task {task_id}` and `factory-git push --task {task_id}` (add `--force-with-lease` if rebased)."
            )

        sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path).stdout.strip()
        task["commitSha"] = sha
        task["rebasedAt"] = _now()
        task["rebasedOnto"] = target_ref
        tasks[task_id] = task
        save_tasks(repo, tasks)
        out: dict[str, Any] = {**task, "rebased": True, "onto": target_ref, "commitSha": sha}
        if task.get("pushedAt") or task.get("pr"):
            out["pushHint"] = f"{layout.GIT_BIN} push --task {task_id} --force-with-lease"
        return out


def create_pr_task(
    repo: Path,
    task_id: str,
    title: Optional[str] = None,
    body_file: Optional[str] = None,
    base: Optional[str] = None,
    draft: bool = False,
    remote: str = "origin",
    push: bool = True,
) -> dict[str, Any]:
    """Optionally push the task branch and open a PR pinned to the task's branch under `repo_lock`."""
    gh_bin = shutil.which("gh")
    if not gh_bin:
        raise SystemExit("`gh` CLI not found on PATH.")
    body_path: Optional[Path] = None
    if body_file:
        body_path = Path(body_file).resolve()
        _assert_no_markdown_bold_file(body_path)

    repo = layout.resolve_cli_repo(repo)
    cfg = layout.load_config(repo)
    base_branch = (base or "").strip() or str(cfg.get("defaultBranch") or "main")

    with layout.repo_lock(repo):
        tasks, task, wt_path, branch = _require_active_task_worktree(repo, task_id, cfg)
        _require_no_in_progress_git_op(wt_path, "pr create")
        if push:
            sha = _push_branch_locked(wt_path, remote, branch)
            task["commitSha"] = sha
            task["remote"] = remote
            task["pushedAt"] = _now()

        pr_title = (title or "").strip() or str(task.get("title") or task_id)
        cmd = [gh_bin, "pr", "create", "--head", branch, "--base", base_branch, "--title", pr_title]
        if body_path:
            cmd.extend(["--body-file", str(body_path)])
        else:
            cmd.extend(["--body", ""])
        if draft:
            cmd.append("--draft")

        res = _run(cmd, cwd=wt_path, check=False)
        if res.returncode != 0:
            detail = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:800]
            raise SystemExit(f"gh pr create failed:\n{detail}")

        combined = (res.stdout or "").strip()
        m = PR_URL_RE.search(combined)
        pr_url = m.group(0) if m else (combined.splitlines()[-1].strip() if combined else "")
        if pr_url:
            task["pr"] = pr_url
        tasks[task_id] = task
        save_tasks(repo, tasks)
        return {**task, "pr": pr_url, "base": base_branch, "head": branch, "draft": draft}


def edit_pr_task(
    repo: Path,
    task_id: str,
    title: Optional[str] = None,
    body_file: Optional[str] = None,
) -> dict[str, Any]:
    """Update title/body of the PR associated with `task_id` under `repo_lock`."""
    if not title and not body_file:
        raise SystemExit("Provide `--title` and/or `--body-file` for `factory-git pr edit`.")
    gh_bin = shutil.which("gh")
    if not gh_bin:
        raise SystemExit("`gh` CLI not found on PATH.")
    body_path: Optional[Path] = None
    if body_file:
        body_path = Path(body_file).resolve()
        _assert_no_markdown_bold_file(body_path)

    repo = layout.resolve_cli_repo(repo)
    cfg = layout.load_config(repo)
    with layout.repo_lock(repo):
        _, task, wt_path, branch = _require_active_task_worktree(repo, task_id, cfg)
        pr_ref = str(task.get("pr") or branch)
        cmd = [gh_bin, "pr", "edit", pr_ref]
        if title:
            cmd.extend(["--title", title])
        if body_path:
            cmd.extend(["--body-file", str(body_path)])
        res = _run(cmd, cwd=wt_path, check=False)
        if res.returncode != 0:
            detail = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:800]
            raise SystemExit(f"gh pr edit failed:\n{detail}")
        return {**task, "pr": pr_ref, "edited": True, "output": (res.stdout or "").strip()}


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

    repo = layout.resolve_cli_repo(repo)
    with layout.repo_lock(repo):
        return _close_task_locked(
            repo,
            task_id=task_id,
            outcome=outcome,
            into=into,
            pr=pr,
            merge_sha=merge_sha,
            keep_worktree=keep_worktree,
            force=force,
        )


def _sync_merged_pr_base(repo: Path, target: str, remote: str = "origin") -> tuple[str, bool]:
    """Best-effort fetch + fast-forward sync of `target` before `merged-pr` loss checks.

    Returns `(effective_base_ref, synced_local)` without ever mutating a dirty main checkout.
    """
    if _run(["git", "remote", "get-url", remote], cwd=repo, check=False).returncode != 0:
        return target, False
    if _run(["git", "fetch", remote, target], cwd=repo, check=False).returncode != 0:
        return target, False

    remote_ref = f"{remote}/{target}"
    if _run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote_ref}"], cwd=repo, check=False).returncode != 0:
        return target, False

    synced_local = False
    cur = _run(["git", "branch", "--show-current"], cwd=repo, check=False).stdout.strip()
    if cur == target:
        if not _uncommitted_files(repo):
            synced_local = _run(["git", "merge", "--ff-only", remote_ref], cwd=repo, check=False).returncode == 0
    else:
        synced_local = _run(["git", "fetch", remote, f"{target}:{target}"], cwd=repo, check=False).returncode == 0

    return (target if synced_local else remote_ref), synced_local


def _close_task_locked(
    repo: Path,
    task_id: str,
    outcome: str,
    into: Optional[str] = None,
    pr: Optional[str] = None,
    merge_sha: Optional[str] = None,
    keep_worktree: bool = False,
    force: bool = False,
    remote: str = "origin",
    holds_land_lock: bool = False,
) -> tuple[int, dict[str, Any]]:
    cfg = layout.load_config(repo)
    tasks = load_tasks(repo)
    task = tasks.get(task_id)
    if not task:
        raise SystemExit(f"Unknown task: {task_id}")

    if not holds_land_lock:
        with layout.try_land_lock(repo) as acquired:
            if not acquired:
                raise SystemExit(
                    f"Task `{task_id}` cannot be closed while an active `factory-git land` process is running; "
                    "wait for it to finish."
                )
            _recover_landing_state_if_stale(repo, task_id, task, tasks, holds_repo_lock=True, holds_land_lock=True)

    target = into or str(cfg.get("defaultBranch") or "main")
    protected = set(cfg.get("protectedBranches") or [])
    branch = str(task.get("branch") or "")
    wt_path = Path(task["worktreePath"]) if task.get("worktreePath") else None

    if outcome == "merged-local":
        if task.get("status") != "ready_for_merge":
            raise SystemExit(f"Task `{task_id}` is `{task.get('status')}`; run `factory-git finish` first.")
        if _is_protected_branch(target, protected, repo):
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

        preview_env_removed = preview.remove_preview_env(wt_path, task.get("preview"))
        preview_cleanup = preview.teardown_task_preview(repo, cfg, task)
        if preview_cleanup is not None and preview_env_removed:
            preview_cleanup["envRemoved"] = True
        if preview_cleanup and preview_cleanup.get("warning"):
            sys.stderr.write(f"[preview] {preview_cleanup['warning']}\n")

        task["status"] = "merged"
        task["mergedInto"] = target
        task["mergedAt"] = _now()
        save_tasks(repo, tasks)
        return 0, {
            **task,
            "outcome": outcome,
            "worktreeRemoved": worktree_removed,
            "branchDeleted": branch_deleted,
            "docsCleaned": docs_cleaned,
            **({"previewCleanup": preview_cleanup} if preview_cleanup is not None else {}),
        }

    # `merged-pr` or `discarded`: verify nothing is unexpectedly lost BEFORE touching worktree/branch
    check_base = target
    target_synced = False
    if outcome == "merged-pr":
        check_base, target_synced = _sync_merged_pr_base(repo, target, remote=remote)

    safe_reason, would_lose = _check_branch_loss(repo, branch, check_base, wt_path, outcome)
    if not safe_reason and check_base != target:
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
    preview_env_removed = preview.remove_preview_env(wt_path, task.get("preview"))
    preview_cleanup = preview.teardown_task_preview(repo, cfg, task)
    if preview_cleanup is not None and preview_env_removed:
        preview_cleanup["envRemoved"] = True
    if preview_cleanup and preview_cleanup.get("warning"):
        sys.stderr.write(f"[preview] {preview_cleanup['warning']}\n")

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
        **({"previewCleanup": preview_cleanup} if preview_cleanup is not None else {}),
        **({"targetSynced": target_synced} if outcome == "merged-pr" else {}),
        **({"discarded": would_lose} if would_lose else {}),
    }


def _is_port_listening_dual_stack(port: int, timeout: float = 0.2) -> bool:
    """True when any local process is listening on `port` over IPv4 (`127.0.0.1`) or IPv6 (`::1`)."""
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                if sock.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def _find_active_preview_ports(task: dict[str, Any]) -> list[int]:
    prev = task.get("preview")
    if not isinstance(prev, dict):
        return []
    ports_map = prev.get("ports")
    if not isinstance(ports_map, dict):
        return []
    busy: list[int] = []
    for raw_port in ports_map.values():
        if isinstance(raw_port, int) and 1 <= raw_port <= 65535 and raw_port not in busy:
            if _is_port_listening_dual_stack(raw_port):
                busy.append(raw_port)
    return busy


def _clear_landing_recovery_marker(
    repo: Path,
    task_id: str,
    task: dict[str, Any],
    tasks: Optional[dict[str, dict[str, Any]]],
    *,
    holds_repo_lock: bool,
) -> None:
    def _clear(cur_tasks: dict[str, dict[str, Any]]) -> None:
        cur_task = cur_tasks.get(task_id)
        if isinstance(cur_task, dict) and "landingRecovery" in cur_task:
            cur_task.pop("landingRecovery", None)
            cur_tasks[task_id] = cur_task
            save_tasks(repo, cur_tasks)
        task.pop("landingRecovery", None)

    if holds_repo_lock:
        _clear(tasks if tasks is not None else load_tasks(repo))
    else:
        with layout.repo_lock(repo):
            _clear(load_tasks(repo))


def _perform_landing_recovery(
    repo: Path,
    task_id: str,
    task: dict[str, Any],
    tasks: Optional[dict[str, dict[str, Any]]],
    *,
    holds_repo_lock: bool,
) -> bool:
    rec = task.get("landingRecovery")
    if not isinstance(rec, dict):
        return False
    wt_raw = str(task.get("worktreePath") or "").strip()
    if not wt_raw or not Path(wt_raw).is_dir():
        _clear_landing_recovery_marker(repo, task_id, task, tasks, holds_repo_lock=holds_repo_lock)
        return True

    wt_path = Path(wt_raw)
    rec_branch = str(rec.get("branch") or task.get("branch") or "").strip()
    rec_head = str(rec.get("headSha") or "").strip()

    if _is_merge_in_progress(wt_path):
        _run(["git", "merge", "--abort"], cwd=wt_path, check=False)

    cur_branch = _run(["git", "branch", "--show-current"], cwd=wt_path, check=False).stdout.strip()
    if rec_branch and cur_branch != rec_branch:
        branch_sha = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{rec_branch}"], cwd=wt_path, check=False).stdout.strip()
        if not branch_sha:
            raise SystemExit(
                f"Cannot recover task `{task_id}` from interrupted `land`: branch `{rec_branch}` no longer exists."
            )
        if rec_head and branch_sha != rec_head:
            raise SystemExit(
                f"Cannot auto-recover task `{task_id}` from interrupted `land`: branch `{rec_branch}` moved "
                f"(expected `{rec_head[:8]}`, found `{branch_sha[:8]}`). Restore `{wt_path}` manually."
            )
        co = _run(["git", "checkout", "--force", rec_branch], cwd=wt_path, check=False)
        if co.returncode != 0:
            detail = ((co.stderr or "") + "\n" + (co.stdout or "")).strip()[:600]
            raise SystemExit(f"Failed to recover worktree `{wt_path}` to `{rec_branch}`:\n{detail}")

    agents.wire_hooks(wt_path)
    _clear_landing_recovery_marker(repo, task_id, task, tasks, holds_repo_lock=holds_repo_lock)
    return True


def _recover_landing_state_if_stale(
    repo: Path,
    task_id: str,
    task: dict[str, Any],
    tasks: Optional[dict[str, dict[str, Any]]],
    *,
    holds_repo_lock: bool,
    holds_land_lock: bool,
) -> bool:
    """Safely recover a worktree left in detached/merging state by an interrupted `factory-git land`.

    When `holds_land_lock` is False, probes `land.lock` non-blockingly (`LOCK_EX | LOCK_NB`) so an active
    `factory-git land` process is never disrupted.
    """
    if not isinstance(task.get("landingRecovery"), dict):
        return False
    if holds_land_lock:
        return _perform_landing_recovery(repo, task_id, task, tasks, holds_repo_lock=holds_repo_lock)
    with layout.try_land_lock(repo) as acquired:
        if not acquired:
            raise SystemExit(
                f"Task `{task_id}` is currently being verified by an active `factory-git land` process; "
                "wait for it to finish before mutating this task."
            )
        # Re-read under land_lock in case the active run just completed and cleared the marker.
        fresh_task = (tasks if holds_repo_lock and tasks is not None else load_tasks(repo)).get(task_id, task)
        if not isinstance(fresh_task.get("landingRecovery"), dict):
            task.pop("landingRecovery", None)
            return False
        return _perform_landing_recovery(repo, task_id, fresh_task, tasks, holds_repo_lock=holds_repo_lock)


def _is_protected_branch(branch: str, protected: set[str], repo: Path) -> bool:
    """Case-aware check against `protectedBranches` (prevents `--into Main` bypass on case-insensitive FS)."""
    name = branch.strip()
    if not name or not protected:
        return False
    if name in protected:
        return True
    norm = _run(["git", "rev-parse", "--symbolic-full-name", "--verify", "--quiet", f"refs/heads/{name}"], cwd=repo, check=False).stdout.strip()
    if norm.startswith("refs/heads/") and norm[len("refs/heads/") :] in protected:
        return True
    ic = _run(["git", "config", "--bool", "--get", "core.ignorecase"], cwd=repo, check=False).stdout.strip().lower()
    if ic == "true" or sys.platform == "darwin":
        if name.casefold() in {p.casefold() for p in protected}:
            return True
    return False


def _tracked_uncommitted_files(wt_path: Path) -> list[str]:
    return [ln for ln in _uncommitted_files(wt_path) if not ln.startswith("?? ")]


def _parse_merge_tree_conflicts(stdout: str) -> list[str]:
    files: list[str] = []
    for ln in stdout.splitlines():
        if "\t" not in ln:
            continue
        meta, path = ln.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3 and parts[2] in ("1", "2", "3"):
            p = path.strip()
            if p and p not in files:
                files.append(p)
    return files


def _git_merge_tree_conflicts(repo: Path, target_sha: str, head_sha: str) -> Optional[list[str]]:
    """Return `[]` if clean, non-empty list of conflicting paths on conflict, or `None` if unsupported."""
    res = _run(["git", "merge-tree", "--write-tree", "--no-messages", target_sha, head_sha], cwd=repo, check=False)
    if res.returncode == 0:
        return []
    if res.returncode == 1:
        conflicts = _parse_merge_tree_conflicts(res.stdout or "")
        return conflicts if conflicts else ["(conflict detected by git merge-tree)"]
    return None


def _effective_task_checks(
    task: dict[str, Any],
    cfg: dict[str, Any],
    *,
    checks_override: Optional[list[str]] = None,
) -> tuple[list[str], list[str]]:
    if checks_override:
        return list(checks_override), []
    checks = _dedupe_str_list([*(task.get("checks") or []), *(cfg.get("checks") or [])])
    pre_merge = [
        c
        for c in _dedupe_str_list([*(task.get("preMergeChecks") or []), *(cfg.get("preMergeChecks") or [])])
        if c not in checks
    ]
    return checks, pre_merge


def _inspect_pr_for_land(repo: Path, pr_url: str, gh_bin: str) -> dict[str, Any]:
    res = _run([gh_bin, "pr", "view", pr_url, "--json", "state,isDraft,baseRefName,headRefOid"], cwd=repo, check=False)
    if res.returncode != 0:
        detail = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:600]
        raise RuntimeError(f"gh pr view `{pr_url}` failed:\n{detail}")
    try:
        data = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh pr view returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("gh pr view returned unexpected payload.")
    return data


def _resolve_land_target_sha(repo: Path, strategy: str, target: str, remote: str) -> tuple[str, str]:
    """Return `(target_ref, target_sha)` for the active landing strategy (`pr` -> remote, `local` -> local branch)."""
    if strategy == "pr":
        if not remote or _run(["git", "remote", "get-url", remote], cwd=repo, check=False).returncode != 0:
            raise RuntimeError(f"Remote `{remote}` is not configured for PR landing.")
        fres = _run(["git", "fetch", remote, target], cwd=repo, check=False)
        if fres.returncode != 0:
            detail = ((fres.stderr or "") + "\n" + (fres.stdout or "")).strip()[:600]
            raise RuntimeError(f"git fetch `{remote} {target}` failed:\n{detail}")
        target_ref = f"{remote}/{target}"
        sha = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/{target_ref}"], cwd=repo, check=False).stdout.strip()
        if not sha:
            raise RuntimeError(f"Remote target ref `refs/remotes/{target_ref}` not found.")
        return target_ref, sha

    sha = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{target}"], cwd=repo, check=False).stdout.strip()
    if not sha:
        raise RuntimeError(f"Local target branch `refs/heads/{target}` not found.")
    return target, sha


def _run_land_command(
    cmd: str,
    wt_path: Path,
    run_env: dict[str, str],
    limit: int,
    retry_count: int,
) -> tuple[bool, int, str]:
    attempts = 0
    last_out = ""
    while True:
        attempts += 1
        try:
            res = subprocess.run(cmd, shell=True, cwd=str(wt_path), env=run_env, capture_output=True, text=True, timeout=limit)
        except subprocess.TimeoutExpired as exc:
            out_s = (exc.stderr or b"" if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
            if isinstance(out_s, bytes):
                out_s = out_s.decode("utf-8", errors="ignore")
            last_out = f"Timed out after {limit}s.\n{out_s}".strip()[-1000:]
            if attempts <= retry_count:
                continue
            return False, attempts, last_out
        if res.returncode == 0:
            return True, attempts, ""
        last_out = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[-1000:]
        if attempts <= retry_count:
            continue
        return False, attempts, last_out


def _land_single_task(
    repo: Path,
    cfg: dict[str, Any],
    task_id: str,
    *,
    strategy_opt: str,
    pr_method: str,
    target: str,
    remote: str,
    retry_failed_check: int,
    dry_run: bool,
    keep_worktree: bool,
    ignore_active_preview: bool,
) -> dict[str, Any]:
    """Verify and land one approved task sequentially under the caller's `land_lock`."""
    protected = set(cfg.get("protectedBranches") or [])
    if _is_protected_branch(target, protected, repo):
        return {
            "taskId": task_id,
            "status": "blocked_protected_target",
            "target": target,
            "next": f"Target branch `{target}` is in `protectedBranches`; automated landing is disallowed.",
        }

    land_cfg = cfg.get("land") if isinstance(cfg.get("land"), dict) else {}
    sync_deps_cmd = str(land_cfg.get("syncDeps") or "").strip() or None

    for attempt in range(2):
        with layout.repo_lock(repo):
            tasks = load_tasks(repo)
            task = tasks.get(task_id)
            if not task:
                return {"taskId": task_id, "status": "error", "detail": f"Unknown task: {task_id}"}
            if task.get("status") in CLOSED_STATUSES:
                return {"taskId": task_id, "status": "error", "detail": f"Task `{task_id}` is already `{task.get('status')}`."}
            if task.get("status") != "ready_for_merge":
                return {
                    "taskId": task_id,
                    "status": "blocked_not_ready",
                    "detail": f"Task `{task_id}` is `{task.get('status')}`; run `factory-git finish` first.",
                }
            try:
                _recover_landing_state_if_stale(repo, task_id, task, tasks, holds_repo_lock=True, holds_land_lock=True)
            except SystemExit as exc:
                return {"taskId": task_id, "status": "error", "detail": str(exc)}
            task_snapshot = dict(task)

        wt_raw = str(task_snapshot.get("worktreePath") or "").strip()
        if not wt_raw or not Path(wt_raw).is_dir():
            return {"taskId": task_id, "status": "error", "detail": f"Worktree not found for `{task_id}`: {wt_raw or '(missing)'}"}
        wt_path = Path(wt_raw)
        branch = str(task_snapshot.get("branch") or "").strip()
        if not branch:
            return {"taskId": task_id, "status": "error", "detail": f"Task `{task_id}` has no recorded branch."}

        cur_branch = _run(["git", "branch", "--show-current"], cwd=wt_path, check=False).stdout.strip()
        if cur_branch != branch:
            return {
                "taskId": task_id,
                "status": "blocked_wrong_branch",
                "detail": f"Worktree `{wt_path}` is on `{cur_branch or '(detached HEAD)'}`, expected `{branch}`.",
            }
        if _is_merge_in_progress(wt_path) or _is_rebase_in_progress(wt_path):
            return {
                "taskId": task_id,
                "status": "blocked_dirty_worktree",
                "detail": f"Worktree `{wt_path}` has an unfinished merge or rebase in progress.",
            }
        uncommitted = _uncommitted_files(wt_path)
        if uncommitted:
            return {
                "taskId": task_id,
                "status": "blocked_dirty_worktree",
                "uncommittedFiles": uncommitted[:20],
                "next": "Commit or clean uncommitted worktree changes (`factory-git finish`) before landing.",
            }

        head_sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path, check=False).stdout.strip()
        if not head_sha:
            return {"taskId": task_id, "status": "error", "detail": f"Could not resolve HEAD in `{wt_path}`."}

        pr_url = str(task_snapshot.get("pr") or "").strip()
        strategy = ("pr" if pr_url else "local") if strategy_opt == "auto" else strategy_opt
        gh_bin: Optional[str] = None
        if strategy == "pr":
            if not pr_url:
                return {"taskId": task_id, "status": "blocked_no_pr", "strategy": "pr", "next": "Open a PR first or use `--strategy local`."}
            gh_bin = shutil.which("gh")
            if not gh_bin:
                return {"taskId": task_id, "status": "error", "strategy": "pr", "pr": pr_url, "detail": "`gh` CLI not found on PATH."}
            try:
                pr_info = _inspect_pr_for_land(repo, pr_url, gh_bin)
            except RuntimeError as exc:
                return {"taskId": task_id, "status": "error", "strategy": "pr", "pr": pr_url, "detail": str(exc)}
            pr_state = str(pr_info.get("state") or "").upper()
            if pr_state != "OPEN":
                return {"taskId": task_id, "status": "blocked_pr_not_open", "strategy": "pr", "pr": pr_url, "prState": pr_state}
            if pr_info.get("isDraft") is True:
                return {"taskId": task_id, "status": "blocked_pr_draft", "strategy": "pr", "pr": pr_url}
            pr_base = str(pr_info.get("baseRefName") or "").strip()
            if _is_protected_branch(pr_base, protected, repo):
                return {
                    "taskId": task_id,
                    "status": "blocked_protected_target",
                    "strategy": "pr",
                    "pr": pr_url,
                    "baseRefName": pr_base,
                    "next": f"PR targets protected branch `{pr_base}`; automated landing is disallowed.",
                }
            if pr_base != target:
                return {
                    "taskId": task_id,
                    "status": "blocked_base_mismatch",
                    "strategy": "pr",
                    "pr": pr_url,
                    "expectedTarget": target,
                    "prBaseRef": pr_base,
                    "next": f"PR base is `{pr_base}`, not `{target}`.",
                }
            pr_head_oid = str(pr_info.get("headRefOid") or "").strip()
            if pr_head_oid != head_sha:
                return {
                    "taskId": task_id,
                    "status": "blocked_remote_diverged",
                    "strategy": "pr",
                    "pr": pr_url,
                    "headSha": head_sha,
                    "prHeadOid": pr_head_oid,
                    "next": f"Local HEAD differs from PR head; push (`factory-git push --task {task_id}`) before landing.",
                }
        else:
            if _is_merge_in_progress(repo) or _is_rebase_in_progress(repo):
                return {
                    "taskId": task_id,
                    "status": "blocked_dirty_main_repo",
                    "strategy": "local",
                    "detail": f"Main checkout `{repo}` has an unfinished merge or rebase in progress.",
                }
            main_tracked_dirty = _tracked_uncommitted_files(repo)
            if main_tracked_dirty:
                return {
                    "taskId": task_id,
                    "status": "blocked_dirty_main_repo",
                    "strategy": "local",
                    "uncommittedFiles": main_tracked_dirty[:20],
                    "next": f"Main checkout `{repo}` has modified/staged tracked files that block local merge into `{target}`.",
                }

        try:
            target_ref, target_sha = _resolve_land_target_sha(repo, strategy, target, remote)
        except RuntimeError as exc:
            return {"taskId": task_id, "status": "error", "strategy": strategy, "detail": str(exc)}

        checks, pre_merge_checks = _effective_task_checks(task_snapshot, cfg)

        # Step A: strict Fast-Path (only when latest target_sha is already an ancestor of verified HEAD with matching full checks)
        is_ancestor = _run(["git", "merge-base", "--is-ancestor", target_sha, head_sha], cwd=wt_path, check=False).returncode == 0
        fast_path = (
            is_ancestor
            and task_snapshot.get("verifiedFullChecks") is True
            and task_snapshot.get("verifiedHeadSha") == head_sha
            and list(task_snapshot.get("verifiedChecks") or []) == checks
            and list(task_snapshot.get("verifiedPreMergeChecks") or []) == pre_merge_checks
        )

        verification = "fast-path"
        flaky_retries: list[dict[str, Any]] = []
        sync_deps_ran = False

        if not fast_path:
            # Step B: fast in-memory text conflict check without mutating worktree
            mt_conflicts = _git_merge_tree_conflicts(repo, target_sha, head_sha)
            if mt_conflicts:
                return {
                    "taskId": task_id,
                    "status": "conflict",
                    "strategy": strategy,
                    "targetRef": target_ref,
                    "targetSha": target_sha,
                    "headSha": head_sha,
                    "conflictFiles": mt_conflicts,
                    **({"pr": pr_url} if pr_url else {}),
                    "next": f"Delegate conflict resolution onto `{target_ref}` to task-lead/worker in `{wt_path}`.",
                }

            # Step C: detached temporary merge commit verification inside the task's own initialized worktree
            if not ignore_active_preview:
                busy_ports = _find_active_preview_ports(task_snapshot)
                if busy_ports:
                    return {
                        "taskId": task_id,
                        "status": "blocked_active_preview",
                        "strategy": strategy,
                        "activePreviewPorts": busy_ports,
                        "next": "Stop the running preview dev server for this task before landing (or pass `--ignore-active-preview`).",
                    }

            verification = "merged-check"
            run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
            step_c_failure: Optional[dict[str, Any]] = None

            with layout.premerge_lock(repo):
                with layout.repo_lock(repo):
                    cur_tasks = load_tasks(repo)
                    cur_task = cur_tasks.get(task_id, task_snapshot)
                    cur_task["landingRecovery"] = {
                        "branch": branch,
                        "headSha": head_sha,
                        "startedAt": _now(),
                    }
                    cur_tasks[task_id] = cur_task
                    save_tasks(repo, cur_tasks)

                try:
                    co = _run(["git", "checkout", "--detach", target_sha], cwd=wt_path, check=False)
                    if co.returncode != 0:
                        detail = ((co.stderr or "") + "\n" + (co.stdout or "")).strip()[:800]
                        step_c_failure = {
                            "taskId": task_id,
                            "status": "error",
                            "strategy": strategy,
                            "targetSha": target_sha,
                            "headSha": head_sha,
                            "detail": f"git checkout --detach `{target_sha}` failed:\n{detail}",
                        }
                    else:
                        mg = _run(
                            [
                                "git",
                                "-c",
                                "user.name=factory-land",
                                "-c",
                                "user.email=factory-land@local",
                                "-c",
                                "commit.gpgsign=false",
                                "merge",
                                "--no-ff",
                                "--no-edit",
                                "--no-verify",
                                head_sha,
                            ],
                            cwd=wt_path,
                            check=False,
                        )
                        if mg.returncode != 0:
                            cfiles = [
                                ln.strip()
                                for ln in _run(["git", "diff", "--name-only", "--diff-filter=U"], cwd=wt_path, check=False).stdout.splitlines()
                                if ln.strip()
                            ]
                            if _is_merge_in_progress(wt_path):
                                _run(["git", "merge", "--abort"], cwd=wt_path, check=False)
                            if cfiles:
                                step_c_failure = {
                                    "taskId": task_id,
                                    "status": "conflict",
                                    "strategy": strategy,
                                    "targetRef": target_ref,
                                    "targetSha": target_sha,
                                    "headSha": head_sha,
                                    "conflictFiles": cfiles,
                                    **({"pr": pr_url} if pr_url else {}),
                                    "next": f"Delegate conflict resolution onto `{target_ref}` to task-lead/worker in `{wt_path}`.",
                                }
                            else:
                                detail = ((mg.stderr or "") + "\n" + (mg.stdout or "")).strip()[:800]
                                step_c_failure = {
                                    "taskId": task_id,
                                    "status": "error",
                                    "strategy": strategy,
                                    "targetRef": target_ref,
                                    "targetSha": target_sha,
                                    "headSha": head_sha,
                                    **({"pr": pr_url} if pr_url else {}),
                                    "detail": f"Temporary merge failed without conflicts:\n{detail}",
                                }
                        else:
                            if sync_deps_cmd:
                                diff_names = _run(["git", "diff", "--name-only", head_sha, "HEAD"], cwd=wt_path, check=False).stdout.splitlines()
                                if any(Path(p.strip()).name in LAND_LOCKFILE_BASENAMES for p in diff_names if p.strip()):
                                    ok, _, out = _run_land_command(sync_deps_cmd, wt_path, run_env, 300, 0)
                                    sync_deps_ran = True
                                    if not ok:
                                        step_c_failure = {
                                            "taskId": task_id,
                                            "status": "check_failed",
                                            "strategy": strategy,
                                            "targetRef": target_ref,
                                            "targetSha": target_sha,
                                            "headSha": head_sha,
                                            "failedStage": "syncDeps",
                                            "failedCommand": sync_deps_cmd,
                                            "output": out,
                                            **({"pr": pr_url} if pr_url else {}),
                                        }

                            if step_c_failure is None:
                                for stage, cmd_list, limit in (("check", checks, 120), ("preMergeCheck", pre_merge_checks, 600)):
                                    for cmd in cmd_list:
                                        ok, attempts, out = _run_land_command(cmd, wt_path, run_env, limit, retry_failed_check)
                                        if not ok:
                                            step_c_failure = {
                                                "taskId": task_id,
                                                "status": "check_failed",
                                                "strategy": strategy,
                                                "targetRef": target_ref,
                                                "targetSha": target_sha,
                                                "headSha": head_sha,
                                                "failedStage": stage,
                                                "failedCommand": cmd,
                                                "attempts": attempts,
                                                "output": out,
                                                **({"pr": pr_url} if pr_url else {}),
                                            }
                                            break
                                        if attempts > 1:
                                            flaky_retries.append({"command": cmd, "attempts": attempts})
                                    if step_c_failure is not None:
                                        break
                finally:
                    if _is_merge_in_progress(wt_path):
                        _run(["git", "merge", "--abort"], cwd=wt_path, check=False)
                    restore = _run(["git", "checkout", "--force", branch], cwd=wt_path, check=False)
                    if restore.returncode == 0:
                        agents.wire_hooks(wt_path)
                        _clear_landing_recovery_marker(repo, task_id, task_snapshot, None, holds_repo_lock=False)
                    else:
                        detail = ((restore.stderr or "") + "\n" + (restore.stdout or "")).strip()[:600]
                        step_c_failure = {
                            "taskId": task_id,
                            "status": "error",
                            "strategy": strategy,
                            "targetRef": target_ref,
                            "targetSha": target_sha,
                            "headSha": head_sha,
                            "detail": f"Failed to restore `{wt_path}` to branch `{branch}` after land verification:\n{detail}",
                        }

            if step_c_failure is not None:
                return step_c_failure

        if dry_run:
            return {
                "taskId": task_id,
                "status": "verified",
                "strategy": strategy,
                "verification": verification,
                "targetRef": target_ref,
                "targetSha": target_sha,
                "headSha": head_sha,
                **({"pr": pr_url} if pr_url else {}),
                **({"syncDepsRan": True} if sync_deps_ran else {}),
                **({"flakyRetries": flaky_retries} if flaky_retries else {}),
            }

        # Step D: re-verify target hasn't moved under repo_lock, then land + close.
        # Release repo_lock BEFORE retrying Step A-C if base moved (strict lock order: land_lock -> premerge_lock -> repo_lock).
        base_moved = False
        with layout.repo_lock(repo):
            try:
                _, latest_target_sha = _resolve_land_target_sha(repo, strategy, target, remote)
            except RuntimeError as exc:
                return {"taskId": task_id, "status": "error", "strategy": strategy, "detail": str(exc)}

            if latest_target_sha != target_sha:
                base_moved = True
            elif strategy == "pr":
                assert gh_bin is not None
                mg_pr = _run(
                    [gh_bin, "pr", "merge", pr_url, f"--{pr_method}", "--match-head-commit", head_sha],
                    cwd=repo,
                    check=False,
                )
                if mg_pr.returncode != 0:
                    detail = ((mg_pr.stderr or "") + "\n" + (mg_pr.stdout or "")).strip()[:800]
                    return {
                        "taskId": task_id,
                        "status": "error",
                        "strategy": "pr",
                        "verification": verification,
                        "targetRef": target_ref,
                        "targetSha": target_sha,
                        "headSha": head_sha,
                        "pr": pr_url,
                        "detail": f"gh pr merge `{pr_url}` failed:\n{detail}",
                    }

                merge_sha: Optional[str] = None
                mc_res = _run([gh_bin, "pr", "view", pr_url, "--json", "mergeCommit"], cwd=repo, check=False)
                if mc_res.returncode == 0 and mc_res.stdout.strip():
                    try:
                        mc_data = json.loads(mc_res.stdout)
                        oid = (mc_data.get("mergeCommit") or {}).get("oid") if isinstance(mc_data, dict) else None
                        if isinstance(oid, str) and oid.strip():
                            merge_sha = oid.strip()
                    except json.JSONDecodeError:
                        pass

                try:
                    close_code, close_res = _close_task_locked(
                        repo,
                        task_id=task_id,
                        outcome="merged-pr",
                        into=target,
                        pr=pr_url,
                        merge_sha=merge_sha,
                        remote=remote,
                        holds_land_lock=True,
                    )
                except SystemExit as exc:
                    return {
                        "taskId": task_id,
                        "status": "merged_close_failed",
                        "strategy": "pr",
                        "verification": verification,
                        "targetRef": target_ref,
                        "targetSha": target_sha,
                        "headSha": head_sha,
                        "pr": pr_url,
                        **({"mergeSha": merge_sha} if merge_sha else {}),
                        "detail": str(exc),
                        "next": "PR is already merged on remote; resolve the local close blocker without retrying `gh pr merge`.",
                    }
                if close_code != 0:
                    return {
                        "taskId": task_id,
                        "status": "merged_close_failed",
                        "strategy": "pr",
                        "verification": verification,
                        "targetRef": target_ref,
                        "targetSha": target_sha,
                        "headSha": head_sha,
                        "pr": pr_url,
                        **({"mergeSha": merge_sha} if merge_sha else {}),
                        "closeResult": close_res,
                        "next": "PR is already merged on remote; resolve the local close blocker without retrying `gh pr merge`.",
                    }

                # Best-effort remote branch cleanup (ignore if GitHub already auto-deleted it).
                if remote and branch and branch != target and branch not in protected:
                    _run(["git", "push", remote, "--delete", branch], cwd=repo, check=False)

                return {
                    "taskId": task_id,
                    "status": "landed",
                    "strategy": "pr",
                    "verification": verification,
                    "targetRef": target_ref,
                    "targetSha": target_sha,
                    "headSha": head_sha,
                    "pr": pr_url,
                    **({"mergeSha": merge_sha} if merge_sha else {}),
                    **({"syncDepsRan": True} if sync_deps_ran else {}),
                    **({"flakyRetries": flaky_retries} if flaky_retries else {}),
                    "closed": True,
                    "closeResult": close_res,
                }
            else:
                cur_branch_sha = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo, check=False).stdout.strip()
                if cur_branch_sha != head_sha:
                    return {
                        "taskId": task_id,
                        "status": "blocked_head_moved",
                        "strategy": "local",
                        "verification": verification,
                        "targetRef": target_ref,
                        "targetSha": target_sha,
                        "verifiedHeadSha": head_sha,
                        "currentHeadSha": cur_branch_sha,
                        "next": f"Branch `{branch}` moved during landing; re-run `factory-git finish --task {task_id}` and retry `factory-git land`.",
                    }
                try:
                    close_code, close_res = _close_task_locked(
                        repo,
                        task_id=task_id,
                        outcome="merged-local",
                        into=target,
                        keep_worktree=keep_worktree,
                        holds_land_lock=True,
                    )
                except SystemExit as exc:
                    return {
                        "taskId": task_id,
                        "status": "error",
                        "strategy": "local",
                        "verification": verification,
                        "targetRef": target_ref,
                        "targetSha": target_sha,
                        "headSha": head_sha,
                        "detail": str(exc),
                    }
                if close_code != 0:
                    return {
                        "taskId": task_id,
                        "status": "error",
                        "strategy": "local",
                        "verification": verification,
                        "targetRef": target_ref,
                        "targetSha": target_sha,
                        "headSha": head_sha,
                        "closeResult": close_res,
                    }
                return {
                    "taskId": task_id,
                    "status": "landed",
                    "strategy": "local",
                    "verification": verification,
                    "targetRef": target_ref,
                    "targetSha": target_sha,
                    "headSha": head_sha,
                    **({"syncDepsRan": True} if sync_deps_ran else {}),
                    **({"flakyRetries": flaky_retries} if flaky_retries else {}),
                    "closed": True,
                    "closeResult": close_res,
                }

        if base_moved:
            if attempt == 0:
                continue
            return {
                "taskId": task_id,
                "status": "base_moved",
                "strategy": strategy,
                "targetRef": target_ref,
                "previousTargetSha": target_sha,
                "latestTargetSha": latest_target_sha,
                "headSha": head_sha,
                **({"pr": pr_url} if pr_url else {}),
                "next": f"Target `{target_ref}` moved twice during verification; re-run `factory-git land` once upstream settles.",
            }

    return {"taskId": task_id, "status": "error", "detail": "Unexpected land retry exhaustion."}


def land_tasks(
    repo: Path,
    task_ids: list[str],
    *,
    strategy: str = "auto",
    pr_method: Optional[str] = None,
    into: Optional[str] = None,
    remote: str = "origin",
    retry_failed_check: Optional[int] = None,
    dry_run: bool = False,
    keep_worktree: bool = False,
    ignore_active_preview: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Verify and land one or more approved tasks serially with Fast-Path and merge-check gating."""
    if strategy not in ("auto", "pr", "local"):
        raise SystemExit(f"Unknown strategy: {strategy}")
    deduped = _dedupe_str_list(task_ids)
    if not deduped:
        raise SystemExit("At least one `--task <id>` is required.")

    repo = layout.resolve_cli_repo(repo)
    cfg = layout.load_config(repo)
    land_cfg = cfg.get("land") if isinstance(cfg.get("land"), dict) else {}

    eff_pr_method = (pr_method or str(land_cfg.get("prMethod") or "squash")).strip().lower()
    if eff_pr_method not in LAND_PR_METHODS:
        raise SystemExit(f"Unsupported PR merge method: {eff_pr_method!r} (expected: squash, merge, rebase)")

    if retry_failed_check is None:
        raw_retry = land_cfg.get("retryFailedCheck", 0)
        eff_retry = int(raw_retry) if isinstance(raw_retry, int) and not isinstance(raw_retry, bool) and raw_retry >= 0 else 0
    else:
        if retry_failed_check < 0:
            raise SystemExit("--retry-failed-check must be >= 0")
        eff_retry = retry_failed_check

    target = (into or str(cfg.get("defaultBranch") or "main")).strip()

    results: list[dict[str, Any]] = []
    with layout.land_lock(repo):
        for tid in deduped:
            res = _land_single_task(
                repo,
                cfg,
                tid,
                strategy_opt=strategy,
                pr_method=eff_pr_method,
                target=target,
                remote=remote,
                retry_failed_check=eff_retry,
                dry_run=dry_run,
                keep_worktree=keep_worktree,
                ignore_active_preview=ignore_active_preview,
            )
            results.append(res)

    ok_statuses = {"verified"} if dry_run else {"landed"}
    summary = {
        "landed": sum(1 for r in results if r.get("status") == "landed"),
        "verified": sum(1 for r in results if r.get("status") == "verified"),
        "conflict": sum(1 for r in results if r.get("status") == "conflict"),
        "checkFailed": sum(1 for r in results if r.get("status") == "check_failed"),
        "blocked": sum(1 for r in results if str(r.get("status") or "").startswith("blocked_")),
        "other": sum(
            1
            for r in results
            if r.get("status") not in ("landed", "verified", "conflict", "check_failed")
            and not str(r.get("status") or "").startswith("blocked_")
        ),
    }
    all_ok = all(r.get("status") in ok_statuses for r in results)
    return (0 if all_ok else 1), {
        "ok": all_ok,
        "dryRun": dry_run,
        "target": target,
        "results": results,
        "summary": summary,
    }


def _sandboxes_file(repo: Path) -> Path:
    return layout.state_file(repo, "sandboxes.json")


def load_sandboxes(repo: Path) -> dict[str, dict[str, Any]]:
    raw = layout.load_dict(_sandboxes_file(repo))
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def save_sandboxes(repo: Path, sandboxes: dict[str, dict[str, Any]]) -> None:
    layout.save_json(_sandboxes_file(repo), sandboxes)


def sandbox_paths(repo: Path) -> tuple[Path, ...]:
    """Return resolved worktree paths of all registered sandboxes for `repo`."""
    out: list[Path] = []
    for rec in load_sandboxes(repo).values():
        p = rec.get("worktreePath")
        if isinstance(p, str) and p.strip():
            out.append(Path(os.path.realpath(p)))
    return tuple(out)


def _is_sandbox_transfer_excluded(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return True
    parts = Path(norm).parts
    if any(part in SANDBOX_TRANSFER_EXCLUDED_DIRS for part in parts):
        return True
    for p in (*layout.FINISH_UNSTAGE_PATHS, *layout.PROTECTED_PATHS):
        p_norm = p.strip("/")
        if norm == p_norm or norm.startswith(p_norm + "/"):
            return True
    return False


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _copy_path(src: Path, dst: Path, dst_root: Path) -> None:
    if src.is_dir() and not src.is_symlink():
        return
    cur = dst_root
    for part in dst.relative_to(dst_root).parts[:-1]:
        cur = cur / part
        if cur.is_file() or cur.is_symlink():
            cur.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    _remove_path(dst)
    if src.is_symlink():
        os.symlink(os.readlink(src), dst)
    else:
        shutil.copy2(src, dst)


def _copy_uncommitted_changes(src_wt: Path, dst_wt: Path) -> None:
    """Copy tracked modifications/deletions and non-ignored untracked files from `src_wt` to `dst_wt`."""
    diff_res = _run(["git", "diff", "--name-status", "--no-renames", "-z", "HEAD"], cwd=src_wt, check=False)
    raw_parts = diff_res.stdout.split("\0")
    if raw_parts and raw_parts[-1] == "":
        raw_parts.pop()
    i = 0
    while i + 1 < len(raw_parts):
        status = raw_parts[i]
        rel = raw_parts[i + 1]
        i += 2
        if _is_sandbox_transfer_excluded(rel):
            continue
        src = src_wt / rel
        dst = dst_wt / rel
        if status == "D" or not (src.exists() or src.is_symlink()):
            _remove_path(dst)
        else:
            _copy_path(src, dst, dst_wt)

    untracked_res = _run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=src_wt, check=False)
    for rel in untracked_res.stdout.split("\0"):
        if not rel or _is_sandbox_transfer_excluded(rel):
            continue
        src = src_wt / rel
        dst = dst_wt / rel
        if src.exists() or src.is_symlink():
            _copy_path(src, dst, dst_wt)


def create_sandbox(
    repo: Path,
    name: Optional[str] = None,
    task_id: Optional[str] = None,
    ref: Optional[str] = None,
    mode: str = "local",
) -> dict[str, Any]:
    """Create a disposable verification sandbox worktree recorded in `.factory/sandboxes.json`."""
    if task_id and ref:
        raise SystemExit("`--task` and `--ref` are mutually exclusive.")

    repo = layout.resolve_cli_repo(repo)
    with layout.repo_lock(repo):
        return _create_sandbox_locked(repo, name=name, task_id=task_id, ref=ref, mode=mode)


def _create_sandbox_locked(
    repo: Path,
    name: Optional[str] = None,
    task_id: Optional[str] = None,
    ref: Optional[str] = None,
    mode: str = "local",
) -> dict[str, Any]:
    cfg = layout.load_config(repo)
    sandboxes = load_sandboxes(repo)

    if name is not None:
        sb_name = name.strip()
        if not SANDBOX_NAME_RE.match(sb_name) or ".." in sb_name:
            raise SystemExit(f"Invalid sandbox name: {name!r}")
        if sb_name in sandboxes:
            raise SystemExit(f"Sandbox already exists: {sb_name}")
    else:
        hint = _slug(task_id) if task_id else (_slug(ref) if ref else "")
        while True:
            cand = f"{hint}-{uuid.uuid4().hex[:6]}" if hint else uuid.uuid4().hex[:8]
            if cand not in sandboxes:
                sb_name = cand
                break

    src_wt: Optional[Path] = None
    source_task: Optional[str] = None
    source_ref: Optional[str] = None

    if task_id:
        task_rec = load_tasks(repo).get(task_id)
        if not task_rec:
            raise SystemExit(f"Unknown task: {task_id}")
        src_wt = Path(task_rec["worktreePath"]).resolve()
        if not src_wt.is_dir():
            raise SystemExit(f"Task worktree not found: {src_wt}")
        head_res = _run(["git", "rev-parse", "HEAD"], cwd=src_wt, check=False)
        if head_res.returncode != 0 or not head_res.stdout.strip():
            raise SystemExit(f"Could not resolve HEAD in task worktree: {src_wt}")
        base_ref = head_res.stdout.strip()
        source_task = task_id
        source_ref = base_ref
    elif ref:
        base_ref = ref
        source_ref = ref
    else:
        base_ref = str(cfg.get("defaultBranch") or "HEAD")
        source_ref = base_ref

    sb_id = _slug(sb_name)
    if sb_id.startswith("sandbox-") and len(sb_id) > len("sandbox-"):
        sb_id = sb_id[len("sandbox-") :]
    wt_name = f"sandbox-{sb_id}"
    wt_path = (repo.parent / f"{repo.name}-worktrees" / wt_name).resolve()
    branch: Optional[str] = None
    orca_wt_id: Optional[str] = None

    if mode == "orca":
        orca_bin = shutil.which("orca")
        if not orca_bin:
            raise SystemExit("`orca` CLI not found on PATH.")
        br = f"sandbox/{sb_id}"
        if _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{br}"], cwd=repo, check=False).returncode == 0:
            suffix = uuid.uuid4().hex[:6]
            wt_name = f"{wt_name}-{suffix}"
            br = f"{br}-{suffix}"
        cmd = [
            orca_bin,
            "worktree",
            "create",
            "--repo",
            f"path:{repo}",
            "--name",
            wt_name,
            "--branch",
            br,
            "--no-parent",
            "--json",
        ]
        if base_ref and base_ref != "HEAD":
            cmd.extend(["--base-branch", base_ref])
        res = _run(cmd, cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"orca worktree create failed: {res.stderr or res.stdout}")
        try:
            parsed = json.loads(res.stdout)
        except json.JSONDecodeError:
            raise SystemExit(f"Could not parse worktree path from orca output: {res.stdout[:400]}")
        p_str, orca_wt_id = _extract_orca_wt(parsed)
        if not p_str:
            raise SystemExit(f"Could not parse worktree path from orca output: {res.stdout[:400]}")
        wt_path = Path(p_str).resolve()
        cur_br = _run(["git", "branch", "--show-current"], cwd=wt_path, check=False).stdout.strip()
        branch = cur_br or br
    else:
        if wt_path.exists():
            wt_name = f"{wt_name}-{uuid.uuid4().hex[:6]}"
            wt_path = (repo.parent / f"{repo.name}-worktrees" / wt_name).resolve()
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        res = _run(["git", "worktree", "add", "--detach", str(wt_path), base_ref], cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"git worktree add failed: {res.stderr or res.stdout}")

    if src_wt is not None:
        _copy_uncommitted_changes(src_wt, wt_path)

    layout.exclude_wiring(repo)
    agents.wire_hooks(wt_path)

    rec: dict[str, Any] = {
        "name": sb_name,
        "worktreePath": str(wt_path),
        "mode": mode,
        "sourceTask": source_task,
        "sourceRef": source_ref,
        "branch": branch,
        "orcaWorktreeId": orca_wt_id,
        "createdAt": _now(),
    }
    sandboxes[sb_name] = rec
    save_sandboxes(repo, sandboxes)
    return rec


def list_sandboxes(repo: Path) -> dict[str, Any]:
    """Return all registered sandboxes for `repo` with directory existence checks."""
    repo = layout.resolve_cli_repo(repo)
    items = [
        {**rec, "exists": bool(rec.get("worktreePath") and Path(rec["worktreePath"]).is_dir())}
        for rec in load_sandboxes(repo).values()
    ]
    return {"repo": str(repo), "sandboxes": items}


def remove_sandbox(repo: Path, name: str) -> dict[str, Any]:
    """Immediately delete a disposable sandbox worktree and any temporary branch without safety prompts."""
    repo = layout.resolve_cli_repo(repo)
    with layout.repo_lock(repo):
        return _remove_sandbox_locked(repo, name=name)


def _remove_sandbox_locked(repo: Path, name: str) -> dict[str, Any]:
    cfg = layout.load_config(repo)
    sandboxes = load_sandboxes(repo)
    rec = sandboxes.get(name)
    if not rec:
        raise SystemExit(f"Unknown sandbox: {name}")

    wt_path = Path(rec["worktreePath"]) if rec.get("worktreePath") else None
    worktree_removed = _remove_worktree(repo, rec)
    if wt_path and wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
        _run(["git", "worktree", "prune"], cwd=repo, check=False)
        worktree_removed = worktree_removed or (not wt_path.exists())

    branch = str(rec.get("branch") or "")
    protected = set(cfg.get("protectedBranches") or [])
    default_branch = str(cfg.get("defaultBranch") or "")
    branch_deleted = False
    if branch and branch != default_branch and branch not in protected:
        exists = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo, check=False).returncode == 0
        if exists:
            res = _run(["git", "branch", "-D", branch], cwd=repo, check=False)
            branch_deleted = res.returncode == 0

    _run(["git", "worktree", "prune"], cwd=repo, check=False)
    sandboxes.pop(name, None)
    save_sandboxes(repo, sandboxes)
    return {
        **rec,
        "removed": True,
        "worktreeRemoved": worktree_removed,
        "branchDeleted": branch_deleted,
    }


def prune_sandboxes(repo: Path) -> dict[str, Any]:
    """Remove all registered sandboxes for `repo` and prune git worktree metadata."""
    repo = layout.resolve_cli_repo(repo)
    names = list(load_sandboxes(repo).keys())
    removed = [remove_sandbox(repo, name) for name in names]
    _run(["git", "worktree", "prune"], cwd=repo, check=False)
    return {"repo": str(repo), "removed": removed, "count": len(removed)}


def sync_previews(repo: Path) -> dict[str, Any]:
    """Idempotently resync Caddy routes for all active tasks in `repo` under `repo_lock`."""
    repo = layout.resolve_cli_repo(repo)
    with layout.repo_lock(repo):
        cfg = layout.load_config(repo)
        tasks = load_tasks(repo)
        result = preview.sync_repo_previews(repo, cfg, tasks, save_checkpoint=lambda t: save_tasks(repo, t))
        if result.get("enabled"):
            save_tasks(repo, tasks)
        if result.get("warning"):
            sys.stderr.write(f"[preview] {result['warning']}\n")
        return result


def get_task_preview_url(repo: Path, task_id: str, service: Optional[str] = None) -> dict[str, Any]:
    """Return allocated Preview URLs for an active `task_id` (optionally filtered to one `service`)."""
    repo = layout.resolve_cli_repo(repo)
    task = load_tasks(repo).get(task_id)
    if not task:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("status") in CLOSED_STATUSES:
        raise SystemExit(f"Task `{task_id}` is already `{task.get('status')}`; its preview ports have been released.")
    prev = task.get("preview")
    if not isinstance(prev, dict) or not isinstance(prev.get("services"), dict):
        raise SystemExit(f"Task `{task_id}` has no preview configuration recorded.")
    svcs = prev["services"]
    urls = {name: svc.get("url") for name, svc in svcs.items() if isinstance(svc, dict)}
    if service:
        svc_rec = svcs.get(service)
        if not isinstance(svc_rec, dict):
            raise SystemExit(f"Unknown preview service `{service}` for task `{task_id}` (available: {', '.join(svcs)}).")
        selected_url = svc_rec.get("url")
        selected_fallback = svc_rec.get("fallbackUrl")
    else:
        selected_url = prev.get("url")
        selected_fallback = prev.get("fallbackUrl")
    return {
        "taskId": task_id,
        "service": service,
        "url": selected_url,
        "fallbackUrl": selected_fallback,
        "urls": urls,
        "ports": prev.get("ports", {}),
        "proxyStatus": prev.get("proxyStatus"),
        "envFile": prev.get("envFile"),
    }


def get_task_preview_env(repo: Path, task_id: str) -> dict[str, Any]:
    """Return allocated preview environment variables and dotenv representation for an active `task_id`."""
    repo = layout.resolve_cli_repo(repo)
    task = load_tasks(repo).get(task_id)
    if not task:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("status") in CLOSED_STATUSES:
        raise SystemExit(f"Task `{task_id}` is already `{task.get('status')}`; its preview ports have been released.")
    prev = task.get("preview")
    if not isinstance(prev, dict):
        raise SystemExit(f"Task `{task_id}` has no preview configuration recorded.")
    env_map = preview.build_preview_env_map(task_id, prev)
    return {
        "taskId": task_id,
        "envFile": prev.get("envFile"),
        "proxyStatus": prev.get("proxyStatus"),
        "env": env_map,
        "dotenv": preview.format_dotenv(task_id, env_map),
    }
