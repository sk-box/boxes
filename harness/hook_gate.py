#!/usr/bin/env python3
"""Deterministic Hook Gate v0.2 for Software Factory (Antigravity + Claude Code compatible).

v0.2 additions:
- Repo-First Contract (`factory.json`) awareness: non-factory repos pass through untouched.
- `audit` vs `enforce` mode: audit logs violations to `.factory/state/audit.jsonl` without blocking
  (except hard destructive safety patterns which remain blocked when `always_block_dangerous=true`).
- Gojko-style explicit alternatives on every denial to eliminate wasted retry tokens.
- Eve-style revision cap (`maxRevisions`, default 2) on Stop gate with escalation logging.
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

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from project_config import load_project_config
from role_resolver import SessionContext, resolve_session_context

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

SHELL_TOOLS = {
    "run_command",
    "bash",
    "shell",
    "exec",
}

ORCA_ORCH_SUBCOMMANDS = {
    "worktree",
    "agent",
    "orchestration",
}

SHELL_REDIRECT_RE = re.compile(r"(?:^|[^0-9])(>>?|2>&1\s*>)\s*([^\s;&|]+)")
CHAIN_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")
SUBSHELL_EXTRACT_RE = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def load_policy(factory_root: Optional[str]) -> dict[str, Any]:
    if factory_root:
        override = Path(factory_root) / ".factory" / "policy.json"
        if override.is_file():
            return json.loads(override.read_text(encoding="utf-8"))
    default_policy = SCRIPT_DIR / "policy.json"
    return json.loads(default_policy.read_text(encoding="utf-8"))


def normalize_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize both Antigravity camelCase and Claude Code snake_case payloads."""
    if "toolCall" in raw:
        return raw
    out = dict(raw)
    if "hook_event_name" in raw and "hookEventName" not in out:
        out["hookEventName"] = raw["hook_event_name"]
    if "session_id" in raw and "conversationId" not in out:
        out["conversationId"] = raw["session_id"]
    if "transcript_path" in raw and "transcriptPath" not in out:
        out["transcriptPath"] = raw["transcript_path"]
    if "tool_name" in raw:
        out["toolCall"] = {
            "name": raw.get("tool_name", ""),
            "args": raw.get("tool_input") or {},
        }
    return out


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _audit_log_path(ctx: SessionContext) -> Optional[Path]:
    base = ctx.main_repo_root or ctx.factory_root
    if not base:
        return None
    return Path(base) / ".factory" / "state" / "audit.jsonl"


def _extract_target_paths(args: dict[str, Any]) -> list[str]:
    candidates = []
    for key in ("Path", "path", "TargetFile", "file_path", "filePath", "AbsolutePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    return candidates


def _is_within(child: str, parent: str) -> bool:
    child_real = os.path.realpath(child)
    parent_real = os.path.realpath(parent)
    try:
        return os.path.commonpath([child_real, parent_real]) == parent_real
    except ValueError:
        return False


def _is_protected_path(target_path: str, ctx: SessionContext, policy: dict[str, Any]) -> Optional[str]:
    if ctx.role in ("scm", "unassigned"):
        return None
    target_real = os.path.realpath(target_path)
    roots = [r for r in (ctx.allowed_root, ctx.factory_root) if r]
    for prot in policy.get("protected_paths", []):
        for root in roots:
            prot_real = os.path.realpath(os.path.join(root, prot))
            if target_real == prot_real or _is_within(target_real, prot_real):
                return prot
        norm_target = target_real.replace("\\", "/")
        if norm_target.endswith("/" + prot.strip("/")):
            return prot
    return None


def _deny_with_alternative(code: str, role: str, problem: str, alternative: str) -> tuple[str, str]:
    return code, f"[{code}:{role}] {problem} Alternative: {alternative}"


def _check_write_path(
    target_path: str,
    ctx: SessionContext,
    role_cfg: dict[str, Any],
    policy: dict[str, Any],
    cwd: str,
) -> Optional[tuple[str, str]]:
    resolved = target_path if os.path.isabs(target_path) else os.path.join(cwd or os.getcwd(), target_path)
    resolved_real = os.path.realpath(resolved)

    prot = _is_protected_path(resolved_real, ctx, policy)
    if prot:
        return _deny_with_alternative(
            "RBAC",
            ctx.role,
            f"Protected harness file cannot be modified: {prot}.",
            "Leave harness/role files untouched; ask the SCM layer (ROLE=scm) if configuration needs updating.",
        )

    if not role_cfg.get("allow_file_write", False):
        return _deny_with_alternative(
            "RBAC",
            ctx.role,
            "File writes are prohibited for this role.",
            "Report findings back to the concierge or hand off implementation to a worker.",
        )

    if role_cfg.get("enforce_worktree_boundary") and ctx.allowed_root:
        if not _is_within(resolved_real, ctx.allowed_root):
            return _deny_with_alternative(
                "RBAC",
                ctx.role,
                f"Path outside assigned worktree boundary: {resolved_real} (allowed root: {ctx.allowed_root}).",
                f"Edit only files under {ctx.allowed_root}. If another repo/file must change, escalate to the concierge.",
            )

    subpaths = role_cfg.get("writable_subpaths")
    if isinstance(subpaths, list):
        base = ctx.factory_root or ctx.allowed_root or cwd
        if base:
            allowed = any(_is_within(resolved_real, os.path.join(base, sub)) for sub in subpaths)
            if not allowed:
                alt = (
                    "Write the specification under `.factory/specs/` and dispatch implementation via the SCM layer (`factory-scm provision`)."
                    if ctx.role == "concierge"
                    else f"Write outputs only under {subpaths}."
                )
                return _deny_with_alternative(
                    "RBAC",
                    ctx.role,
                    f"Role `{ctx.role}` may only write under {subpaths}. Blocked target: {resolved_real}.",
                    alt,
                )
    return None


def _extract_command_segments(cmd: str) -> list[str]:
    segments: list[str] = []
    queue = [cmd]
    while queue:
        current = queue.pop(0)
        for m in SUBSHELL_EXTRACT_RE.finditer(current):
            inner = m.group(1) or m.group(2)
            if inner:
                queue.append(inner)
        for part in CHAIN_SPLIT_RE.split(current):
            part = part.strip()
            if part:
                segments.append(part)
    return segments


def _parse_tokens(segment: str) -> list[str]:
    try:
        tokens = shlex.split(segment)
    except ValueError:
        tokens = segment.split()
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        if tok in ("env", "command", "builtin", "nohup", "time"):
            idx += 1
            continue
        break
    return tokens[idx:]


def _git_subcommand(tokens: list[str]) -> Optional[str]:
    i = 1
    flags_with_value = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
    while i < len(tokens):
        tok = tokens[i]
        if tok in flags_with_value:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok
    return None


def _check_shell_command(
    cmd: str,
    ctx: SessionContext,
    role_cfg: dict[str, Any],
    policy: dict[str, Any],
    cwd: str,
) -> Optional[tuple[str, str]]:
    for pattern in policy.get("dangerous_command_patterns", []):
        if re.search(pattern, cmd):
            return _deny_with_alternative(
                "SAFETY",
                ctx.role,
                f"Destructive command blocked by harness policy (pattern: {pattern}).",
                "Use a non-destructive command or ask the human operator explicitly.",
            )

    readonly_git = set(policy.get("git_readonly_subcommands", []))
    readonly_gh = set(policy.get("gh_readonly_subcommands", []))

    for segment in _extract_command_segments(cmd):
        tokens = _parse_tokens(segment)
        if not tokens:
            continue

        exe = os.path.basename(tokens[0])

        if exe == "git":
            sub = _git_subcommand(tokens)
            if sub and sub not in readonly_git and not role_cfg.get("allow_git_write", False):
                return _deny_with_alternative(
                    "SCM-GATE",
                    ctx.role,
                    f"Write git command `git {sub}` is restricted to the SCM layer (ROLE=scm).",
                    "Use read-only git (`git status`, `git diff`, `git log`) to inspect changes, and let `factory-scm` handle branch/commit/push/merge.",
                )

        if exe == "gh":
            sub1 = tokens[1] if len(tokens) > 1 else ""
            sub2 = tokens[2] if len(tokens) > 2 else ""
            pair = f"{sub1} {sub2}".strip()
            if sub1 not in readonly_gh and pair not in readonly_gh and not role_cfg.get("allow_gh_write", False):
                return _deny_with_alternative(
                    "SCM-GATE",
                    ctx.role,
                    f"Write GitHub CLI command `gh {pair}` is restricted to the SCM layer (ROLE=scm).",
                    "Use read-only `gh pr view` / `gh issue view` if needed, and delegate PR/Issue mutations to the SCM layer.",
                )

        if exe in ("orca", "orca-dev"):
            sub = tokens[1] if len(tokens) > 1 else ""
            if sub in ORCA_ORCH_SUBCOMMANDS and not role_cfg.get("allow_orca_orchestration", False):
                return _deny_with_alternative(
                    "RBAC",
                    ctx.role,
                    f"Orca orchestration/worktree command `orca {sub}` is prohibited for this role.",
                    "Finish your bounded task and return structured results; only Concierge or SCM spawns workspaces/agents.",
                )

        for m in SHELL_REDIRECT_RE.finditer(segment):
            redir_target = m.group(2).strip("'\"")
            if redir_target in ("/dev/null", "&1", "&2"):
                continue
            err = _check_write_path(redir_target, ctx, role_cfg, policy, cwd)
            if err:
                code, reason = err
                return code, f"{reason} (detected via shell redirection)"

    return None


def _apply_mode(
    code: str,
    reason: str,
    event: str,
    tool_name: str,
    ctx: SessionContext,
    policy: dict[str, Any],
    proj_cfg: dict[str, Any],
) -> dict[str, Any]:
    mode = proj_cfg.get("mode", policy.get("default_mode", "enforce"))
    always_block_dangerous = bool(policy.get("always_block_dangerous", True))

    audit_path = _audit_log_path(ctx)
    is_hard_safety = code == "SAFETY" and always_block_dangerous
    effective_decision = "deny" if (mode == "enforce" or is_hard_safety) else "allow"

    if audit_path:
        _append_jsonl(
            audit_path,
            {
                "ts": _now_iso(),
                "event": event,
                "mode": mode,
                "role": ctx.role,
                "taskId": ctx.task_id,
                "tool": tool_name,
                "code": code,
                "effectiveDecision": effective_decision,
                "wouldDeny": True,
                "reason": reason,
            },
        )

    if effective_decision == "deny":
        return {"decision": "deny", "reason": reason}
    return {"decision": "allow"}


def handle_pre_tool_use(
    payload: dict[str, Any],
    ctx: SessionContext,
    policy: dict[str, Any],
    proj_cfg: dict[str, Any],
) -> dict[str, Any]:
    role_cfg = policy["roles"].get(ctx.role, policy["roles"]["unassigned"])
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name", "")).lower()
    args = tool_call.get("args") or {}
    cwd = payload.get("cwd") or ""

    if tool_name in WRITE_TOOLS:
        for path in _extract_target_paths(args):
            err = _check_write_path(path, ctx, role_cfg, policy, cwd)
            if err:
                return _apply_mode(err[0], err[1], "PreToolUse", tool_name, ctx, policy, proj_cfg)

    if tool_name in SHELL_TOOLS:
        cmd = args.get("CommandLine") or args.get("command") or ""
        if isinstance(cmd, str) and cmd.strip():
            err = _check_shell_command(cmd, ctx, role_cfg, policy, cwd)
            if err:
                return _apply_mode(err[0], err[1], "PreToolUse", tool_name, ctx, policy, proj_cfg)

    return {"decision": "allow"}


def _run_lightweight_lint(path: str) -> Optional[str]:
    p = Path(path)
    if not p.is_file():
        return None
    if p.suffix == ".py":
        res = subprocess.run(
            [sys.executable, "-m", "py_compile", str(p)],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=8,
        )
        if res.returncode != 0:
            return f"Python syntax error in {p.name}: {(res.stderr or res.stdout).strip()}"
    elif p.suffix == ".json":
        try:
            json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return f"Invalid JSON in {p.name}: {exc}"
    return None


def handle_post_tool_use(
    payload: dict[str, Any],
    ctx: SessionContext,
    policy: dict[str, Any],
    proj_cfg: dict[str, Any],
) -> dict[str, Any]:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name", "")).lower()
    args = tool_call.get("args") or {}
    cwd = payload.get("cwd") or ""

    if tool_name not in WRITE_TOOLS or not ctx.factory_root:
        return {}

    findings: list[str] = []
    for raw_path in _extract_target_paths(args):
        resolved = raw_path if os.path.isabs(raw_path) else os.path.join(cwd or os.getcwd(), raw_path)
        err = _run_lightweight_lint(resolved)
        if err:
            findings.append(err)

    post_cmds = list(ctx.post_edit_commands) or list(proj_cfg.get("commands", {}).get("postEdit", []))
    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    for cmd in post_cmds:
        res = subprocess.run(
            cmd,
            shell=True,
            cwd=ctx.allowed_root or cwd or None,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode != 0:
            out = (res.stderr or res.stdout).strip()[:800]
            findings.append(f"Post-edit check failed (`{cmd}`): {out}")

    state_dir = Path(ctx.factory_root) / ".factory" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    lint_file = state_dir / f"pending-lint-{ctx.role}.json"
    if findings:
        lint_file.write_text(json.dumps({"findings": findings}, ensure_ascii=False, indent=2), encoding="utf-8")
    elif lint_file.exists():
        lint_file.unlink()

    return {}


def handle_pre_invocation(
    payload: dict[str, Any],
    ctx: SessionContext,
    policy: dict[str, Any],
    proj_cfg: dict[str, Any],
) -> dict[str, Any]:
    role_cfg = policy["roles"].get(ctx.role, policy["roles"]["unassigned"])
    inject_steps: list[dict[str, Any]] = []

    if ctx.factory_root:
        lint_file = Path(ctx.factory_root) / ".factory" / "state" / f"pending-lint-{ctx.role}.json"
        if lint_file.is_file():
            try:
                data = json.loads(lint_file.read_text(encoding="utf-8"))
                findings = data.get("findings") or []
                if findings:
                    msg = "[HARNESS-LINT] Fix these immediate check failures before proceeding:\n- " + "\n- ".join(findings)
                    inject_steps.append({"systemMessage": {"systemMessage": msg}})
                lint_file.unlink(missing_ok=True)
            except (OSError, json.JSONDecodeError):
                pass

    if role_cfg.get("monitor_context"):
        transcript = payload.get("transcriptPath") or ""
        if transcript and os.path.isfile(transcript):
            thresholds = policy.get("context_thresholds", {})
            size_bytes = os.path.getsize(transcript)
            try:
                with open(transcript, "r", encoding="utf-8", errors="ignore") as f:
                    line_count = sum(1 for _ in f)
            except OSError:
                line_count = 0

            handoff_bytes = thresholds.get("handoff_bytes", 280000)
            warn_bytes = thresholds.get("warn_bytes", 180000)
            handoff_lines = thresholds.get("handoff_lines", 280)
            warn_lines = thresholds.get("warn_lines", 180)

            if size_bytes >= handoff_bytes or line_count >= handoff_lines:
                msg = (
                    f"[CONTEXT-GUARD:{ctx.role}] Context threshold exceeded "
                    f"({size_bytes} bytes / {line_count} steps). "
                    "Before taking any new work: (1) write current state, open tasks, and decisions to "
                    "`.factory/handoff/latest.md`, and (2) trigger compaction or hand off to a fresh session."
                )
                inject_steps.append({"systemMessage": {"systemMessage": msg}})
            elif size_bytes >= warn_bytes or line_count >= warn_lines:
                msg = (
                    f"[CONTEXT-GUARD:{ctx.role}] Context approaching threshold "
                    f"({size_bytes} bytes / {line_count} steps). "
                    "Keep responses lean, offload investigations to spare beds, and prepare `.factory/handoff/latest.md`."
                )
                inject_steps.append({"systemMessage": {"systemMessage": msg}})

    return {"injectSteps": inject_steps} if inject_steps else {}


def handle_stop(
    payload: dict[str, Any],
    ctx: SessionContext,
    policy: dict[str, Any],
    proj_cfg: dict[str, Any],
) -> dict[str, Any]:
    role_cfg = policy["roles"].get(ctx.role, policy["roles"]["unassigned"])
    if not role_cfg.get("enforce_stop_gate"):
        return {"decision": ""}

    max_revisions = int(proj_cfg.get("review", {}).get("maxRevisions", policy.get("max_revisions", 2)))
    exec_num = int(payload.get("executionNum") or 0)

    commands = list(ctx.stop_gate_commands)
    if not commands:
        proj_cmds = proj_cfg.get("commands") or {}
        commands = list(proj_cmds.get("lint", [])) + list(proj_cmds.get("archLint", [])) + list(proj_cmds.get("test", []))

    if not commands:
        return {"decision": ""}

    failures: list[str] = []
    run_cwd = ctx.allowed_root or payload.get("cwd") or None
    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    for cmd in commands:
        res = subprocess.run(cmd, shell=True, cwd=run_cwd, env=run_env, capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            snippet = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[-1000:]
            failures.append(f"`{cmd}` exited {res.returncode}:\n{snippet}")

    if not failures:
        return {"decision": ""}

    mode = proj_cfg.get("mode", policy.get("default_mode", "enforce"))
    if mode == "audit":
        audit_path = _audit_log_path(ctx)
        if audit_path:
            _append_jsonl(
                audit_path,
                {
                    "ts": _now_iso(),
                    "event": "Stop",
                    "mode": mode,
                    "role": ctx.role,
                    "taskId": ctx.task_id,
                    "code": "STOP-GATE",
                    "effectiveDecision": "allow",
                    "wouldDeny": True,
                    "reason": "\n".join(failures),
                },
            )
        return {"decision": ""}

    # Eve-style revision cap: stop looping and record escalation for Concierge
    if exec_num >= max_revisions:
        base = ctx.main_repo_root or ctx.factory_root
        if base:
            _append_jsonl(
                Path(base) / ".factory" / "state" / "events.jsonl",
                {
                    "ts": _now_iso(),
                    "type": "ESCALATED",
                    "taskId": ctx.task_id,
                    "role": ctx.role,
                    "reason": f"Exceeded max revisions ({max_revisions}) at Stop gate.",
                    "failures": failures,
                },
            )
        return {"decision": ""}

    return {
        "decision": "continue",
        "reason": (
            f"[STOP-GATE:{ctx.role}] Completion rejected (attempt {exec_num + 1}/{max_revisions}) because deterministic checks failed:\n\n"
            + "\n\n".join(failures)
            + "\n\nFix the failures and re-verify before stopping."
        ),
    }


def dispatch(raw_payload: dict[str, Any], event_override: Optional[str] = None) -> dict[str, Any]:
    payload = normalize_payload(raw_payload)
    event = event_override or payload.get("hookEventName") or ""
    ctx = resolve_session_context(payload)

    # Repo-First Contract: if the workspace has neither factory.json nor a factory role, pass through cleanly.
    cwd = payload.get("cwd") or ""
    proj_cfg, cfg_path = load_project_config(ctx.allowed_root or ctx.factory_root or cwd)
    if cfg_path is None and ctx.role == "unassigned":
        return {"decision": "allow"} if event == "PreToolUse" else ({"decision": ""} if event == "Stop" else {})

    policy = load_policy(ctx.factory_root)

    if event == "PreToolUse":
        return handle_pre_tool_use(payload, ctx, policy, proj_cfg)
    if event == "PostToolUse":
        return handle_post_tool_use(payload, ctx, policy, proj_cfg)
    if event == "PreInvocation":
        return handle_pre_invocation(payload, ctx, policy, proj_cfg)
    if event == "Stop":
        return handle_stop(payload, ctx, policy, proj_cfg)
    return {}


def main() -> int:
    event_override = sys.argv[1] if len(sys.argv) > 1 else None
    raw_text = sys.stdin.read().strip()
    raw_payload = json.loads(raw_text) if raw_text else {}
    result = dispatch(raw_payload, event_override=event_override)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
