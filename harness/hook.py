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

CTX_WARN_TOKENS, CTX_HANDOFF_TOKENS = 250_000, 400_000
CTX_COOLDOWN_DELTA_TOKENS = 100_000
CTX_WARN_BYTES, CTX_HANDOFF_BYTES = 600_000, 1_000_000
CTX_WARN_LINES, CTX_HANDOFF_LINES = 400, 650
CTX_COOLDOWN_DELTA_BYTES = 250_000
CTX_TAIL_READ_BYTES = 1_048_576
MAX_STOP_RETRIES = 2
MAX_STYLE_STOP_RETRIES = 1
REPLY_STYLE_ROLES = frozenset({"concierge", "planner"})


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

    allowed_root = Path(entry["worktree"]).resolve() if (role in ("worker", "designer") and entry.get("worktree")) else wt_root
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
        sandbox_roots=tasks.sandbox_paths(main_repo),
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


def _extract_tokens_from_entry(obj: Any) -> Optional[int]:
    """Extract current context input tokens from a single transcript JSONL record (AG / Claude / Codex)."""
    if not isinstance(obj, dict):
        return None

    # Antigravity: PLANNER_RESPONSE carries `input_tokens` + `cache_read_tokens`
    if obj.get("type") == "PLANNER_RESPONSE" and isinstance(obj.get("input_tokens"), int):
        total = int(obj.get("input_tokens") or 0) + int(obj.get("cache_read_tokens") or 0)
        if total > 0:
            return total

    # Claude Code: assistant message `message.usage`
    msg = obj.get("message")
    if isinstance(msg, dict):
        usage = msg.get("usage")
        if isinstance(usage, dict) and "input_tokens" in usage:
            total = (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
            )
            if total > 0:
                return total

    # Codex: token_count event (`last_token_usage.input_tokens` already includes cached tokens)
    payload = obj.get("payload")
    if isinstance(payload, dict) and payload.get("type") == "token_count":
        info = payload.get("info")
        if isinstance(info, dict):
            last = info.get("last_token_usage")
            if isinstance(last, dict) and isinstance(last.get("input_tokens"), int):
                total = int(last.get("input_tokens") or 0)
                if total > 0:
                    return total

    return None


def _latest_context_tokens(tp: str) -> Optional[int]:
    """Read the latest turn's actual input context token count from the tail of a JSONL transcript."""
    try:
        size = os.path.getsize(tp)
        with open(tp, "rb") as f:
            if size > CTX_TAIL_READ_BYTES:
                f.seek(size - CTX_TAIL_READ_BYTES)
                f.readline()  # discard partial first line
            chunk = f.read().decode("utf-8", errors="ignore")
    except OSError:
        return None

    for ln in reversed(chunk.splitlines()):
        ln = ln.strip()
        if not ln or not ln.startswith("{"):
            continue
        if "input_tokens" not in ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        tok = _extract_tokens_from_entry(obj)
        if tok is not None:
            return tok
    return None


def _check_context_guard(event: Event, ctx: HookContext) -> Optional[str]:
    """Warn when the concierge session's actual context grows large (PreInvocation & UserPromptSubmit)."""
    if ctx.role != "concierge":
        return None
    tp = event.transcript_path
    if not tp or not os.path.isfile(tp):
        return None

    state_path = layout.state_file(ctx.main_repo, f"ctx-guard-{ctx.role}.json")
    tokens = _latest_context_tokens(tp)
    if tokens is not None:
        unit = "tokens"
        metric = tokens
        cooldown_delta = CTX_COOLDOWN_DELTA_TOKENS
        if tokens >= CTX_HANDOFF_TOKENS:
            level = "handoff"
        elif tokens >= CTX_WARN_TOKENS:
            level = "warn"
        else:
            level = ""
        summary_metric = f"{tokens:,} tokens"
    else:
        unit = "bytes"
        size = os.path.getsize(tp)
        try:
            with open(tp, "r", encoding="utf-8", errors="ignore") as f:
                lines = sum(1 for _ in f)
        except OSError:
            lines = 0
        metric = size
        cooldown_delta = CTX_COOLDOWN_DELTA_BYTES
        if size >= CTX_HANDOFF_BYTES or lines >= CTX_HANDOFF_LINES:
            level = "handoff"
        elif size >= CTX_WARN_BYTES or lines >= CTX_WARN_LINES:
            level = "warn"
        else:
            level = ""
        summary_metric = f"{size:,}B / {lines} steps"

    prev = layout.load_dict(state_path)
    if not level:
        # Reset saved state once context drops back below threshold (e.g. after `/compact`)
        if prev.get("transcript") == tp and prev.get("level"):
            try:
                layout.save_json(state_path, {"transcript": tp, "unit": unit, "level": "", "metric": metric})
            except OSError:
                pass
        return None

    prev_metric = int(prev.get("metric", prev.get("bytes", 0)) or 0)
    if (
        prev.get("transcript") == tp
        and prev.get("unit", "bytes") == unit
        and prev.get("level") == level
        and metric >= prev_metric
        and (metric - prev_metric) < cooldown_delta
    ):
        return None

    if level == "handoff":
        msg = (
            f"[CONTEXT-GUARD:{ctx.role}] Context threshold exceeded ({summary_metric}). "
            "Switch to a fresh concierge tab with `/urc` instead of `/compact` "
            "(role instructions are lost on compaction; `/urc` automatically injects them with live tasks, worktrees, and running sessions). "
            f"If you want to carry over a recent overview without re-investigating, overwrite `.factory/{layout.HANDOVER_FILE}` "
            "(auto-injected on `/urc`, auto-deleted 72h after last update; reference only, never a work queue)."
        )
    else:
        msg = f"[CONTEXT-GUARD:{ctx.role}] Context growing ({summary_metric}). Offload heavy work to specialist sessions."
    try:
        layout.save_json(state_path, {"transcript": tp, "unit": unit, "level": level, "metric": metric})
    except OSError:
        pass
    return msg


def _handle_prompt_event(event: Event, ctx: HookContext) -> Inject:
    messages: list[str] = []

    # Scan for a role token only until this session has formally declared its role (same across all vendors).
    if not ctx.declared:
        raw_prompt = agents.first_prompts(event)
        new_role = sessions.parse_role_token(raw_prompt)
        if new_role:
            res = sessions.declare(
                ctx.main_repo,
                event.own_session_ids,
                new_role,
                worktree=ctx.worktree_root,
            )
            if res.get("changed"):
                messages.append(f"このセッションの役割は `{new_role}` として登録された。")
                guide = sessions.build_role_guide(ctx.main_repo, new_role, ctx.cfg)
                if guide:
                    messages.append(guide)
                if new_role == "concierge":
                    summary = sessions.format_takeover_summary(
                        ctx.main_repo,
                        res.get("retired") or {},
                        tasks.open_task_records(ctx.main_repo),
                        ctx.cfg,
                    )
                    if summary:
                        messages.append(summary)
                ctx = resolve_context(event) or ctx

    if ctx.role == "concierge":
        sessions.expire_stale_handover(ctx.main_repo)

    guard_msg = _check_context_guard(event, ctx)
    if guard_msg:
        messages.append(guard_msg)

    return Inject(tuple(messages))


def _run_external_reply_checker(text: str, cfg: dict[str, Any]) -> list[str]:
    """Optional external reply checker configured via `factory.json` (`replyStyleChecker`); always fail-open."""
    raw_cmd = cfg.get("replyStyleChecker")
    if not raw_cmd:
        return []
    if isinstance(raw_cmd, list):
        cmd: Any = [str(x) for x in raw_cmd if str(x)]
        if not cmd:
            return []
        use_shell = False
    elif isinstance(raw_cmd, str) and raw_cmd.strip():
        cmd = raw_cmd.strip()
        use_shell = True
    else:
        return []
    try:
        res = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=5, shell=use_shell)
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode == 0:
        return []
    out = (res.stdout or "").strip()
    if out:
        try:
            payload = json.loads(out)
            if isinstance(payload, dict):
                if payload.get("ok") is True:
                    return []
                reasons = payload.get("reasons")
                if isinstance(reasons, list):
                    return [str(r) for r in reasons if str(r).strip()]
                reason = str(payload.get("reason") or "").strip()
                if reason:
                    return [reason]
        except json.JSONDecodeError:
            return [out.splitlines()[0][:200]]
    return []


def _handle_reply_style_stop(event: Event, ctx: HookContext) -> StopDecision:
    if event.stop_hook_active or event.continuation_active or event.stop_attempt >= MAX_STYLE_STOP_RETRIES:
        return StopDecision(continue_work=False)
    if event.termination_reason and event.termination_reason.upper() != "NO_TOOL_CALL":
        return StopDecision(continue_work=False)

    text = agents.last_assistant_text(event)
    if not text:
        return StopDecision(continue_work=False)

    violations = policy.check_reply_style(text)
    violations.extend(_run_external_reply_checker(text, ctx.cfg))
    if not violations:
        return StopDecision(continue_work=False)

    body = "\n".join(f"- {v}" for v in violations)
    return StopDecision(
        continue_work=True,
        reason=f"[STOP-STYLE:{ctx.role}] 応答ルール違反のため書き直してください。\n{body}",
    )


def _handle_stop(event: Event, ctx: HookContext) -> StopDecision:
    if ctx.role in REPLY_STYLE_ROLES:
        return _handle_reply_style_stop(event, ctx)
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
            output = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[-800:]
            failures.append(f"`{cmd}` failed (exit {res.returncode}):\n{output}")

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
