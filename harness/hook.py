#!/usr/bin/env python3
"""Minimal Deterministic Hook Gate for Software Factory.

4 roles (3 permission shapes):
- concierge / side : read & `.factory/` notes/specs/handoff only; no source edit, no git write
- worker           : edit inside assigned worktree only; no `.factory/` tamper, no git write; Stop checks enforced
- git              : exclusive git/gh write & worktree lifecycle; destructive commands still blocked
- unassigned       : non-factory sessions pass through untouched
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "edit",
    "write",
    "multiedit",
    "notebookedit",
}
SHELL_TOOLS = {"run_command", "bash", "shell", "exec"}
HIDDEN_SUBAGENT_TOOLS = {"invoke_subagent", "run_workflow", "swarm", "task", "agent"}

GIT_READONLY = {"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "blame", "grep", "describe", "check-ignore"}
GIT_BRANCH_READONLY_FLAGS = {"-a", "--all", "-r", "--remotes", "-l", "--list", "-v", "-vv", "--show-current", "--contains", "--merged", "--no-merged"}
GH_READONLY = {"status", "auth status", "pr view", "pr list", "pr diff", "pr checks", "issue view", "issue list", "repo view"}
ORCA_SPAWN_SUBCMDS = {"worktree", "agent", "orchestration"}
ORCA_ORCH_REPORT_SUBCMDS = {"send", "ask", "reply", "worker-done", "inbox", "check", "worker-show", "worker-list", "task-list"}

PROTECTED_PATHS = (".factory/role.json", ".factory/config.json", ".agents/hooks.json")

DANGEROUS_PATTERNS = (
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\b\s+(?:/(?:\s|$|\*)|~(?:/|\s|$)|\$HOME(?:/|\s|$)|/\*)",
    r"\bgit\s+push\b.*(--force|-f\b|--force-with-lease)",
    r"\bgit\s+reset\s+--hard\b",
    r"\bgit\s+clean\s+-[a-zA-Z]*f[a-zA-Z]*d\b",
    r"\bgit\s+branch\s+-D\b",
)

ROLES: dict[str, dict[str, Any]] = {
    "concierge": {"factory_only_write": True, "git_write": False, "orca_spawn": True, "allow_hidden_subagent": False, "worktree_bound": False, "stop_gate": False, "monitor_ctx": True},
    "side": {"factory_only_write": True, "git_write": False, "orca_spawn": False, "allow_hidden_subagent": False, "worktree_bound": False, "stop_gate": False, "monitor_ctx": True},
    "git": {"factory_only_write": True, "git_write": True, "orca_spawn": True, "allow_hidden_subagent": False, "worktree_bound": False, "stop_gate": False, "monitor_ctx": True},
    "worker": {"factory_only_write": False, "git_write": False, "orca_spawn": False, "allow_hidden_subagent": False, "worktree_bound": True, "stop_gate": True, "monitor_ctx": True},
    "unassigned": {"factory_only_write": False, "git_write": True, "orca_spawn": True, "allow_hidden_subagent": True, "worktree_bound": False, "stop_gate": False, "monitor_ctx": False},
}

CHAIN_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")
SUBSHELL_RE = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")
REDIRECT_RE = re.compile(r"(?:^|\s)(?:[0-9]*)(>>?)\s*([^\s;&|=<>]+)")

CTX_WARN_BYTES, CTX_HANDOFF_BYTES = 600_000, 1_000_000
CTX_WARN_LINES, CTX_HANDOFF_LINES = 400, 650
CTX_COOLDOWN_DELTA_BYTES = 250_000
MAX_STOP_RETRIES = 2


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _load_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None
    return None


def _is_within(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([os.path.realpath(child), os.path.realpath(parent)]) == os.path.realpath(parent)
    except ValueError:
        return False


def _find_upward(start: str, rel: str) -> Optional[Path]:
    if not start:
        return None
    cur = Path(os.path.realpath(start))
    if cur.is_file():
        cur = cur.parent
    for d in (cur, *cur.parents):
        p = d / rel
        if p.exists():
            return p
    return None


def normalize_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Accept both Antigravity camelCase and Claude Code snake_case payloads."""
    if "toolCall" in raw:
        return raw
    out = dict(raw)
    if "hook_event_name" in raw and "hookEventName" not in out:
        out["hookEventName"] = raw["hook_event_name"]
    if "transcript_path" in raw and "transcriptPath" not in out:
        out["transcriptPath"] = raw["transcript_path"]
    if "tool_name" in raw:
        out["toolCall"] = {"name": raw.get("tool_name", ""), "args": raw.get("tool_input") or {}}
    return out


# A session says what it is with a short token on a line of its own in a prompt ("you are concierge" -> urc).
ROLE_TOKENS = {"urc": "concierge", "urs": "side", "urw": "worker", "urg": "git"}
ROLE_TOKEN_RE = re.compile(r"^[ \t>*`-]*/?(" + "|".join(ROLE_TOKENS) + r")[ \t`*]*$", re.I | re.M)  # typed bare or as a /command


def _session_keys(payload: dict[str, Any]) -> list[str]:
    keys = (
        os.environ.get("ORCA_AGENT_SESSION_ID", "").strip(),
        os.environ.get("ORCA_PANE_KEY", "").strip(),
        str(payload.get("conversationId") or "").strip(),
        str(payload.get("session_id") or "").strip(),
    )
    return [k for k in keys if k]


def _agent_scratch_dirs(payload: dict[str, Any]) -> list[str]:
    """Each agent's own scratch area: Antigravity's conversation artifact dir, Claude Code's per-user temp root."""
    dirs = [os.path.realpath(payload["artifactDirectoryPath"])] if payload.get("artifactDirectoryPath") else []
    if hasattr(os, "getuid"):
        dirs.append(os.path.realpath(f"/tmp/claude-{os.getuid()}"))
    return dirs


def resolve_context(payload: dict[str, Any]) -> dict[str, Any]:
    cwd = payload.get("cwd") or ""
    ws = payload.get("workspacePaths") or []
    probe = next((p for p in (cwd, *ws) if p), "")

    fdir = _find_upward(probe, ".factory")
    factory_root = str(fdir.parent) if fdir else None
    marker = _load_json(fdir / "role.json") if fdir else None
    sessions = _load_json(fdir / "sessions.json") if fdir else None

    cfg_file = _find_upward(probe, "factory.json") or (_find_upward(probe, ".factory/config.json") if probe else None)
    cfg = _load_json(cfg_file) if cfg_file else None

    session_role = None
    if isinstance(sessions, dict):
        for sid in _session_keys(payload):
            if sid in sessions:
                entry = sessions[sid]
                r = entry.get("role") if isinstance(entry, dict) else entry
                if isinstance(r, str) and r.lower() in ROLES:
                    session_role = r.lower()
                    break

    env_role = os.environ.get("FACTORY_ROLE", "").strip().lower()
    if env_role in ROLES:
        role = env_role
    elif session_role in ROLES:
        role = session_role
    elif marker and str(marker.get("role", "")).lower() in ROLES:
        role = str(marker["role"]).lower()
        if role == "concierge":
            # The main checkout hosts many kinds of sessions. One is the concierge only when it says so (`urc`);
            # an undeclared session there is plain work with no role restrictions.
            role = "unassigned"
    else:
        role = "unassigned"

    allowed_root = (
        os.environ.get("FACTORY_ALLOWED_ROOT")
        or (marker.get("allowedRoot") if marker else None)
        or factory_root
    )
    main_repo = (marker.get("mainRepoRoot") if marker else None) or factory_root
    checks = list((marker or {}).get("checks") or (cfg or {}).get("checks") or [])
    protected_branches = list((cfg or {}).get("protectedBranches") or [])
    mode = str((cfg or {}).get("mode", "enforce")).lower()
    if mode not in ("audit", "enforce"):
        mode = "enforce"

    # Where work documents (specs, research, reviews, drafts, handoff) go. `workDir` in factory.json is
    # relative to the main repo (or absolute); without it, documents stay in `.factory/` as before.
    work_rel = (cfg or {}).get("workDir")
    if work_rel and main_repo:
        work_dir: Optional[str] = os.path.realpath(os.path.join(main_repo, os.path.expanduser(str(work_rel))))
    else:
        work_dir = os.path.join(factory_root, ".factory") if factory_root else None

    return {
        "sessions_file": str(fdir / "sessions.json") if fdir else None,
        "work_dir": work_dir,
        "work_dir_configured": bool(work_rel),
        "enabled": bool(cfg_file or role != "unassigned"),
        "role": role,
        "mode": mode,
        "allowed_root": os.path.realpath(allowed_root) if allowed_root else None,
        "scratch_dirs": _agent_scratch_dirs(payload),
        "factory_root": factory_root,
        "main_repo": main_repo,
        "checks": checks,
        "protected_branches": protected_branches,
        "cwd": cwd,
    }


def _target_paths(args: dict[str, Any]) -> list[str]:
    return [
        str(args[k]).strip()
        for k in ("Path", "path", "TargetFile", "file_path", "filePath", "AbsolutePath")
        if isinstance(args.get(k), str) and args[k].strip()
    ]


def _check_write_path(raw_path: str, ctx: dict[str, Any]) -> Optional[tuple[str, str]]:
    role = ctx["role"]
    spec = ROLES[role]
    resolved = os.path.realpath(raw_path if os.path.isabs(raw_path) else os.path.join(ctx["cwd"] or os.getcwd(), raw_path))

    if role not in ("git", "unassigned"):
        norm = resolved.replace("\\", "/")
        for prot in PROTECTED_PATHS:
            if norm.endswith("/" + prot):
                return ("RBAC", f"[RBAC:{role}] Protected harness file cannot be modified: {prot}. Alternative: leave harness files untouched.")

    # Every agent may write to its own scratch area (same allowance for all agents)
    if any(_is_within(resolved, d) for d in ctx.get("scratch_dirs") or []):
        return None

    # Every role may write work documents into the configured work folder
    if ctx.get("work_dir_configured") and _is_within(resolved, ctx["work_dir"]):
        return None

    if spec["worktree_bound"] and ctx["allowed_root"]:
        if not _is_within(resolved, ctx["allowed_root"]):
            return ("RBAC", f"[RBAC:{role}] Path outside assigned worktree: {resolved}. Alternative: edit only files under {ctx['allowed_root']}.")

    if spec["factory_only_write"] and ctx["factory_root"]:
        if not _is_within(resolved, os.path.join(ctx["factory_root"], ".factory")):
            alt = (
                "Write specs/notes under `.factory/` and delegate coding to a worker via `factory-git start`."
                if role == "concierge"
                else "Write notes/specs only under `.factory/`."
            )
            return ("RBAC", f"[RBAC:{role}] Source code editing is prohibited for `{role}` ({resolved}). Alternative: {alt}")

    return None


PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", re.M)


def _check_patch_paths(text: str, ctx: dict[str, Any]) -> Optional[tuple[str, str]]:
    """Codex edits files through `apply_patch`; the target paths are inside the patch text."""
    if "*** Begin Patch" not in text:
        return None
    for path in PATCH_PATH_RE.findall(text):
        err = _check_write_path(path, ctx)
        if err:
            return err
    return None


def _split_unquoted_chains(cmd: str) -> list[str]:
    """Split shell command on &&, ||, ;, |, newline only when outside quotes."""
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if cmd[i : i + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 2
                continue
            if ch in (";", "|", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        parts.append(seg)
    return parts


def _strip_quoted_literals(seg: str) -> str:
    """Replace quoted literal contents with spaces so `>=2` or `a -> b` inside strings aren't parsed as redirections."""
    out: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in seg:
        if escaped:
            out.append(" " if (in_single or in_double) else ch)
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            out.append(" " if in_double else ch)
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(" ")
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out.append(" ")
            continue
        out.append(" " if (in_single or in_double) else ch)
    return "".join(out)


def _command_segments(cmd: str) -> list[str]:
    out: list[str] = []
    queue = [cmd]
    while queue:
        cur = queue.pop(0)
        for m in SUBSHELL_RE.finditer(cur):
            inner = m.group(1) or m.group(2)
            if inner:
                queue.append(inner)
        for seg in _split_unquoted_chains(cur):
            if seg:
                out.append(seg)
    return out


def _tokens(seg: str) -> list[str]:
    try:
        toks = shlex.split(seg)
    except ValueError:
        toks = seg.split()
    i = 0
    while i < len(toks):
        t = toks[i]
        if ("=" in t and not t.startswith("-") and t.split("=", 1)[0].isidentifier()) or t in ("env", "command", "nohup", "time"):
            i += 1
            continue
        break
    return toks[i:]


def _git_subcmd_and_rest(toks: list[str]) -> tuple[Optional[str], list[str]]:
    i = 1
    with_val = {"-C", "-c", "--git-dir", "--work-tree"}
    while i < len(toks):
        if toks[i] in with_val:
            i += 2
            continue
        if toks[i].startswith("-"):
            i += 1
            continue
        return toks[i], toks[i + 1 :]
    return None, []


def _is_git_readonly(sub: Optional[str], rest: list[str]) -> bool:
    if not sub:
        return True
    if sub in GIT_READONLY:
        return True
    if sub == "worktree" and rest and rest[0] == "list":
        return True
    if sub == "branch":
        return all(t in GIT_BRANCH_READONLY_FLAGS for t in rest)
    return False


def _check_shell(cmd: str, ctx: dict[str, Any]) -> Optional[tuple[str, str]]:
    role = ctx["role"]
    spec = ROLES[role]

    for pat in DANGEROUS_PATTERNS:
        if re.search(pat, cmd):
            return ("SAFETY", f"[SAFETY:{role}] Destructive command blocked. Alternative: use a non-destructive command or ask the user explicitly.")

    for seg in _command_segments(cmd):
        toks = _tokens(seg)
        if not toks:
            continue
        exe = os.path.basename(toks[0])

        if exe == "git":
            sub, rest = _git_subcmd_and_rest(toks)
            if sub == "push" and ctx.get("protected_branches"):
                for pb in ctx["protected_branches"]:
                    if any(t == pb or t.endswith(f":{pb}") for t in toks[2:]):
                        return (
                            "SAFETY",
                            f"[SAFETY:{role}] Direct push to protected branch `{pb}` is blocked. "
                            "Alternative: push to a feature branch and open a PR after explicit approval.",
                        )
            if not _is_git_readonly(sub, rest) and not spec["git_write"]:
                return (
                    "GIT-GATE",
                    f"[GIT-GATE:{role}] `git {sub}` is restricted to the resident Git/GitHub session (ROLE=git). "
                    "Alternative: use read-only git (`git status`, `git diff`, `git log`, `git worktree list`, `git branch --show-current`) or delegate write operations to the resident Git session via `orca orchestration send` (never ask the human to copy-paste commands).",
                )

        if exe == "gh":
            s1 = toks[1] if len(toks) > 1 else ""
            pair = f"{s1} {toks[2]}".strip() if len(toks) > 2 else s1
            if s1 not in GH_READONLY and pair not in GH_READONLY and not spec["git_write"]:
                return (
                    "GIT-GATE",
                    f"[GIT-GATE:{role}] `gh {pair}` is restricted to the resident Git/GitHub session (ROLE=git). "
                    "Alternative: delegate `gh issue` / `gh pr` write operations to the resident Git session via `orca orchestration send` (never dump raw commands for the user to run manually).",
                )

        if exe in ("orca", "orca-dev"):
            sub = toks[1] if len(toks) > 1 else ""
            sub2 = toks[2] if len(toks) > 2 else ""
            is_report = sub == "orchestration" and sub2 in ORCA_ORCH_REPORT_SUBCMDS
            if sub in ORCA_SPAWN_SUBCMDS and not is_report and not spec["orca_spawn"]:
                cmd_label = f"orca {sub} {sub2}".strip()
                return (
                    "RBAC",
                    f"[RBAC:{role}] `{cmd_label}` is prohibited for `{role}`. "
                    "Alternative: use `orca orchestration send` / `ask` / `reply` to report back to the concierge.",
                )

        for m in REDIRECT_RE.finditer(_strip_quoted_literals(seg)):
            target = m.group(2).strip("'\"")
            if target in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "&1", "&2") or target.startswith("/dev/fd/") or target.endswith(":"):
                continue
            err = _check_write_path(target, ctx)
            if err:
                return err[0], f"{err[1]} (shell redirection)"

    return None


def _record_audit(ctx: dict[str, Any], event: str, code: str, decision: str, reason: str) -> None:
    base = ctx["main_repo"] or ctx["factory_root"]
    if not base:
        return
    p = Path(base) / ".factory" / "audit.jsonl"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _now(), "event": event, "mode": ctx["mode"], "role": ctx["role"], "code": code, "decision": decision, "reason": reason}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def handle_pre_tool_use(payload: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    tc = payload.get("toolCall") or {}
    name = str(tc.get("name", "")).lower()
    args = tc.get("args") or {}

    err: Optional[tuple[str, str]] = None
    if name in HIDDEN_SUBAGENT_TOOLS and not ROLES[ctx["role"]]["allow_hidden_subagent"]:
        alt = (
            "Spawn a visible Orca session instead: "
            "`orca orchestration worker-start --environment local --worktree current --agent <agent> --spec \"...\"` "
            "(add `--keep-open` only when the user explicitly asks to keep the tab open; use `factory-git start --mode orca` for implementation worktrees)."
            if ctx["role"] == "concierge"
            else "Do not spawn hidden subagents; finish your scoped task and report back to the concierge."
        )
        err = ("VISIBILITY", f"[VISIBILITY:{ctx['role']}] Hidden subagent tool `{name}` is disabled so all delegated sessions stay visible in Orca. Alternative: {alt}")
    elif name in WRITE_TOOLS:
        for p in _target_paths(args):
            err = _check_write_path(p, ctx)
            if err:
                break
    elif name == "apply_patch":
        err = _check_patch_paths(str(args.get("command") or ""), ctx)
    elif name in SHELL_TOOLS:
        cmd = args.get("CommandLine") or args.get("command") or ""
        if isinstance(cmd, str) and cmd.strip():
            err = _check_patch_paths(cmd, ctx) or _check_shell(cmd, ctx)

    if not err:
        return {"decision": "allow"}

    code, reason = err
    decision = "deny" if (ctx["mode"] == "enforce" or code == "SAFETY") else "allow"
    _record_audit(ctx, "PreToolUse", code, decision, reason)
    return {"decision": "deny", "reason": reason} if decision == "deny" else {"decision": "allow"}


def handle_post_tool_use(payload: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    tc = payload.get("toolCall") or {}
    name = str(tc.get("name", "")).lower()
    args = tc.get("args") or {}
    if name not in WRITE_TOOLS or not ctx["factory_root"]:
        return {}

    findings: list[str] = []
    for raw_p in _target_paths(args):
        p = Path(raw_p if os.path.isabs(raw_p) else os.path.join(ctx["cwd"] or os.getcwd(), raw_p))
        if not p.is_file():
            continue
        if p.suffix == ".py":
            res = subprocess.run([sys.executable, "-m", "py_compile", str(p)], capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=8)
            if res.returncode != 0:
                findings.append(f"Syntax error in {p.name}: {(res.stderr or res.stdout).strip()}")
        elif p.suffix == ".json":
            try:
                json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                findings.append(f"Invalid JSON in {p.name}: {exc}")

    lint_file = Path(ctx["factory_root"]) / ".factory" / f"pending-lint-{ctx['role']}.json"
    if findings:
        lint_file.parent.mkdir(parents=True, exist_ok=True)
        lint_file.write_text(json.dumps({"findings": findings}, ensure_ascii=False), encoding="utf-8")
    elif lint_file.exists():
        lint_file.unlink()
    return {}


def handle_pre_invocation(payload: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    inject: list[dict[str, Any]] = []

    if ctx["factory_root"]:
        lint_file = Path(ctx["factory_root"]) / ".factory" / f"pending-lint-{ctx['role']}.json"
        data = _load_json(lint_file)
        if data and data.get("findings"):
            inject.append({"systemMessage": {"systemMessage": "[HARNESS-LINT] Fix before proceeding:\n- " + "\n- ".join(data["findings"])}})
            lint_file.unlink(missing_ok=True)

    if ROLES[ctx["role"]]["monitor_ctx"]:
        tp = payload.get("transcriptPath") or ""
        if tp and os.path.isfile(tp):
            size = os.path.getsize(tp)
            try:
                with open(tp, "r", encoding="utf-8", errors="ignore") as f:
                    lines = sum(1 for _ in f)
            except OSError:
                lines = 0

            level = ""
            if size >= CTX_HANDOFF_BYTES or lines >= CTX_HANDOFF_LINES:
                level = "handoff"
            elif size >= CTX_WARN_BYTES or lines >= CTX_WARN_LINES:
                level = "warn"

            if level:
                state_path = Path(ctx["factory_root"]) / ".factory" / f"ctx-guard-{ctx['role']}.json" if ctx["factory_root"] else None
                prev = _load_json(state_path) if state_path else None
                suppress = (
                    isinstance(prev, dict)
                    and prev.get("transcript") == tp
                    and prev.get("level") == level
                    and size >= int(prev.get("bytes", 0))
                    and (size - int(prev.get("bytes", 0))) < CTX_COOLDOWN_DELTA_BYTES
                )
                if not suppress:
                    if level == "handoff":
                        msg = f"[CONTEXT-GUARD:{ctx['role']}] Context threshold exceeded ({size:,}B / {lines} steps). Write current state to `.factory/handoff.md` and run `/compact` or hand off to a fresh session."
                    else:
                        msg = f"[CONTEXT-GUARD:{ctx['role']}] Context growing ({size:,}B / {lines} steps). Offload side tasks and keep `.factory/handoff.md` ready."
                    inject.append({"systemMessage": {"systemMessage": msg}})
                    if state_path:
                        try:
                            state_path.parent.mkdir(parents=True, exist_ok=True)
                            state_path.write_text(json.dumps({"transcript": tp, "level": level, "bytes": size}), encoding="utf-8")
                        except OSError:
                            pass

    return {"injectSteps": inject} if inject else {}


def _first_prompts(payload: dict[str, Any]) -> str:
    """The prompt text to scan for a role token: Claude/Codex pass it; Antigravity keeps it in the transcript."""
    if payload.get("prompt"):
        return str(payload["prompt"])
    tp = str(payload.get("transcriptPath") or "")
    full = tp.replace("transcript.jsonl", "transcript_full.jsonl")
    for path in (full, tp):
        if path and os.path.isfile(path):
            out = []
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if '"USER_INPUT"' in line:
                            try:
                                out.append(str(json.loads(line).get("content") or ""))
                            except json.JSONDecodeError:
                                pass
            except OSError:
                pass
            return "\n".join(out)
    return ""


def handle_role_declaration(payload: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    """Register this session's role when a prompt carries a role token, and return the guide to inject."""
    if not ctx.get("sessions_file"):
        return []
    keys = _session_keys(payload)
    if not keys:
        return []
    if not payload.get("prompt") and ctx["role"] != "unassigned":
        return []  # Antigravity: the transcript is only scanned until the session has a role
    found = ROLE_TOKEN_RE.findall(_first_prompts(payload))
    if not found:
        return []
    role = ROLE_TOKENS[found[-1].lower()]
    path = Path(ctx["sessions_file"])
    sessions = _load_json(path) or {}
    current = sessions.get(keys[0])
    if (current.get("role") if isinstance(current, dict) else current) == role:
        return []
    for k in keys:
        sessions[k] = {**(sessions[k] if isinstance(sessions.get(k), dict) else {}), "role": role, "declaredAt": _now()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sessions, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return []
    guide = handle_session_start({**ctx, "role": role}).get("injectSteps", [])
    return [f"このセッションの役割は `{role}` として登録された。"] + [g["systemMessage"]["systemMessage"] for g in guide]


def handle_stop(payload: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    if not ROLES[ctx["role"]]["stop_gate"] or not ctx["checks"]:
        return {"decision": ""}

    exec_num = MAX_STOP_RETRIES if payload.get("stop_hook_active") else int(payload.get("executionNum") or 0)
    if exec_num >= MAX_STOP_RETRIES:
        return {"decision": ""}

    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    run_cwd = ctx["allowed_root"] or ctx["cwd"] or None
    failures: list[str] = []
    for cmd in ctx["checks"]:
        res = subprocess.run(cmd, shell=True, cwd=run_cwd, env=run_env, capture_output=True, text=True, timeout=110)
        if res.returncode != 0:
            failures.append(f"`{cmd}` failed (exit {res.returncode}):\n{((res.stderr or '') + '\n' + (res.stdout or '')).strip()[-800:]}")

    if not failures:
        return {"decision": ""}
    if ctx["mode"] == "audit":
        _record_audit(ctx, "Stop", "STOP-GATE", "allow", "\n".join(failures))
        return {"decision": ""}
    return {
        "decision": "continue",
        "reason": f"[STOP-GATE:{ctx['role']}] Checks failed ({exec_num + 1}/{MAX_STOP_RETRIES}):\n\n" + "\n\n".join(failures),
    }


def handle_session_start(ctx: dict[str, Any]) -> dict[str, Any]:
    """Inject shared role guide (`software-factory/roles/<role>.md`) + local repo guide (`.factory/<role>-guide.md`)."""
    parts: list[str] = []
    shared_guide = Path(__file__).resolve().parent.parent / "roles" / f"{ctx['role']}.md"
    if shared_guide.is_file():
        try:
            txt = shared_guide.read_text(encoding="utf-8").strip()
            if txt:
                parts.append(txt)
        except OSError:
            pass
    if ctx["factory_root"]:
        fdir = Path(ctx["factory_root"]) / ".factory"
        for fname in (f"{ctx['role']}-guide.md", "role-guide.md"):
            p = fdir / fname
            if p.is_file():
                try:
                    txt = p.read_text(encoding="utf-8").strip()
                    if txt:
                        parts.append(txt)
                        break
                except OSError:
                    pass
    if not parts:
        return {}
    if ctx.get("work_dir"):
        note = f"作業フォルダ（spec・調査・レビュー・下書き・引き継ぎの置き場）：`{ctx['work_dir']}`"
        if ctx.get("work_dir_configured"):
            note += "\n`.factory/` は工場の状態ファイル専用で、書類は置かない。"
        parts.append(note)
    return {"injectSteps": [{"systemMessage": {"systemMessage": "\n\n---\n\n".join(parts)}}]}


def dispatch(raw: dict[str, Any], event_override: Optional[str] = None) -> dict[str, Any]:
    is_claude = "tool_name" in raw or "hook_event_name" in raw
    payload = normalize_payload(raw)
    event = event_override or payload.get("hookEventName") or ""
    ctx = resolve_context(payload)
    if not ctx["enabled"]:
        if is_claude:
            return {}
        return {"decision": "allow"} if event == "PreToolUse" else ({"decision": ""} if event == "Stop" else {})

    res: dict[str, Any] = {}
    if event == "SessionStart":
        res = handle_session_start(ctx)
    elif event == "PreToolUse":
        res = handle_pre_tool_use(payload, ctx)
    elif event == "PostToolUse":
        res = handle_post_tool_use(payload, ctx)
    elif event in ("PreInvocation", "UserPromptSubmit"):
        declared = handle_role_declaration(payload, ctx)
        if declared:
            ctx = resolve_context(payload)
        res = handle_pre_invocation(payload, ctx) if event == "PreInvocation" else {}
        if declared:
            res = {"injectSteps": [{"systemMessage": {"systemMessage": m}} for m in declared] + res.get("injectSteps", [])}
    elif event == "Stop":
        res = handle_stop(payload, ctx)

    if is_claude:
        if event in ("SessionStart", "UserPromptSubmit"):
            text = "\n\n---\n\n".join(s["systemMessage"]["systemMessage"] for s in res.get("injectSteps", []))
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}} if text else {}
        if event == "PreToolUse" and res.get("decision") == "deny":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": res.get("reason", "Blocked by software-factory hook"),
                }
            }
        if event == "PreToolUse":
            return {}
        if event == "Stop" and res.get("decision") == "continue":
            return {"decision": "block", "reason": res.get("reason", "Checks failed")}
        if event == "Stop":
            return {}
    return res


def main() -> int:
    event_override = sys.argv[1] if len(sys.argv) > 1 else None
    text = sys.stdin.read().strip()
    res = dispatch(json.loads(text) if text else {}, event_override=event_override)
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
