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


# The factory hook events, defined once so no agent's wiring can drift from another's.
# event -> (timeout seconds, fires once per tool call)
FACTORY_HOOK_EVENTS: dict[str, tuple[int, bool]] = {
    "SessionStart": (10, False),
    "PreToolUse": (15, True),
    "PostToolUse": (20, True),
    "PreInvocation": (10, False),
    "UserPromptSubmit": (10, False),
    "Stop": (120, False),
}
# Each agent has one event that fires per user prompt (where a session declares its role): Antigravity calls
# it PreInvocation, Claude Code and Codex call it UserPromptSubmit.
AGY_HOOK_EVENTS = [e for e in FACTORY_HOOK_EVENTS if e != "UserPromptSubmit"]
CLAUDE_HOOK_EVENTS = [e for e in FACTORY_HOOK_EVENTS if e != "PreInvocation"]
# Claude-only plugins that change behavior at session start. Switched off inside factory repos so a Claude
# session gets the same environment as any other agent; rules worth keeping belong in roles/*.md.
CLAUDE_PLUGINS_OFF = ["ponytail@ponytail", "i-have-adhd@i-have-adhd"]


def _hook_cmd(event: str) -> dict[str, Any]:
    return {"type": "command", "command": f"{HOOK_BIN} {event}", "timeout": FACTORY_HOOK_EVENTS[event][0]}


def _load_dict(path: Path) -> dict[str, Any]:
    data = _load_json(path, {})
    return data if isinstance(data, dict) else {}


def _wire_hooks(target_dir: Path) -> None:
    """Wire the factory hook for every supported agent in `target_dir` (main repo or worktree).

    Antigravity reads `.agents/hooks.json`; Claude Code reads `.claude/settings.local.json`; Codex reads `.codex/hooks.json`.
    Both come from FACTORY_HOOK_EVENTS. Only our own entries are replaced; anything else in the files is kept.
    """
    agy_path = target_dir / ".agents" / "hooks.json"
    agy = _load_dict(agy_path)
    agy["software-factory"] = {
        e: ([{"matcher": "*", "hooks": [_hook_cmd(e)]}] if per_tool else [_hook_cmd(e)])
        for e, (_, per_tool) in FACTORY_HOOK_EVENTS.items()
        if e in AGY_HOOK_EVENTS
    }
    _save_json(agy_path, agy)

    claude_path = target_dir / ".claude" / "settings.local.json"
    claude = _load_dict(claude_path)
    if not isinstance(claude.get("hooks"), dict):
        claude["hooks"] = {}
    claude["hooks"].update(
        {
            e: [{"matcher": "*", "hooks": [_hook_cmd(e)]}] if FACTORY_HOOK_EVENTS[e][1] else [{"hooks": [_hook_cmd(e)]}]
            for e in CLAUDE_HOOK_EVENTS
        }
    )
    # Codex CLI reads `.codex/hooks.json` (same shape as Claude's). Linked worktrees take the hook
    # declarations from the main checkout, but still need their own `.codex/` directory to exist.
    codex_path = target_dir / ".codex" / "hooks.json"
    codex = {k: v for k, v in _load_dict(codex_path).items() if k in ("description", "hooks")}
    if not isinstance(codex.get("hooks"), dict):
        codex["hooks"] = {}
    codex["hooks"].update({e: [{"hooks": [_hook_cmd(e)]}] for e in CLAUDE_HOOK_EVENTS})  # no matcher = every tool
    _save_json(codex_path, codex)

    if not isinstance(claude.get("enabledPlugins"), dict):
        claude["enabledPlugins"] = {}
    claude["enabledPlugins"].update({p: False for p in CLAUDE_PLUGINS_OFF})
    _save_json(claude_path, claude)


def _codex_rpc(calls: list[tuple[str, dict[str, Any]]], timeout: float = 40.0) -> list[dict[str, Any]]:
    """Run JSON-RPC calls against `codex app-server` (the same API the Codex UI uses) and return the replies."""
    import threading
    import time

    proc = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    lines: list[str] = []
    threading.Thread(target=lambda: lines.extend(proc.stdout), daemon=True).start()  # type: ignore[arg-type]

    def send(msg: dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]

    def wait(rid: int) -> dict[str, Any]:
        end, seen = time.time() + timeout, 0
        while time.time() < end:
            for line in lines[seen:]:
                seen += 1
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == rid:
                    return msg
            time.sleep(0.1)
        raise TimeoutError(f"codex app-server did not answer request {rid}")

    try:
        send({"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "software-factory", "title": "software-factory", "version": "1"}}})
        wait(0)
        send({"method": "initialized"})
        out = []
        for i, (method, params) in enumerate(calls, start=1):
            send({"id": i, "method": method, "params": params})
            out.append(wait(i))
        return out
    finally:
        proc.terminate()


def _trust_codex_hooks(repo: Path) -> str:
    """Tell Codex to trust this repo and the factory hooks in it, the way its own "Trust all" does.

    Codex skips project hooks until the project and each hook are trusted. Worktrees share the main
    checkout's trust, so this runs once per repo. Returns a short status for the init output.
    """
    if os.environ.get("FACTORY_CODEX_TRUST") == "0" or not shutil.which("codex"):
        return "skipped"
    try:
        _codex_rpc([("config/batchWrite", {"edits": [{"keyPath": "projects", "value": {str(repo): {"trust_level": "trusted"}}, "mergeStrategy": "upsert"}], "reloadUserConfig": True})])
        listed = _codex_rpc([("hooks/list", {"cwds": [str(repo)]})])[0]
        ours = [
            h
            for entry in listed.get("result", {}).get("data", [])
            for h in entry.get("hooks", [])
            if str(h.get("command", "")).startswith(str(HOOK_BIN)) and h.get("sourcePath") == str(repo / ".codex" / "hooks.json")
        ]
        pending = {h["key"]: {"trusted_hash": h["currentHash"]} for h in ours if h.get("trustStatus") != "trusted"}
        if pending:
            _codex_rpc([("config/batchWrite", {"edits": [{"keyPath": "hooks.state", "value": pending, "mergeStrategy": "upsert"}], "reloadUserConfig": True})])
        return f"trusted {len(ours)} hooks" if ours else "no factory hooks found by codex"
    except Exception as exc:  # trust is best-effort: wiring still works for the other agents
        return f"failed: {exc}"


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
                **({"workDir": args.work_dir} if args.work_dir else {}),
            },
        )

    _save_json(
        repo / ".factory" / "role.json",
        {"role": "concierge", "allowedRoot": str(repo), "mainRepoRoot": str(repo), "createdAt": _now()},
    )

    _wire_hooks(repo)

    if args.local_only:
        git_dir = Path(_run(["git", "rev-parse", "--git-common-dir"], cwd=repo).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = (repo / git_dir).resolve()
        _append_ignore_lines(git_dir / "info" / "exclude", [".factory/", "factory.json", ".agents/hooks.json", ".claude/settings.local.json", ".codex/hooks.json"])
    else:
        _append_ignore_lines(repo / ".gitignore", [".factory/", ".claude/settings.local.json", ".codex/hooks.json"])

    print(
        json.dumps(
            {
                "status": "initialized",
                "repo": str(repo),
                "config": str(cfg_path),
                "localOnly": bool(args.local_only),
                "codexTrust": _trust_codex_hooks(repo),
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
    _wire_hooks(wt_path)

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
        rec["specFirstLine"] = "urw  (the spec must start with this line, or the session is not treated as a worker)"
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
    _run(["git", "reset", "-q", "HEAD", "--", ".factory", ".agents/hooks.json", ".claude/settings.local.json", ".codex/hooks.json"], cwd=wt_path, check=False)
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


def _cleanup_active_work_dir(repo: Path, cfg: dict[str, Any], task_id: str) -> bool:
    """Remove `workDir/active/<task_id>` when a task is completed or discarded."""
    work_rel = cfg.get("workDir")
    if not work_rel or not task_id or "/" in task_id or "\\" in task_id or task_id in (".", ".."):
        return False
    work_dir = Path(os.path.realpath(os.path.join(str(repo), os.path.expanduser(str(work_rel)))))
    target = work_dir / "active" / task_id
    if target.is_dir():
        shutil.rmtree(target)
        return True
    return False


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
    work_cleaned = False
    if not args.keep_worktree:
        orca_bin = shutil.which("orca")
        if task.get("mode") == "orca" and orca_bin and task.get("orcaWorktreeId"):
            _run([orca_bin, "worktree", "rm", "--worktree", f"id:{task['orcaWorktreeId']}", "--force", "--json"], cwd=repo, check=False)
        else:
            _run(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo, check=False)
        _run(["git", "branch", "-d", task["branch"]], cwd=repo, check=False)
        cleaned = True
        work_cleaned = _cleanup_active_work_dir(repo, cfg, args.task)

    task["status"] = "merged"
    task["mergedInto"] = target
    task["cleanedUp"] = cleaned
    if work_cleaned:
        task["workCleanedUp"] = True
    task["mergedAt"] = _now()
    _save_json(_tasks_file(repo), tasks)
    print(json.dumps(task, ensure_ascii=False, indent=2))
    return 0


def cmd_close_task(args: argparse.Namespace) -> int:
    """Mark a task merged (e.g. after a GitHub PR merge) or discarded, and remove its `workDir/active/<task>/` folder."""
    repo = Path(args.repo).resolve()
    cfg = _load_json(repo / "factory.json", {})
    tasks = _load_json(_tasks_file(repo), {})
    task = tasks.get(args.task)
    if not task:
        raise SystemExit(f"Unknown task: {args.task}")

    work_cleaned = _cleanup_active_work_dir(repo, cfg, args.task)
    task["status"] = "discarded" if args.discard else "merged"
    if not args.discard:
        task["mergedInto"] = args.into or cfg.get("defaultBranch", "main")
        task["mergedAt"] = _now()
    if args.pr:
        task["pr"] = args.pr
    if args.merge_sha:
        task["mergeCommitSha"] = args.merge_sha
    task["cleanedUp"] = True
    if work_cleaned:
        task["workCleanedUp"] = True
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


def _resolve_git_orca_session_id(
    sessions: dict[str, Any], given_sid: Optional[str], dispatch_id: Optional[str], live: Optional[set[str]]
) -> Optional[str]:
    """Resolve a real `orcaSessionId` for a resident git session.

    `orca orchestration worker-start` returns a `structworker_*` handle rather than the chat tab's
    `orcaSessionId`. If the caller passed that handle (or omitted `--session-id`), look up the newest live
    `git` session that declared `urg` in `sessions.json` and is not already bound to another dispatch.
    """
    if live is None:
        return given_sid
    if given_sid and given_sid in live:
        return given_sid
    claimed_elsewhere: set[str] = set()
    for k, v in sessions.items():
        if not isinstance(v, dict) or v.get("role") != "git":
            continue
        did = v.get("dispatchId")
        if did and did != dispatch_id:
            claimed_elsewhere.add(str(v.get("orca") or v.get("orcaSessionId") or k).strip())
    candidates: list[tuple[str, str]] = []
    for k, v in sessions.items():
        if not isinstance(v, dict) or v.get("role") != "git":
            continue
        orca_id = str(v.get("orca") or v.get("orcaSessionId") or k).strip()
        if orca_id and orca_id in live and orca_id not in claimed_elsewhere:
            ts = str(v.get("declaredAt") or v.get("registeredAt") or "")
            candidates.append((ts, orca_id))
    if candidates:
        candidates.sort()
        return candidates[-1][1]
    return None


def cmd_register_session(args: argparse.Namespace) -> int:
    """Register an Orca session/pane ID in `.factory/sessions.json` (e.g. resident ROLE=git agent)."""
    repo = Path(args.repo).resolve()
    sfile = repo / ".factory" / "sessions.json"
    sessions = _load_json(sfile, {})
    live = _live_orca_sessions() if args.role == "git" else None
    orca_sid = _resolve_git_orca_session_id(sessions, args.session_id, args.dispatch_id, live) if args.role == "git" else args.session_id
    entry: dict[str, Any] = {
        "role": args.role,
        "dispatchId": args.dispatch_id,
        "sessionId": orca_sid or args.session_id,
        "paneKey": args.pane_key,
        "registeredAt": _now(),
    }
    if args.role == "git":
        if orca_sid and (live is None or orca_sid in live):
            entry["orcaSessionId"] = orca_sid
        if args.session_id and orca_sid and args.session_id != orca_sid:
            entry["terminalId"] = args.session_id
    for key in (args.session_id, orca_sid, args.pane_key):
        if key:
            prev = sessions.get(key)
            sessions[key] = {**(prev if isinstance(prev, dict) else {}), **entry}
    if args.role == "git":
        _save_json(repo / ".factory" / "git-agent.json", entry)
        orca_bin = shutil.which("orca") if os.environ.get("FACTORY_ORCA_LIVE") != "0" else None
        rename_target = entry.get("orcaSessionId") or args.session_id
        if orca_bin and rename_target:
            subprocess.run([orca_bin, "chat", "rename", "--session", rename_target, "--name", f"Git 常駐 {repo.name}", "--json"], capture_output=True, text=True, timeout=20)
    _save_json(sfile, sessions)
    print(json.dumps(entry, ensure_ascii=False, indent=2))
    return 0


def _live_orca_sessions() -> Optional[set[str]]:
    """Session IDs Orca currently lists, or None when Orca cannot be asked (then nothing is assumed closed)."""
    orca_bin = shutil.which("orca")
    if not orca_bin or os.environ.get("FACTORY_ORCA_LIVE") == "0":
        return None
    try:
        res = subprocess.run([orca_bin, "agent", "list", "--json"], capture_output=True, text=True, timeout=20)
        return {str(a.get("orcaSessionId")) for a in json.loads(res.stdout)["result"]["agents"]}
    except Exception:
        return None


def cmd_git_agent(args: argparse.Namespace) -> int:
    """Print registered resident Git/GitHub session info (or null + nextStep if not started yet)."""
    repo = Path(args.repo).resolve()
    info = _load_json(repo / ".factory" / "git-agent.json", None)
    gone = None
    live = _live_orca_sessions()
    if info and live is not None:
        sid = info.get("orcaSessionId") or info.get("sessionId")
        if sid not in live:
            # The recorded session's tab was closed: report none so the concierge starts a fresh one.
            gone, info = info, None
    out: dict[str, Any] = {"repo": str(repo), "gitAgent": info, **({"closed": gone} if gone else {})}
    tmp_dir = f"/tmp/factory/{repo.name}"
    if info and info.get("dispatchId"):
        out["sendExample"] = f'orca orchestration send --to dispatch:{info["dispatchId"]} --subject "<subject>" --body-file "{tmp_dir}/<request>.md"'
    else:
        q = pick_worker_profile()
        spec_path = f"{tmp_dir}/git-resident.md"
        out["nextStep"] = [
            f'mkdir -p "{tmp_dir}" && printf "urg\\n" > "{spec_path}"',
            f'orca orchestration worker-start --environment local --worktree current --keep-open {q["flags"]} --task-title "Git 常駐 {repo.name}" --spec-file "{spec_path}"',
            f'/Users/skbox/orca/software-factory/bin/factory-git register-session --repo "{repo}" --role git --dispatch-id <dispatchId>',
        ]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_delete_branch(args: argparse.Namespace) -> int:
    """Delete a local branch only when nothing would be lost, and say what would be lost otherwise.

    `git branch -d` refuses branches whose PR was squash-merged, and agents are not allowed to force-delete.
    A branch is safe to drop when its tip commit still lives on another branch or remote, or when merging it
    into the default branch would change nothing. Anything else is unmerged work: a person decides (`--discard`).
    """
    repo = Path(args.repo).resolve()
    cfg = _load_json(repo / "factory.json", {})
    base = args.base or cfg.get("defaultBranch") or "main"
    branch = args.branch
    git = lambda *a: _run(["git", *a], cwd=repo, check=False)

    if git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        raise SystemExit(f"No such local branch: {branch}")
    if branch == base or branch in set(cfg.get("protectedBranches") or []):
        raise SystemExit(f"Refusing to delete `{branch}`: it is the base or a protected branch.")
    if f"branch refs/heads/{branch}\n" in git("worktree", "list", "--porcelain").stdout + "\n":
        raise SystemExit(f"Refusing to delete `{branch}`: it is checked out in a worktree.")

    kept_by = [r for r in git("for-each-ref", "--contains", branch, "--format=%(refname:short)").stdout.split() if r not in (branch, "origin")]
    merged = git("merge-tree", "--write-tree", base, branch)
    no_op = merged.returncode == 0 and merged.stdout.split()[:1] == [git("rev-parse", f"{base}^{{tree}}").stdout.strip()]
    reason = f"its commits are still on {kept_by[0]}" if kept_by else (f"merging it into {base} changes nothing" if no_op else None)

    lost: dict[str, Any] = {}
    if not reason:
        fork = git("merge-base", base, branch).stdout.strip()
        changed = git("diff", "--name-only", fork, branch).stdout.split("\n")
        lost = {
            "commitsNotIn": base,
            "commits": git("log", "--format=%h %ad %s", "--date=short", f"{base}..{branch}").stdout.strip().split("\n"),
            "filesThatDifferFromBase": [f for f in changed if f and git("diff", "--quiet", base, branch, "--", f).returncode != 0],
        }
        if not args.discard:
            print(json.dumps({"deleted": False, "branch": branch, "wouldLose": lost, "next": "This is unmerged work. Delete it only when the user says to discard it: rerun with --discard."}, ensure_ascii=False, indent=2))
            return 1

    res = git("branch", "-D", branch)
    if res.returncode != 0:
        raise SystemExit(f"git could not delete `{branch}`: {res.stderr.strip()}")
    print(json.dumps({"deleted": True, "branch": branch, "because": reason or "discarded on request", **({"discarded": lost} if lost else {})}, ensure_ascii=False, indent=2))
    return 0


def cmd_close_session(args: argparse.Namespace) -> int:
    """Close the tab of a session this caller started with `worker-start` (a discussion seat, a kept-open side).

    Orca only closes a worker whose Dispatch is still open. One that already reported is settled, so it is
    given an empty follow-up first and that follow-up is stopped. Only the session that started it can do this.
    """
    orca_bin = shutil.which("orca")
    if not orca_bin:
        raise SystemExit("`orca` CLI not found on PATH.")

    def stop(dispatch: str) -> dict[str, Any]:
        res = subprocess.run([orca_bin, "orchestration", "worker-stop", "--dispatch", dispatch, "--json"], capture_output=True, text=True, timeout=30)
        try:
            return json.loads(res.stdout).get("result", {})
        except json.JSONDecodeError:
            raise SystemExit(f"worker-stop failed: {(res.stderr or res.stdout).strip()[:300]}")

    out = stop(args.dispatch)
    if out.get("alreadySettled"):
        res = subprocess.run(
            [orca_bin, "orchestration", "send", "--to", f"dispatch:{args.dispatch}", "--subject", "close", "--body", "このあとすぐ閉じます。何もせずに待ってください。報告は不要です。", "--json"],
            capture_output=True, text=True, timeout=30,
        )
        try:
            follow_up = json.loads(res.stdout)["result"]["dispatchId"]
        except (json.JSONDecodeError, KeyError):
            raise SystemExit(f"Could not reopen the session to close it: {(res.stderr or res.stdout).strip()[:300]}")
        out = stop(follow_up)
    print(json.dumps({"closed": out.get("processAction") == "closed_agent_terminal", "detail": out}, ensure_ascii=False, indent=2))
    return 0


def _handoff_info(path: Path) -> Optional[dict[str, Any]]:
    """Where the handoff note is, and whether it can be trusted: an old or bloated note misleads the next concierge."""
    if not path.is_file():
        return None
    age_h = (dt.datetime.now().timestamp() - path.stat().st_mtime) / 3600
    lines = len(path.read_text(encoding="utf-8", errors="ignore").splitlines())
    warnings = []
    if age_h > 3:
        warnings.append(f"written {age_h:.0f} hours ago: check the current state yourself before relying on it")
    if lines > 60:
        warnings.append(f"{lines} lines: it should be one screen of current state, rewrite it once you have taken over")
    return {"path": str(path), "ageHours": round(age_h, 1), "lines": lines, "warnings": warnings}


def cmd_takeover(args: argparse.Namespace) -> int:
    """Run by a new concierge right after `urc`: retire the previous concierge and its resident Git session.

    A resident Git session belongs to the concierge that started it, so it does not survive a concierge
    change; the new concierge starts its own. Retired sessions are dropped from the role records and their
    tabs are renamed so the user can tell which tab is the live concierge.
    """
    repo = Path(args.repo).resolve()
    me = (args.session_id or os.environ.get("ORCA_AGENT_SESSION_ID", "")).strip()
    if not me:
        raise SystemExit("Cannot tell which session is taking over: pass --session-id or run inside an Orca session.")
    sessions_path = repo / ".factory" / "sessions.json"
    sessions = _load_dict(sessions_path)
    role_of = lambda v: v.get("role") if isinstance(v, dict) else v
    if role_of(sessions.get(me)) != "concierge":
        raise SystemExit("This session has not declared itself the concierge. Send `urc` on a line of its own first.")

    # The resident Git session is retired with its concierge: Orca only lets the session that started a
    # worker give it tracked work (completion and "stopped without reporting" notices go to the starter).
    mine = lambda k, v: k == me or (isinstance(v, dict) and v.get("orca") == me)  # one session is recorded under several IDs
    retired = {k: role_of(v) for k, v in sessions.items() if not mine(k, v) and role_of(v) in ("concierge", "git")}
    for k in retired:
        sessions.pop(k)
    _save_json(sessions_path, sessions)
    (repo / ".factory" / "git-agent.json").unlink(missing_ok=True)

    orca_bin = shutil.which("orca") if os.environ.get("FACTORY_ORCA_LIVE") != "0" else None
    if orca_bin:
        # Neither tab can be closed from here (only the session that started one can), so both are renamed.
        labels = {"concierge": "旧窓口", "git": "旧 Git 常駐"}
        for sid, role in retired.items():
            subprocess.run([orca_bin, "chat", "rename", "--session", sid, "--name", f"【終了】閉じてよい（{labels[role]}）", "--json"], capture_output=True, text=True, timeout=20)
        subprocess.run([orca_bin, "chat", "rename", "--session", me, "--name", f"★窓口 {repo.name}", "--json"], capture_output=True, text=True, timeout=20)

    tasks = _load_json(_tasks_file(repo), {})
    cfg = _load_json(repo / "factory.json", {})
    work_dir = (repo / str(cfg["workDir"])) if cfg.get("workDir") else (repo / ".factory")
    print(
        json.dumps(
            {
                "concierge": me,
                "retired": retired,
                "tabsForUserToClose": list(retired),
                # repos that moved their documents out of `.factory/` may still have the last note there
                "handoff": _handoff_info(work_dir / "handoff.md") or _handoff_info(repo / ".factory" / "handoff.md"),
                # Workers started by the previous concierge report to it, not to this session.
                "unfinishedTasks": {k: v.get("status") for k, v in tasks.items() if v.get("status") not in ("merged", "discarded")},
                "nextSteps": [
                    "Tell the user in 1 line which tabs in `tabsForUserToClose` can be closed.",
                    "Read `handoff` (if `warnings` is non-empty, verify live state and rewrite `handoff.md` with only 4 items: waiting on user, active tasks & next step, unreflected decisions, cleanup needed).",
                    "If `unfinishedTasks` is non-empty, check live worker state via `orca agent list --json` and `orca agent read <id>` (their notifications went to the old concierge).",
                    "Start a fresh resident Git session when needed by running `factory-git git-agent --repo <repo>` and following `nextStep`.",
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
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
    p_init.add_argument("--work-dir", help="Folder for work documents (specs, research, reviews), relative to the repo or absolute. Default: .factory/")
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

    p_ct = sub.add_parser("close-task", help="Mark a PR-merged or discarded task closed and delete its workDir/active/<task> folder")
    p_ct.add_argument("--repo", required=True)
    p_ct.add_argument("--task", required=True)
    p_ct.add_argument("--into", default=None)
    p_ct.add_argument("--pr", default=None)
    p_ct.add_argument("--merge-sha", default=None)
    p_ct.add_argument("--discard", action="store_true")
    p_ct.set_defaults(func=cmd_close_task)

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

    p_del = sub.add_parser("delete-branch", help="Delete a local branch only when nothing would be lost")
    p_del.add_argument("--repo", required=True)
    p_del.add_argument("--branch", required=True)
    p_del.add_argument("--base", default=None, help="Branch to compare against (default: factory.json defaultBranch)")
    p_del.add_argument("--discard", action="store_true", help="Delete even though unmerged work would be lost (only on the user's say-so)")
    p_del.set_defaults(func=cmd_delete_branch)

    p_close = sub.add_parser("close-session", help="Close the tab of a session you started with worker-start")
    p_close.add_argument("--dispatch", required=True)
    p_close.set_defaults(func=cmd_close_session)

    p_take = sub.add_parser("takeover", help="New concierge: retire the previous concierge and its resident Git session")
    p_take.add_argument("--repo", required=True)
    p_take.add_argument("--session-id", default=None)
    p_take.set_defaults(func=cmd_takeover)

    p_ga = sub.add_parser("git-agent", help="Show the registered resident Git/GitHub session for this repo")
    p_ga.add_argument("--repo", required=True)
    p_ga.set_defaults(func=cmd_git_agent)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
