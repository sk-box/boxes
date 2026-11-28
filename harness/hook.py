#!/usr/bin/env python3
"""Thin hook entrypoint for Software Factory.

Delegates protocol parsing/rendering to `factory.agents`, repo layout to `factory.layout`,
session roles and automatic takeover to `factory.sessions`, task metadata to `factory.tasks`,
and PreToolUse rules to `factory.policy`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from factory import agents, layout, policy, sessions, tasks
from factory.agents import Event, Inject, StopDecision, Verdict

CTX_WARN_BYTES, CTX_HANDOFF_BYTES = 600_000, 1_000_000
CTX_WARN_LINES, CTX_HANDOFF_LINES = 400, 650
CTX_COOLDOWN_DELTA_BYTES = 250_000
MAX_STOP_RETRIES = 2


@dataclass(frozen=True)
class HookContext:
    main_repo: Path
    worktree_root: Path
    cfg: dict[str, Any]
    role: Optional[str]
    declared: bool
    allowed_root: Path
    checks: tuple[str, ...]
    policy_ctx: policy.PolicyContext


def resolve_context(event: Event) -> Optional[HookContext]:
    wt_root, main_repo = layout.resolve_repo(event.probe_path)
    if not wt_root or not main_repo:
        return None
    if not layout.config_path(main_repo).is_file():
        return None

    cfg = layout.load_config(main_repo)
    role, entry = sessions.lookup_session(main_repo, event.own_session_ids)
    declared = bool(entry.get("declaredAt")) if isinstance(entry, dict) else False

    allowed_root = Path(entry["worktree"]).resolve() if (role == "worker" and entry.get("worktree")) else wt_root
    task_rec = tasks.find_by_worktree(main_repo, allowed_root) if role == "worker" else None
    checks = tuple((task_rec or {}).get("checks") or cfg.get("checks") or ())

    wdir = layout.docs_dir(main_repo, cfg)
    tdir = layout.tmp_dir(main_repo) or Path("/tmp/factory")
    pctx = policy.PolicyContext(
        role=role,
        main_repo=main_repo,
        worktree_root=wt_root,
        allowed_root=allowed_root,
        docs_dir=wdir,
        tmp_dir=tdir,
        scratch_dirs=tuple(agents.agent_scratch_dirs(event, main_repo)),
        protected_branches=tuple(cfg.get("protectedBranches") or ()),
        cwd=event.cwd,
    )
    return HookContext(
        main_repo=main_repo,
        worktree_root=wt_root,
        cfg=cfg,
        role=role,
        declared=declared,
        allowed_root=allowed_root,
        checks=checks,
        policy_ctx=pctx,
    )


def _check_context_guard(event: Event, ctx: HookContext) -> Optional[str]:
    """Warn when an active session's transcript grows large (Antigravity PreInvocation)."""
    if ctx.role is None:
        return None
    tp = event.transcript_path
    if not tp or not os.path.isfile(tp):
        return None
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
    if not level:
        return None

    state_path = layout.state_file(ctx.main_repo, f"ctx-guard-{ctx.role}.json")
    prev = layout.load_dict(state_path)
    if (
        prev.get("transcript") == tp
        and prev.get("level") == level
        and size >= int(prev.get("bytes", 0))
        and (size - int(prev.get("bytes", 0))) < CTX_COOLDOWN_DELTA_BYTES
    ):
        return None

    handoff_spec = (
        "Write ONLY 4 items in `handoff.md` (overwrite whole file, ~40 lines, no completed history or shared rules): "
        "(1) waiting on user confirmation, (2) active tasks & next step, (3) user decisions not yet reflected, (4) cleanup needed."
    )
    if level == "handoff":
        msg = f"[CONTEXT-GUARD:{ctx.role}] Context threshold exceeded ({size:,}B / {lines} steps). {handoff_spec} Then run `/compact` or hand off to a fresh session."
    else:
        msg = f"[CONTEXT-GUARD:{ctx.role}] Context growing ({size:,}B / {lines} steps). Offload side tasks and keep `handoff.md` current. {handoff_spec}"
    try:
        layout.save_json(state_path, {"transcript": tp, "level": level, "bytes": size})
    except OSError:
        pass
    return msg


def _handle_prompt_event(event: Event, ctx: HookContext) -> Inject:
    messages: list[str] = []

    # Scan for a role token only until this session has formally declared its role (same across all vendors).
    if not ctx.declared:
        new_role = sessions.parse_role_token(agents.first_prompts(event))
        if new_role:
            res = sessions.declare(ctx.main_repo, event.own_session_ids, new_role, worktree=ctx.worktree_root)
            if res.get("changed"):
                messages.append(f"このセッションの役割は `{new_role}` として登録された。")
                guide = sessions.build_role_guide(ctx.main_repo, new_role, ctx.cfg)
                if guide:
                    messages.append(guide)
                if new_role == "concierge":
                    summary = sessions.format_takeover_summary(
                        ctx.main_repo,
                        res.get("retired") or {},
                        tasks.open_tasks(ctx.main_repo),
                        ctx.cfg,
                    )
                    if summary:
                        messages.append(summary)
                ctx = resolve_context(event) or ctx

    if event.kind == "PreInvocation":
        guard_msg = _check_context_guard(event, ctx)
        if guard_msg:
            messages.append(guard_msg)

    return Inject(tuple(messages))


def _handle_stop(event: Event, ctx: HookContext) -> StopDecision:
    if ctx.role != "worker" or not ctx.checks:
        return StopDecision(continue_work=False)

    exec_num = MAX_STOP_RETRIES if event.stop_hook_active else event.stop_attempt
    if exec_num >= MAX_STOP_RETRIES:
        return StopDecision(continue_work=False)

    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    run_cwd = str(ctx.allowed_root) if ctx.allowed_root else (event.cwd or None)
    failures: list[str] = []
    for cmd in ctx.checks:
        res = subprocess.run(cmd, shell=True, cwd=run_cwd, env=run_env, capture_output=True, text=True, timeout=110)
        if res.returncode != 0:
            failures.append(f"`{cmd}` failed (exit {res.returncode}):\n{((res.stderr or '') + '\n' + (res.stdout or '')).strip()[-800:]}")

    if not failures:
        return StopDecision(continue_work=False)
    return StopDecision(
        continue_work=True,
        reason=f"[STOP-GATE:{ctx.role}] Checks failed ({exec_num + 1}/{MAX_STOP_RETRIES}):\n\n" + "\n\n".join(failures),
    )


def dispatch(raw: dict[str, Any], event_override: Optional[str] = None) -> dict[str, Any]:
    event = agents.parse_event(raw, event_override=event_override)
    ctx = resolve_context(event)
    if ctx is None:
        return agents.render_passthrough(event)

    if event.kind == "SessionStart":
        guide = sessions.build_role_guide(ctx.main_repo, ctx.role, ctx.cfg) if ctx.role else ""
        return agents.render_response(event, Inject((guide,) if guide else ()))
    if event.kind == "PreToolUse":
        return agents.render_response(event, policy.decide_pre_tool_use(event, ctx.policy_ctx))
    if event.kind in ("PreInvocation", "UserPromptSubmit"):
        return agents.render_response(event, _handle_prompt_event(event, ctx))
    if event.kind == "Stop":
        return agents.render_response(event, _handle_stop(event, ctx))
    return agents.render_passthrough(event)


def main() -> int:
    event_override = sys.argv[1] if len(sys.argv) > 1 else None
    text = sys.stdin.read().strip()
    res = dispatch(json.loads(text) if text else {}, event_override=event_override)
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
