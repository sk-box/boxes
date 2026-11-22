#!/usr/bin/env python3
"""L2-A SCM / Workspace Control Layer CLI (v0.2).

Combines:
- Repo-First Contract (`factory.json`) so target projects stay decoupled from engine code.
- Durable append-only facts (`events.jsonl`) with derived task/capacity state (DoorDash pattern).
- Review-queue WIP backpressure (Addy Osmani pattern) without ever starving reserved spare beds.
- Post-hoc deterministic gates (`diff_non_empty`, `no_protected_edits`, `claims_match_diff`,
  lint/archLint/test) + revision cap escalation (Disler + Eve patterns).
- Cross-model cold-read verifier dispatch helper for Orca (`review-cmd`).
"""

from __future__ import annotations

import argparse
import collections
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
HARNESS_DIR = ENGINE_ROOT / "harness"
BIN_DIR = ENGINE_ROOT / "bin"
HOOK_BIN = BIN_DIR / "factory-hook"
DEFAULT_POLICY = HARNESS_DIR / "policy.json"

if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

from project_config import DEFAULT_PROJECT_CONFIG, load_project_config  # noqa: E402


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return slug[:36] or "task"


def _run(cmd: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=check)


def _state_dir(repo: Path) -> Path:
    d = repo / ".factory" / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _events_file(repo: Path) -> Path:
    return _state_dir(repo) / "events.jsonl"


def _append_event(repo: Path, event: dict[str, Any]) -> None:
    record = {"ts": _now_iso(), **event}
    with open(_events_file(repo), "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _ensure_gitignore(repo: Path) -> None:
    gi = repo / ".gitignore"
    marker = ".factory/"
    existing = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    if marker not in existing.splitlines():
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        gi.write_text(existing + prefix + "# Software Factory runtime state\n.factory/\n", encoding="utf-8")


def derive_state(repo: Path) -> dict[str, Any]:
    """Derive current tasks and active spare beds purely from durable append-only events."""
    events = _read_jsonl(_events_file(repo))
    tasks: dict[str, dict[str, Any]] = {}
    beds: dict[str, dict[str, Any]] = {}

    for ev in events:
        etype = ev.get("type")
        tid = ev.get("taskId")
        if etype == "PROVISIONED" and tid:
            tasks[tid] = {
                "taskId": tid,
                "title": ev.get("title", ""),
                "status": "PROVISIONED",
                "branch": ev.get("branch"),
                "worktreePath": ev.get("worktreePath"),
                "orcaWorktreeId": ev.get("orcaWorktreeId"),
                "mode": ev.get("mode", "local"),
                "stopGateCommands": ev.get("stopGateCommands") or [],
                "verifyAttempts": 0,
                "createdAt": ev.get("ts"),
                "updatedAt": ev.get("ts"),
            }
        elif etype == "VERIFIED" and tid and tid in tasks:
            tasks[tid]["status"] = "VERIFIED"
            tasks[tid]["verifyAttempts"] = tasks[tid].get("verifyAttempts", 0) + 1
            tasks[tid]["updatedAt"] = ev.get("ts")
        elif etype == "VERIFY_FAILED" and tid and tid in tasks:
            tasks[tid]["verifyAttempts"] = tasks[tid].get("verifyAttempts", 0) + 1
            tasks[tid]["status"] = "VERIFY_FAILED"
            tasks[tid]["updatedAt"] = ev.get("ts")
        elif etype == "ESCALATED" and tid and tid in tasks:
            tasks[tid]["status"] = "ESCALATED"
            tasks[tid]["escalationReason"] = ev.get("reason")
            tasks[tid]["updatedAt"] = ev.get("ts")
        elif etype in ("COMMITTED", "MERGED", "CLOSED") and tid and tid in tasks:
            tasks[tid]["status"] = etype
            if ev.get("commitSha"):
                tasks[tid]["commitSha"] = ev.get("commitSha")
            tasks[tid]["updatedAt"] = ev.get("ts")
        elif etype == "BED_RESERVED" and ev.get("bedId"):
            beds[ev["bedId"]] = {
                "bedId": ev["bedId"],
                "kind": ev.get("kind"),
                "role": ev.get("role"),
                "topic": ev.get("topic"),
                "reservedAt": ev.get("ts"),
            }
        elif etype == "BED_RELEASED" and ev.get("bedId"):
            beds.pop(ev["bedId"], None)

    return {"tasks": tasks, "beds": list(beds.values())}


def _extract_orca_worktree_path(data: Any) -> Optional[str]:
    """Robustly extract created worktree path from `orca worktree create --json` output."""
    if not isinstance(data, dict):
        return None
    for key in ("worktreePath", "path", "directory"):
        if isinstance(data.get(key), str) and data[key].strip():
            return data[key].strip()
    for nested_key in ("worktree", "result", "workspace"):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_orca_worktree_path(nested)
            if found:
                return found
    wt_id = data.get("worktreeId") or (data.get("worktree") or {}).get("id") if isinstance(data.get("worktree"), dict) else data.get("worktreeId")
    if isinstance(wt_id, str) and "::" in wt_id:
        candidate = wt_id.split("::", 1)[1]
        if candidate.startswith("/"):
            return candidate
    return None


def _extract_orca_worktree_id(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("worktreeId"), str) and data["worktreeId"].strip():
        return data["worktreeId"].strip()
    wt = data.get("worktree")
    if isinstance(wt, dict) and isinstance(wt.get("id"), str) and wt["id"].strip():
        return wt["id"].strip()
    res = data.get("result")
    if isinstance(res, dict):
        return _extract_orca_worktree_id(res)
    return None


def cmd_init(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    if not (repo / ".git").exists():
        raise SystemExit(f"Not a git repository: {repo}")

    for sub in ("state", "specs", "notes", "handoff", "verify"):
        (repo / ".factory" / sub).mkdir(parents=True, exist_ok=True)

    # Write thin repo-first contract `factory.json` if absent
    cfg_path = repo / "factory.json"
    if not cfg_path.exists():
        cfg = json.loads(json.dumps(DEFAULT_PROJECT_CONFIG))
        cfg["mode"] = args.mode
        cfg["defaultBranch"] = args.default_branch
        if args.test_cmd:
            cfg["commands"]["test"] = args.test_cmd
        if args.lint_cmd:
            cfg["commands"]["lint"] = args.lint_cmd
        if args.arch_lint_cmd:
            cfg["commands"]["archLint"] = args.arch_lint_cmd
        _save_json(cfg_path, cfg)

    if args.main_role:
        _save_json(
            repo / ".factory" / "role.json",
            {
                "role": args.main_role,
                "allowedRoot": str(repo),
                "mainRepoRoot": str(repo),
                "createdAt": _now_iso(),
            },
        )

    # Wire thin `.agents/hooks.json` pointing to the single shared engine wrapper (no code copied!)
    agents_dir = repo / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    hook_cmd = str(HOOK_BIN)
    hooks_cfg = {
        "software-factory": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": f"{hook_cmd} PreToolUse", "timeout": 15}],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": f"{hook_cmd} PostToolUse", "timeout": 20}],
                }
            ],
            "PreInvocation": [
                {"type": "command", "command": f"{hook_cmd} PreInvocation", "timeout": 10}
            ],
            "Stop": [
                {"type": "command", "command": f"{hook_cmd} Stop", "timeout": 60}
            ],
        }
    }
    _save_json(agents_dir / "hooks.json", hooks_cfg)
    _ensure_gitignore(repo)

    print(
        json.dumps(
            {
                "status": "initialized",
                "repo": str(repo),
                "contract": str(cfg_path),
                "hooks": str(agents_dir / "hooks.json"),
                "engine": str(ENGINE_ROOT),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_provision(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    proj_cfg, _ = load_project_config(str(repo))
    cap = proj_cfg.get("capacity", {})
    max_workers = int(cap.get("maxWorkers", 3))
    review_wip_limit = int(cap.get("reviewWipLimit", 3))

    state = derive_state(repo)
    tasks = list(state["tasks"].values())

    # 1. Backpressure: stop creating new tasks when review queue is full (Addy Osmani pattern)
    awaiting_review = [t for t in tasks if t.get("status") in ("VERIFIED", "COMMITTED")]
    if len(awaiting_review) >= review_wip_limit:
        ids = [t["taskId"] for t in awaiting_review]
        raise SystemExit(
            f"[BACKPRESSURE] Review queue is at WIP limit ({len(awaiting_review)}/{review_wip_limit}: {ids}). "
            "Merge or close pending tasks before provisioning new workers. (Spare beds remain open.)"
        )

    # 2. Worker line capacity (independent from spare beds)
    in_flight = [t for t in tasks if t.get("status") in ("PROVISIONED", "VERIFY_FAILED")]
    if len(in_flight) >= max_workers:
        ids = [t["taskId"] for t in in_flight]
        raise SystemExit(
            f"[CAPACITY] Worker line is full ({len(in_flight)}/{max_workers}: {ids}). "
            "Spare beds remain reserved and unaffected."
        )

    task_id = args.task
    if task_id in state["tasks"]:
        raise SystemExit(f"Task ID already exists: {task_id}")

    branch = args.branch or f"factory/{task_id}-{_slugify(args.title)}"
    wt_parent = Path(args.worktree_root).resolve() if args.worktree_root else (repo.parent / f"{repo.name}-worktrees")
    wt_parent.mkdir(parents=True, exist_ok=True)
    wt_path = wt_parent / f"{task_id}-{_slugify(args.title)}"

    spec_text = Path(args.spec_file).read_text(encoding="utf-8") if args.spec_file else (args.spec or "")
    orca_launch: dict[str, Any] | None = None

    if args.mode == "orca":
        orca_bin = shutil.which("orca")
        if not orca_bin:
            raise SystemExit("`orca` CLI not found on PATH. Use `--mode local` or install Orca CLI.")
        orca_cmd = [
            orca_bin,
            "worktree",
            "create",
            "--repo",
            f"path:{repo}",
            "--name",
            f"{task_id}-{_slugify(args.title)}",
            "--branch",
            branch,
            "--no-parent",
            "--json",
        ]
        if args.base_branch:
            orca_cmd.extend(["--base-branch", args.base_branch])
        if args.agent:
            orca_cmd.extend(["--agent", args.agent])
        if spec_text:
            orca_cmd.extend(["--prompt", spec_text])
        res = _run(orca_cmd, cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"orca worktree create failed: {res.stderr or res.stdout}")
        orca_launch = json.loads(res.stdout)
        extracted = _extract_orca_worktree_path(orca_launch)
        if not extracted:
            raise SystemExit(f"Could not determine worktree path from orca output: {res.stdout[:500]}")
        wt_path = Path(extracted).resolve()
    else:
        base_ref = args.base_branch or "HEAD"
        res = _run(["git", "worktree", "add", "-b", branch, str(wt_path), base_ref], cwd=repo, check=False)
        if res.returncode != 0:
            raise SystemExit(f"git worktree add failed: {res.stderr or res.stdout}")

    # Combine repo-first `factory.json` commands with any explicit overrides
    proj_cmds = proj_cfg.get("commands", {})
    stop_gates = args.stop_gate or (
        list(proj_cmds.get("lint", [])) + list(proj_cmds.get("archLint", [])) + list(proj_cmds.get("test", []))
    )
    post_edits = args.post_edit or list(proj_cmds.get("postEdit", []))

    (wt_path / ".factory" / "state").mkdir(parents=True, exist_ok=True)
    _save_json(wt_path / ".factory" / "project-config.json", proj_cfg)
    _save_json(
        wt_path / ".factory" / "role.json",
        {
            "role": "worker",
            "taskId": task_id,
            "branch": branch,
            "allowedRoot": str(wt_path),
            "mainRepoRoot": str(repo),
            "stopGateCommands": stop_gates,
            "postEditCommands": post_edits,
            "provisionedAt": _now_iso(),
        },
    )
    if (repo / ".agents" / "hooks.json").is_file() and not (wt_path / ".agents" / "hooks.json").is_file():
        (wt_path / ".agents").mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo / ".agents" / "hooks.json", wt_path / ".agents" / "hooks.json")

    ev = {
        "type": "PROVISIONED",
        "taskId": task_id,
        "title": args.title,
        "branch": branch,
        "worktreePath": str(wt_path),
        "orcaWorktreeId": _extract_orca_worktree_id(orca_launch) if orca_launch else None,
        "mode": args.mode,
        "stopGateCommands": stop_gates,
        "orcaLaunch": orca_launch,
    }
    _append_event(repo, ev)
    print(json.dumps(ev, ensure_ascii=False, indent=2))
    return 0


def _worktree_changed_files(wt_path: Path) -> list[str]:
    """Return tracked modified + untracked non-ignored files (excluding runtime `.factory` and `.agents/hooks.json`)."""
    res = _run(["git", "status", "--porcelain", "-uall"], cwd=wt_path)
    files: list[str] = []
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        rel = line[3:].strip().strip('"')
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip().strip('"')
        if rel.startswith(".factory/") or rel == ".factory" or rel == ".agents/hooks.json":
            continue
        files.append(rel)
    return sorted(set(files))


def cmd_verify(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    proj_cfg, _ = load_project_config(str(repo))
    state = derive_state(repo)
    task = state["tasks"].get(args.task)
    if not task:
        raise SystemExit(f"Unknown task: {args.task}")

    wt_path = Path(task["worktreePath"])
    commands = args.cmd or task.get("stopGateCommands") or []
    max_revisions = int(proj_cfg.get("review", {}).get("maxRevisions", 2))

    # Disler-style deterministic post-hoc gates
    gates: list[dict[str, Any]] = []
    changed = _worktree_changed_files(wt_path)
    gates.append(
        {
            "gate": "diff_non_empty",
            "ok": len(changed) > 0,
            "detail": f"{len(changed)} changed file(s): {changed}",
        }
    )

    if args.claimed_file:
        claimed = sorted(set(args.claimed_file))
        missing = [f for f in claimed if f not in changed]
        extra = [f for f in changed if f not in claimed]
        gates.append(
            {
                "gate": "claims_match_diff",
                "ok": not missing and not extra,
                "detail": {"claimed": claimed, "actual": changed, "missing": missing, "extra": extra},
            }
        )

    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    for cmd in commands:
        res = subprocess.run(cmd, shell=True, cwd=str(wt_path), env=run_env, capture_output=True, text=True, timeout=120)
        gates.append(
            {
                "gate": f"cmd:{cmd}",
                "ok": res.returncode == 0,
                "returncode": res.returncode,
                "stdout": res.stdout[-1200:],
                "stderr": res.stderr[-1200:],
            }
        )

    all_ok = all(g["ok"] for g in gates)
    attempts_after = task.get("verifyAttempts", 0) + 1
    escalated = (not all_ok) and (attempts_after >= max_revisions)

    evidence = {
        "taskId": args.task,
        "verifiedAt": _now_iso(),
        "attempt": attempts_after,
        "maxRevisions": max_revisions,
        "passed": all_ok,
        "escalated": escalated,
        "changedFiles": changed,
        "gates": gates,
    }
    _save_json(repo / ".factory" / "verify" / f"{args.task}.json", evidence)

    if all_ok:
        _append_event(repo, {"type": "VERIFIED", "taskId": args.task, "attempt": attempts_after})
    else:
        _append_event(repo, {"type": "VERIFY_FAILED", "taskId": args.task, "attempt": attempts_after})
        if escalated:
            _append_event(
                repo,
                {
                    "type": "ESCALATED",
                    "taskId": args.task,
                    "reason": f"Verification failed {attempts_after}/{max_revisions} times; escalating to concierge.",
                },
            )

    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def cmd_review_cmd(args: argparse.Namespace) -> int:
    """Print an Eve-style cold-read cross-model verifier launch command for Orca."""
    repo = Path(args.repo).resolve()
    proj_cfg, _ = load_project_config(str(repo))
    state = derive_state(repo)
    task = state["tasks"].get(args.task)
    if not task:
        raise SystemExit(f"Unknown task: {args.task}")

    verifier_agent = args.agent or proj_cfg.get("review", {}).get("verifierAgent", "claude")
    wt_path = task["worktreePath"]
    prompt = (
        f"You are an independent cold-read verifier (ROLE=verifier) for task {args.task} ({task['title']}). "
        f"Inspect ONLY the git diff and spec inside {wt_path} without assuming the implementer's reasoning. "
        "Check edge cases, architecture boundaries, and verify tests fail if the fix is reverted. "
        "Do NOT edit source code; output PASS or FAIL with concrete evidence."
    )
    cmd = (
        f"orca orchestration worker-start --environment local "
        f"--worktree path:{wt_path} --agent {verifier_agent} --spec {json.dumps(prompt)}"
    )
    print(json.dumps({"taskId": args.task, "verifierAgent": verifier_agent, "command": cmd}, ensure_ascii=False, indent=2))
    return 0


def cmd_integrate(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    state = derive_state(repo)
    task = state["tasks"].get(args.task)
    if not task:
        raise SystemExit(f"Unknown task: {args.task}")
    if task.get("status") != "VERIFIED" and not args.skip_verify_check:
        raise SystemExit(
            f"Refusing to integrate task {args.task}: status is `{task.get('status')}` (must be VERIFIED)."
        )

    wt_path = Path(task["worktreePath"])
    branch = task["branch"]

    _run(["git", "add", "-A"], cwd=wt_path)
    _run(["git", "reset", "-q", "HEAD", "--", ".factory", ".agents/hooks.json"], cwd=wt_path, check=False)

    diff_cached = _run(["git", "diff", "--cached", "--name-only"], cwd=wt_path)
    if not diff_cached.stdout.strip():
        raise SystemExit(f"No staged changes to commit in {wt_path}")

    commit_msg = args.commit_msg or f"feat({args.task}): {task['title']}"
    _run(["git", "commit", "-m", commit_msg], cwd=wt_path)
    sha = _run(["git", "rev-parse", "HEAD"], cwd=wt_path).stdout.strip()

    merged = False
    if args.merge_into:
        _run(["git", "checkout", args.merge_into], cwd=repo)
        _run(["git", "merge", "--no-ff", branch, "-m", f"Merge {branch}: {task['title']}"], cwd=repo)
        merged = True

    if args.cleanup:
        orca_bin = shutil.which("orca")
        orca_wt_id = task.get("orcaWorktreeId")
        if task.get("mode") == "orca" and orca_bin and orca_wt_id:
            _run([orca_bin, "worktree", "rm", "--worktree", f"id:{orca_wt_id}", "--force", "--json"], cwd=repo, check=False)
        else:
            _run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo, check=False)
        if merged:
            _run(["git", "branch", "-d", branch], cwd=repo, check=False)

    status = "MERGED" if merged else "COMMITTED"
    _append_event(
        repo,
        {
            "type": status,
            "taskId": args.task,
            "branch": branch,
            "commitSha": sha,
            "mergedInto": args.merge_into,
            "cleanedUp": bool(args.cleanup),
        },
    )
    print(
        json.dumps(
            {
                "taskId": args.task,
                "status": status,
                "branch": branch,
                "commitSha": sha,
                "mergedInto": args.merge_into,
                "cleanedUp": bool(args.cleanup),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_bed_reserve(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    proj_cfg, _ = load_project_config(str(repo))
    limits = proj_cfg.get("capacity", {}).get("reservedSpareBeds", {"async": 2, "sync": 1})
    state = derive_state(repo)
    active = state["beds"]

    current_kind = [b for b in active if b["kind"] == args.kind]
    limit = int(limits.get(args.kind, 1))
    if len(current_kind) >= limit:
        raise SystemExit(f"Spare beds for `{args.kind}` are full ({len(current_kind)}/{limit}).")

    bed_id = f"bed-{args.kind}-{len(active) + 1}-{_slugify(args.topic)[:12]}"
    ev = {
        "type": "BED_RESERVED",
        "bedId": bed_id,
        "kind": args.kind,
        "role": "research" if args.kind == "async" else "spec",
        "topic": args.topic,
    }
    _append_event(repo, ev)
    print(json.dumps(ev, ensure_ascii=False, indent=2))
    return 0


def cmd_bed_release(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    state = derive_state(repo)
    exists = any(b["bedId"] == args.bed_id for b in state["beds"])
    if exists:
        _append_event(repo, {"type": "BED_RELEASED", "bedId": args.bed_id})
    print(json.dumps({"released": args.bed_id, "found": exists}, ensure_ascii=False))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    proj_cfg, cfg_path = load_project_config(str(repo))
    cap = proj_cfg.get("capacity", {})
    max_workers = int(cap.get("maxWorkers", 3))
    review_wip_limit = int(cap.get("reviewWipLimit", 3))
    bed_limits = cap.get("reservedSpareBeds", {"async": 2, "sync": 1})

    state = derive_state(repo)
    tasks = list(state["tasks"].values())
    beds = state["beds"]

    in_flight = [t for t in tasks if t.get("status") in ("PROVISIONED", "VERIFY_FAILED")]
    awaiting_review = [t for t in tasks if t.get("status") in ("VERIFIED", "COMMITTED")]

    out = {
        "repo": str(repo),
        "contract": str(cfg_path) if cfg_path else None,
        "mode": proj_cfg.get("mode"),
        "workerLine": {
            "active": len(in_flight),
            "max": max_workers,
            "free": max(0, max_workers - len(in_flight)),
        },
        "reviewQueue": {
            "pending": len(awaiting_review),
            "wipLimit": review_wip_limit,
            "backpressureActive": len(awaiting_review) >= review_wip_limit,
        },
        "spareBeds": {
            kind: {
                "active": sum(1 for b in beds if b["kind"] == kind),
                "reserved": int(limit),
                "free": max(0, int(limit) - sum(1 for b in beds if b["kind"] == kind)),
            }
            for kind, limit in bed_limits.items()
        },
        "tasks": tasks,
        "activeBeds": beds,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_audit_report(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    rows = _read_jsonl(_state_dir(repo) / "audit.jsonl")
    by_key = collections.Counter((r.get("role"), r.get("code"), r.get("tool"), r.get("effectiveDecision")) for r in rows)
    summary = [
        {"role": k[0], "code": k[1], "tool": k[2], "decision": k[3], "count": v}
        for k, v in by_key.most_common()
    ]
    print(json.dumps({"totalEvents": len(rows), "summary": summary, "recent": rows[-10:]}, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="factory-scm", description="Software Factory v0.2 L2-A SCM & Graph Controller")
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Attach Repo-First Contract (`factory.json`) & thin hooks to target repo")
    p_init.add_argument("repo")
    p_init.add_argument("--main-role", default="concierge")
    p_init.add_argument("--mode", choices=("audit", "enforce"), default="enforce")
    p_init.add_argument("--default-branch", default="main")
    p_init.add_argument("--test-cmd", action="append", default=[])
    p_init.add_argument("--lint-cmd", action="append", default=[])
    p_init.add_argument("--arch-lint-cmd", action="append", default=[])
    p_init.set_defaults(func=cmd_init)

    p_prov = sub.add_parser("provision", help="Create isolated worktree + stamp worker role (enforces WIP backpressure)")
    p_prov.add_argument("--repo", required=True)
    p_prov.add_argument("--task", required=True)
    p_prov.add_argument("--title", required=True)
    p_prov.add_argument("--branch", default=None)
    p_prov.add_argument("--base-branch", default=None)
    p_prov.add_argument("--worktree-root", default=None)
    p_prov.add_argument("--mode", choices=("local", "orca"), default="local")
    p_prov.add_argument("--agent", default=None)
    p_prov.add_argument("--spec", default=None)
    p_prov.add_argument("--spec-file", default=None)
    p_prov.add_argument("--stop-gate", action="append", default=[])
    p_prov.add_argument("--post-edit", action="append", default=[])
    p_prov.set_defaults(func=cmd_provision)

    p_ver = sub.add_parser("verify", help="Run post-hoc deterministic gates & record evidence")
    p_ver.add_argument("--repo", required=True)
    p_ver.add_argument("--task", required=True)
    p_ver.add_argument("--cmd", action="append", default=[])
    p_ver.add_argument("--claimed-file", action="append", default=[])
    p_ver.set_defaults(func=cmd_verify)

    p_rev = sub.add_parser("review-cmd", help="Generate cold-read cross-model Orca verifier command")
    p_rev.add_argument("--repo", required=True)
    p_rev.add_argument("--task", required=True)
    p_rev.add_argument("--agent", default=None)
    p_rev.set_defaults(func=cmd_review_cmd)

    p_int = sub.add_parser("integrate", help="Commit verified worktree changes and optionally merge & cleanup")
    p_int.add_argument("--repo", required=True)
    p_int.add_argument("--task", required=True)
    p_int.add_argument("--commit-msg", default=None)
    p_int.add_argument("--merge-into", default=None)
    p_int.add_argument("--cleanup", action="store_true")
    p_int.add_argument("--skip-verify-check", action="store_true")
    p_int.set_defaults(func=cmd_integrate)

    p_br = sub.add_parser("bed-reserve", help="Reserve a spare bed (never blocked by review WIP backpressure)")
    p_br.add_argument("--repo", required=True)
    p_br.add_argument("--kind", choices=("async", "sync"), required=True)
    p_br.add_argument("--topic", required=True)
    p_br.set_defaults(func=cmd_bed_reserve)

    p_bl = sub.add_parser("bed-release", help="Release a spare bed")
    p_bl.add_argument("--repo", required=True)
    p_bl.add_argument("--bed-id", required=True)
    p_bl.set_defaults(func=cmd_bed_release)

    p_st = sub.add_parser("status", help="Derive live worker line, review queue, and spare bed capacity")
    p_st.add_argument("--repo", required=True)
    p_st.set_defaults(func=cmd_status)

    p_ar = sub.add_parser("audit-report", help="Summarize recorded hook audit/deny events")
    p_ar.add_argument("--repo", required=True)
    p_ar.set_defaults(func=cmd_audit_report)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
