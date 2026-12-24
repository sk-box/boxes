"""Model/quota selection and unified Orca session launching (`factory-git launch` / `followup`).

Hides:
- Orthogonal Role (`task-lead` / `researcher` / `planner` / `architect` / `designer` / `worker` / `reviewer`) × Playbook (`playbooks/<category>/<name>.md`) dispatch
- Two-layer model selection: `deep` / `light` tier presets across hook-supported agents (`claude` / `codex` / `antigravity`) and role-to-tier mapping, with quota fallback and opposite-vendor reviewer selection
- Prepending role tokens (`urt` / `uri` / `urp` / `ura` / `urd` / `urw` / `urr`) and playbooks to launch specs
- Enforcing non-empty discussion context for `discussion` playbook seats
- Tracking per-task `task-lead` / `worker` / `reviewer` dispatch IDs for same-context follow-ups (`factory-git followup`) vs fresh launches
- Assembling `orca orchestration worker-start` / `send` / `worker-release` arguments
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any, Optional

from factory import layout, preview, sessions, tasks

DEFAULT_TIER = "deep"
VENDOR_PRIORITY: tuple[str, ...] = ("claude", "codex", "antigravity")
MODEL_TIERS: dict[str, dict[str, dict[str, str]]] = {
    "deep": {
        "claude": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
        "codex": {"agent": "codex", "model": "gpt-6.3-astra", "effort": "high"},
        "antigravity": {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
    },
    "light": {
        "claude": {"agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium"},
        "codex": {"agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
        "antigravity": {"agent": "antigravity", "model": "gemini-4-neon", "effort": "medium"},
    },
}
ROLE_TIERS: dict[str, str] = {
    "worker": "deep",
    "reviewer": "deep",
    "researcher": "deep",
    "architect": "deep",
    "planner": "deep",
    "designer": "deep",
    "task-lead": "light",
}
QUOTA_SWITCH_THRESHOLD = 85

LAUNCH_ROLE_TO_TOKEN: dict[str, str] = {
    "task-lead": "urt",
    "researcher": "uri",
    "planner": "urp",
    "architect": "ura",
    "designer": "urd",
    "worker": "urw",
    "reviewer": "urr",
}
FOLLOWUP_ROLES = frozenset({"task-lead", "worker", "reviewer"})
DEFAULT_PLAYBOOKS: dict[str, tuple[str, ...]] = {
    "task-lead": ("ops/task-lead",),
    "researcher": ("research/investigate",),
    "architect": ("dev/architecture",),
    "designer": ("design/ui-design",),
    "reviewer": ("dev/review",),
}

DISCUSSION_CTX_HEADING_RE = re.compile(r"^[ \t]*#{1,4}[ \t]*(?:ここまでの経緯|これまでの経緯)", re.M)


def available_playbooks() -> dict[str, Path]:
    pdir = layout.ENGINE_ROOT / "playbooks"
    if not pdir.is_dir():
        return {}
    found: dict[str, Path] = {}
    for p in sorted(pdir.rglob("*.md")):
        if p.is_file():
            key = p.relative_to(pdir).with_suffix("").as_posix()
            found[key] = p
    return found


def _resolve_playbooks(role: str, requested: Optional[list[str]]) -> list[str]:
    raw = list(requested) if requested else list(DEFAULT_PLAYBOOKS.get(role, ()))
    seen: list[str] = []
    avail = available_playbooks()
    for name in raw:
        n = name.strip().replace("\\", "/")
        if n.endswith(".md"):
            n = n[:-3]
        if not n:
            continue
        if n in avail:
            canonical = n
        else:
            matches = [k for k in avail if k.rsplit("/", 1)[-1] == n]
            if len(matches) == 1:
                canonical = matches[0]
            elif len(matches) > 1:
                raise SystemExit(f"Ambiguous playbook: {n} (matches: {', '.join(matches)})")
            else:
                raise SystemExit(f"Unknown playbook: {n} (available: {', '.join(avail) or 'none'})")
        if canonical not in seen:
            seen.append(canonical)
    return seen


def _provider_used_percent(rl: dict[str, Any]) -> Optional[int]:
    if not isinstance(rl, dict) or rl.get("status") != "ok":
        return None
    vals = []
    for k in ("session", "weekly"):
        w = rl.get(k)
        if isinstance(w, dict) and isinstance(w.get("usedPercent"), (int, float)):
            vals.append(int(w["usedPercent"]))
    return max(vals) if vals else 0


def _provider_has_extra_usage(rl: dict[str, Any]) -> bool:
    if not isinstance(rl, dict) or rl.get("status") != "ok":
        return False
    extra = rl.get("extraUsage")
    if not isinstance(extra, dict) or extra.get("enabled") is not True:
        return False
    if extra.get("unlimited") is True:
        return True
    bal = extra.get("balance")
    return isinstance(bal, (int, float)) and bal > 0


def _provider_errored(rl: dict[str, Any]) -> bool:
    return isinstance(rl, dict) and bool(rl) and rl.get("status") not in (None, "ok")


def _provider_healthy(pct: Optional[int]) -> bool:
    """Only standard subscription quota (< threshold) counts as healthy; never auto-spend extraUsage."""
    return pct is not None and pct < QUOTA_SWITCH_THRESHOLD


def _would_spend_extra_usage(quota: dict[str, Any], vendor: str) -> bool:
    usage = quota.get("usage")
    if not isinstance(usage, dict):
        return False
    pct = usage.get(f"{vendor}UsedPercent")
    return bool(usage.get(f"{vendor}ExtraUsage")) and isinstance(pct, int) and pct >= 100


def _profile_flags(prof: dict[str, str]) -> str:
    return f"--agent {prof['agent']} --model {prof['model']} --effort {prof['effort']}"


def _profile_args(prof: dict[str, str]) -> list[str]:
    out = ["--agent", prof["agent"]]
    if prof.get("model"):
        out.extend(["--model", prof["model"]])
        # Orca CLI accepts `--effort` only when `--model` is also specified.
        if prof.get("effort"):
            out.extend(["--effort", prof["effort"]])
    return out


def _tier_profiles(tier: str) -> dict[str, dict[str, str]]:
    if tier not in MODEL_TIERS:
        raise SystemExit(f"Unknown model tier: {tier} (expected one of: {', '.join(MODEL_TIERS)})")
    return MODEL_TIERS[tier]


def _role_tier(role: str, prefer_reviewer: bool = False) -> str:
    if prefer_reviewer:
        return "deep"
    return ROLE_TIERS.get(role, DEFAULT_TIER)


def pick_worker_profile(
    rate_limits: Optional[dict[str, Any]] = None,
    prefer_opposite_of: Optional[str] = None,
    tier: str = DEFAULT_TIER,
) -> dict[str, Any]:
    """Select an agent profile from `tier` (`deep` or `light`) with 3-vendor quota fallback.

    Order: `claude` -> `codex` (when `claude` >= 85% or unavailable) -> `antigravity` (when both are constrained/unavailable).
    Also selects an opposite-vendor `reviewer` within the tier whenever another healthy vendor is available.
    """
    profiles = _tier_profiles(tier)
    if rate_limits is None:
        orca_bin = shutil.which("orca") if os.environ.get("FACTORY_ORCA_LIVE") != "0" else None
        if orca_bin:
            try:
                res = subprocess.run([orca_bin, "account", "list", "--json"], capture_output=True, text=True, check=False, timeout=15)
                if res.returncode == 0:
                    rate_limits = json.loads(res.stdout).get("result", {}).get("rateLimits", {})
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
                rate_limits = {}
    rate_limits = rate_limits or {}

    claude_rl = rate_limits.get("claude", {})
    codex_rl = rate_limits.get("codex", {})
    agy_rl = rate_limits.get("antigravity", {})
    claude_pct = _provider_used_percent(claude_rl)
    codex_pct = _provider_used_percent(codex_rl)
    agy_pct = _provider_used_percent(agy_rl)
    claude_extra = _provider_has_extra_usage(claude_rl)
    codex_extra = _provider_has_extra_usage(codex_rl)
    agy_extra = _provider_has_extra_usage(agy_rl)
    claude_healthy = _provider_healthy(claude_pct)
    codex_healthy = _provider_healthy(codex_pct)
    claude_err = _provider_errored(claude_rl)
    codex_err = _provider_errored(codex_rl)
    agy_err = _provider_errored(agy_rl)
    # Antigravity may not report quota percentages in every environment; treat absent non-error data as usable fallback.
    agy_healthy = _provider_healthy(agy_pct) if agy_pct is not None else not agy_err
    no_quota_data = (
        claude_pct is None
        and codex_pct is None
        and agy_pct is None
        and not claude_err
        and not codex_err
        and not agy_err
    )

    ask_user = False
    if no_quota_data or claude_healthy:
        chosen = "claude"
        reason = "default (claude)"
    elif codex_healthy:
        chosen = "codex"
        if claude_pct is not None:
            reason = f"claude at {claude_pct}% (>= {QUOTA_SWITCH_THRESHOLD}%), falling back to codex ({codex_pct}%)"
        else:
            reason = "claude quota unavailable, using codex"
    elif agy_healthy:
        chosen = "antigravity"
        agy_note = f" ({agy_pct}%)" if agy_pct is not None else ""
        if claude_pct is not None and codex_pct is not None:
            reason = (
                f"both claude ({claude_pct}%) and codex ({codex_pct}%) are near limit "
                f"(>= {QUOTA_SWITCH_THRESHOLD}%), falling back to antigravity{agy_note}"
            )
        else:
            reason = f"claude and codex are unavailable or near limit, falling back to antigravity{agy_note}"
    else:
        ask_user = True
        pct_by_vendor = {"claude": claude_pct, "codex": codex_pct, "antigravity": agy_pct}
        err_by_vendor = {"claude": claude_err, "codex": codex_err, "antigravity": agy_err}
        extra_by_vendor = {"claude": claude_extra, "codex": codex_extra, "antigravity": agy_extra}
        chosen = next(
            (v for v in VENDOR_PRIORITY if not err_by_vendor[v] and pct_by_vendor[v] is not None and pct_by_vendor[v] < 100),
            next(
                (v for v in VENDOR_PRIORITY if not err_by_vendor[v] and not extra_by_vendor[v]),
                next((v for v in VENDOR_PRIORITY if not err_by_vendor[v]), "claude"),
            ),
        )
        reason = (
            f"all vendors are unavailable or near limit (>= {QUOTA_SWITCH_THRESHOLD}%): "
            f"claude={claude_pct}%, codex={codex_pct}%, antigravity={agy_pct}%"
        )

    prof = dict(profiles[chosen])

    def _vendor_available_for_review(vendor: str) -> bool:
        if vendor == "claude":
            return no_quota_data or claude_healthy
        if vendor == "codex":
            return no_quota_data or codex_healthy
        if vendor == "antigravity":
            return no_quota_data or agy_healthy
        return vendor in profiles

    base_for_review = prefer_opposite_of if prefer_opposite_of in profiles else chosen
    rev_key = next(
        (v for v in VENDOR_PRIORITY if v in profiles and v != base_for_review and _vendor_available_for_review(v)),
        base_for_review if _vendor_available_for_review(base_for_review) else chosen,
    )
    rev = dict(profiles[rev_key])

    return {
        "tier": tier,
        "recommended": prof,
        "flags": _profile_flags(prof),
        "reviewer": rev,
        "reviewerFlags": _profile_flags(rev),
        "askUser": ask_user,
        "reason": reason,
        "usage": {
            "claudeUsedPercent": claude_pct,
            "codexUsedPercent": codex_pct,
            "antigravityUsedPercent": agy_pct,
            "claudeExtraUsage": claude_extra,
            "codexExtraUsage": codex_extra,
            "antigravityExtraUsage": agy_extra,
        },
    }


def _resolve_profile(
    role: str,
    prefer_reviewer: bool,
    agent_override: Optional[str],
    model_override: Optional[str],
    effort_override: Optional[str],
    task_rec: Optional[dict[str, Any]],
) -> tuple[str, dict[str, str]]:
    tier = _role_tier(role, prefer_reviewer)
    profiles = _tier_profiles(tier)
    if agent_override:
        if agent_override in profiles:
            prof = dict(profiles[agent_override])
        else:
            prof = {"agent": agent_override}
    else:
        worker_agent = str(task_rec.get("workerAgent") or "") if isinstance(task_rec, dict) else ""
        q = pick_worker_profile(prefer_opposite_of=worker_agent or None, tier=tier)
        prof = dict(q["reviewer"] if prefer_reviewer else q["recommended"])
        if _would_spend_extra_usage(q, prof["agent"]):
            raise SystemExit(
                f"Refusing to auto-launch `{prof['agent']}` because its standard quota is at 100% and would spend extraUsage "
                f"(pass `--agent {prof['agent']}` explicitly to override)."
            )

    if model_override:
        prof["model"] = model_override
    if effort_override:
        if not prof.get("model"):
            raise SystemExit("`--effort` requires `--model` (or an agent with a default model).")
        prof["effort"] = effort_override
    return tier, prof


def _read_text_or_file(value: str) -> str:
    p = Path(value)
    if p.is_file():
        return p.read_text(encoding="utf-8")
    return value


def _prepare_spec(
    token: str,
    raw_spec: str,
    playbooks: list[str],
    discussion_context: Optional[str],
    preview_section: Optional[str] = None,
) -> str:
    lines = raw_spec.strip().splitlines()
    # Validate any leading role token BEFORE inserting playbooks/headings so mismatches cannot slip through.
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is not None:
        existing_role = sessions.parse_role_token(lines[first_idx])
        if existing_role is not None:
            expected_role = sessions.ROLE_TOKENS[token]
            if existing_role != expected_role:
                raise SystemExit(f"Spec starts with role token for `{existing_role}`, expected `{expected_role}` ({token}).")
            lines = lines[first_idx + 1 :]
    body = "\n".join(lines).strip()

    if "planning/discussion" in playbooks:
        if not discussion_context or not discussion_context.strip():
            raise SystemExit("`--discussion-context` is required for `--playbook discussion` (pass a file path or summary of prior context).")
        ctx_text = _read_text_or_file(discussion_context).strip()
        if len(ctx_text) < 10:
            raise SystemExit("`--discussion-context` must be at least 10 characters of actual context.")
        if not DISCUSSION_CTX_HEADING_RE.search(body):
            ctx_block = f"## ここまでの経緯\n{ctx_text}"
            body = f"{ctx_block}\n\n{body}" if body else ctx_block

    avail = available_playbooks()
    pb_blocks: list[str] = []
    for pb in playbooks:
        pb_path = avail.get(pb)
        if not pb_path or not pb_path.is_file():
            continue
        pb_text = layout.render_engine_text(pb_path.read_text(encoding="utf-8")).strip()
        if not pb_text:
            continue
        marker = pb_text.splitlines()[0].split("（", 1)[0].strip()
        already = f'<playbook name="{pb}">' in body or (
            bool(marker)
            and any(
                ln.strip() == marker or ln.strip().startswith(f"{marker}（") or ln.strip().startswith(f"{marker}(")
                for ln in body.splitlines()
            )
        )
        if already:
            continue
        pb_blocks.append(f'<playbook name="{pb}">\n{pb_text}\n</playbook>')

    if pb_blocks:
        prefix = "\n\n".join(pb_blocks)
        body = f"{prefix}\n\n{body}" if body else prefix

    if preview_section:
        body = preview.inject_or_replace_preview_section(body, preview_section)

    return f"{token}\n{body}\n" if body else f"{token}\n"


def _format_session_title(prefix: str, base_title: str) -> str:
    if base_title.startswith((f"{prefix} ", f"{prefix}:", f"{prefix}：")):
        return base_title
    return f"{prefix} {base_title}"


def launch_session(
    repo: Path,
    role: str,
    playbooks: Optional[list[str]] = None,
    task_id: Optional[str] = None,
    title: Optional[str] = None,
    spec_text: Optional[str] = None,
    spec_file: Optional[str] = None,
    discussion_context: Optional[str] = None,
    agent: Optional[str] = None,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    worktree: Optional[str] = None,
    sandbox: Optional[str] = None,
    keep_open: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prepare the role-tagged & playbook-attached spec file and start a visible Orca session."""
    if role not in LAUNCH_ROLE_TO_TOKEN:
        raise SystemExit(f"Unsupported launch role: {role}")

    repo = layout.resolve_cli_repo(repo)
    autonomy = layout.autonomy_mode(layout.load_config(repo))
    token = LAUNCH_ROLE_TO_TOKEN[role]
    effective_playbooks = _resolve_playbooks(role, playbooks)
    is_review = role == "reviewer" or "dev/review" in effective_playbooks
    is_discussion = "planning/discussion" in effective_playbooks
    is_external_message = "planning/external-message" in effective_playbooks
    is_issue = "planning/issue" in effective_playbooks

    task_rec: Optional[dict[str, Any]] = None
    if role in ("worker", "designer"):
        if not task_id:
            raise SystemExit(f"`--task` is required for `--role {role}`.")
        task_rec = tasks.load_tasks(repo).get(task_id)
        if not task_rec:
            raise SystemExit(f"Unknown task: {task_id}")
    elif task_id:
        task_rec = tasks.load_tasks(repo).get(task_id)
        if not task_rec:
            raise SystemExit(f"Unknown task: {task_id}")

    raw_spec = ""
    if spec_file:
        sp = Path(spec_file)
        if not sp.is_file():
            raise SystemExit(f"Spec file not found: {sp}")
        raw_spec = sp.read_text(encoding="utf-8")
    elif spec_text:
        raw_spec = spec_text
    else:
        raise SystemExit(f"Provide `--spec-file` or `--spec` for `--role {role}`.")

    preview_section = preview.format_launch_preview_section(task_rec)
    final_spec = _prepare_spec(token, raw_spec, effective_playbooks, discussion_context, preview_section=preview_section)
    tier, prof = _resolve_profile(role, is_review, agent, model, effort, task_rec)

    if role == "task-lead":
        base_title = title or (task_rec["title"] if task_rec else (task_id or "タスク"))
        effective_title = _format_session_title("Lead", base_title)
        effective_keep_open = keep_open
    elif role == "designer":
        base_title = title or (task_rec["title"] if task_rec else (task_id or "デザイン"))
        effective_title = _format_session_title("Design", base_title)
        effective_keep_open = keep_open if autonomy == "auto" else True
    elif is_discussion:
        base_title = title or "議論"
        effective_title = _format_session_title("Discuss", base_title)
        effective_keep_open = True
    elif is_external_message:
        base_title = title or "返信"
        effective_title = _format_session_title("Reply", base_title)
        effective_keep_open = True
    elif is_review:
        base_title = title or (task_rec["title"] if task_rec else (task_id or "対象"))
        effective_title = _format_session_title("Review", base_title)
        effective_keep_open = keep_open
    elif is_issue:
        base_title = title or (task_rec["title"] if task_rec else "起票")
        effective_title = _format_session_title("Issue", base_title)
        effective_keep_open = keep_open
    elif role == "worker":
        base_title = title or (task_rec["title"] if task_rec else (task_id or "実装"))
        effective_title = _format_session_title("Worker", base_title)
        effective_keep_open = keep_open
    elif role == "researcher":
        base_title = title or (task_rec["title"] if task_rec else (task_id or "調査"))
        effective_title = _format_session_title("Research", base_title)
        effective_keep_open = keep_open
    elif role == "architect":
        base_title = title or (task_rec["title"] if task_rec else (task_id or "設計"))
        effective_title = _format_session_title("Architect", base_title)
        effective_keep_open = keep_open
    elif role == "planner":
        base_title = title or (task_rec["title"] if task_rec else (task_id or "計画"))
        effective_title = _format_session_title("Plan", base_title)
        effective_keep_open = keep_open
    else:
        effective_title = title or (task_rec["title"] if task_rec else role)
        effective_keep_open = keep_open

    if worktree and sandbox:
        raise SystemExit("Cannot specify both `--worktree` and `--sandbox`.")

    if sandbox:
        sb_rec = tasks.load_sandboxes(repo).get(sandbox)
        if not sb_rec:
            raise SystemExit(f"Unknown sandbox: {sandbox}")
        sb_path_raw = sb_rec.get("worktreePath")
        if not sb_path_raw or not Path(sb_path_raw).is_dir():
            raise SystemExit(f"Sandbox worktree directory not found for `{sandbox}`: {sb_path_raw or '(missing)'}")
        wt_arg = f"path:{Path(sb_path_raw).resolve()}"
    elif worktree:
        wt_arg = worktree
    elif task_rec and role != "task-lead":
        if task_rec.get("orcaWorktreeId"):
            wt_arg = f"id:{task_rec['orcaWorktreeId']}"
        elif task_rec.get("worktreePath"):
            wt_arg = f"path:{task_rec['worktreePath']}"
        else:
            wt_arg = "current"
    else:
        wt_arg = "current"

    tdir = layout.tmp_dir(repo) or Path(f"/tmp/factory/{repo.name}")
    tdir.mkdir(parents=True, exist_ok=True)
    pb_tag = f"-{'_'.join(p.replace('/', '-') for p in effective_playbooks)}" if effective_playbooks else ""
    out_spec = tdir / f"launch-{role}{pb_tag}-{task_id or uuid.uuid4().hex[:6]}.md"
    if spec_file and os.path.realpath(spec_file) == os.path.realpath(str(out_spec)):
        out_spec = tdir / f"launch-{role}{pb_tag}-{task_id or 'spec'}-{uuid.uuid4().hex[:6]}.md"
    out_spec.write_text(final_spec, encoding="utf-8")

    orca_bin = shutil.which("orca") or "orca"
    cmd: list[str] = [
        orca_bin,
        "orchestration",
        "worker-start",
        "--environment",
        "local",
        "--worktree",
        wt_arg,
    ]
    if effective_keep_open:
        cmd.append("--keep-open")
    cmd.extend(_profile_args(prof))
    cmd.extend(["--task-title", effective_title, "--spec-file", str(out_spec), "--json"])

    info: dict[str, Any] = {
        "role": role,
        "playbooks": effective_playbooks,
        "token": token,
        "tier": tier,
        "profile": prof,
        "worktree": wt_arg,
        **({"sandbox": sandbox} if sandbox else {}),
        "title": effective_title,
        "keepOpen": effective_keep_open,
        "specFile": str(out_spec),
        "command": cmd,
        **({"preview": task_rec["preview"]} if isinstance(task_rec, dict) and isinstance(task_rec.get("preview"), dict) else {}),
    }
    if dry_run:
        info["spec"] = final_spec
        return info

    if not shutil.which("orca"):
        raise SystemExit("`orca` CLI not found on PATH.")

    if role in FOLLOWUP_ROLES and task_id:
        prev_dispatch = tasks.get_task_dispatch(repo, task_id, role)
        if prev_dispatch:
            info["releasedPreviousDispatch"] = _release_worker(orca_bin, prev_dispatch, repo)

    res = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise SystemExit(f"orca orchestration worker-start failed: {(res.stderr or res.stdout).strip()[:400]}")

    if role == "worker" and task_id:
        tasks.record_worker_agent(repo, task_id, prof["agent"])

    try:
        orca_out = json.loads(res.stdout)
        info["orca"] = orca_out
    except json.JSONDecodeError:
        orca_out = None
        info["stdout"] = res.stdout.strip()

    dispatch_id = _extract_dispatch_id(orca_out)
    if role in FOLLOWUP_ROLES and task_id and dispatch_id and not sandbox:
        tasks.record_task_dispatch(repo, task_id, role, dispatch_id)
        info["dispatchId"] = dispatch_id
    elif dispatch_id:
        info["dispatchId"] = dispatch_id

    return info


def _extract_dispatch_id(orca_out: Any) -> Optional[str]:
    if not isinstance(orca_out, dict):
        return None
    result_obj = orca_out.get("result") if isinstance(orca_out.get("result"), dict) else orca_out
    raw = result_obj.get("dispatchId")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _release_worker(orca_bin: str, dispatch_id: str, cwd: Path) -> dict[str, Any]:
    """Best-effort release of a previous settled worker before a fresh same-role launch."""
    try:
        res = subprocess.run(
            [orca_bin, "orchestration", "worker-release", "--dispatch", dispatch_id, "--json"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"dispatchId": dispatch_id, "released": False, "error": str(exc)}
    detail: Any = None
    try:
        detail = json.loads(res.stdout)
    except json.JSONDecodeError:
        detail = (res.stderr or res.stdout).strip()[:300]
    return {"dispatchId": dispatch_id, "released": res.returncode == 0, "detail": detail}


def _prepare_followup_spec(token: str, raw_spec: str, preview_section: Optional[str] = None) -> str:
    lines = raw_spec.strip().splitlines()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is None:
        raise SystemExit("Follow-up spec must not be empty.")
    existing_role = sessions.parse_role_token(lines[first_idx])
    if existing_role is not None:
        expected_role = sessions.ROLE_TOKENS[token]
        if existing_role != expected_role:
            raise SystemExit(f"Spec starts with role token for `{existing_role}`, expected `{expected_role}` ({token}).")
        lines = lines[first_idx + 1 :]
    body = "\n".join(lines).strip()
    if not body:
        raise SystemExit("Follow-up spec body must not be empty.")
    if preview_section:
        body = preview.inject_or_replace_preview_section(body, preview_section)
    # Leading role token is a no-op on already-declared sessions and preserves RBAC if Orca falls back to a fresh session.
    return f"{token}\n{body}\n"


def followup_session(
    repo: Path,
    role: str,
    task_id: str,
    spec_text: Optional[str] = None,
    spec_file: Optional[str] = None,
    subject: Optional[str] = None,
    dispatch_id: Optional[str] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send a same-context follow-up instruction to an existing task `task-lead`, `worker`, or `reviewer` dispatch."""
    if role not in FOLLOWUP_ROLES:
        raise SystemExit(f"Unsupported followup role: {role} (expected one of: {', '.join(sorted(FOLLOWUP_ROLES))})")

    repo = layout.resolve_cli_repo(repo)
    task_rec = tasks.load_tasks(repo).get(task_id)
    if not task_rec:
        raise SystemExit(f"Unknown task: {task_id}")
    if task_rec.get("status") in tasks.CLOSED_STATUSES:
        raise SystemExit(f"Task `{task_id}` is already `{task_rec.get('status')}`.")

    target_dispatch = (dispatch_id or "").strip() or tasks.get_task_dispatch(repo, task_id, role)
    if not target_dispatch:
        raise SystemExit(
            f"No previous `{role}` dispatch recorded for task `{task_id}`. "
            f'Start a fresh session with `{layout.GIT_BIN} launch --repo "{repo}" --role {role} --task {task_id} --spec-file <path>`.'
        )

    if spec_file:
        sp = Path(spec_file)
        if not sp.is_file():
            raise SystemExit(f"Spec file not found: {sp}")
        raw_spec = sp.read_text(encoding="utf-8")
    elif spec_text:
        raw_spec = spec_text
    else:
        raise SystemExit(f"Provide `--spec-file` or `--spec` for `followup --role {role}`.")

    token = LAUNCH_ROLE_TO_TOKEN[role]
    preview_section = preview.format_launch_preview_section(task_rec)
    final_spec = _prepare_followup_spec(token, raw_spec, preview_section=preview_section)
    role_label = {"task-lead": "タスクリード", "worker": "ワーカー", "reviewer": "レビュアー"}.get(role, role)
    effective_subject = (subject or "").strip() or f"追指示（{role_label}）：{task_rec.get('title') or task_id}"

    tdir = layout.tmp_dir(repo) or Path(f"/tmp/factory/{repo.name}")
    tdir.mkdir(parents=True, exist_ok=True)
    out_spec = tdir / f"followup-{role}-{task_id}.md"
    if spec_file and os.path.realpath(spec_file) == os.path.realpath(str(out_spec)):
        out_spec = tdir / f"followup-{role}-{task_id}-{uuid.uuid4().hex[:6]}.md"
    out_spec.write_text(final_spec, encoding="utf-8")

    orca_bin = shutil.which("orca") or "orca"
    cmd: list[str] = [
        orca_bin,
        "orchestration",
        "send",
        "--to",
        f"dispatch:{target_dispatch}",
        "--subject",
        effective_subject,
        "--body-file",
        str(out_spec),
        "--json",
    ]
    info: dict[str, Any] = {
        "role": role,
        "taskId": task_id,
        "token": token,
        "targetDispatchId": target_dispatch,
        "subject": effective_subject,
        "specFile": str(out_spec),
        "command": cmd,
        **({"preview": task_rec["preview"]} if isinstance(task_rec, dict) and isinstance(task_rec.get("preview"), dict) else {}),
    }
    if dry_run:
        info["spec"] = final_spec
        return info

    if not shutil.which("orca"):
        raise SystemExit("`orca` CLI not found on PATH.")
    res = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, check=False)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()[:400]
        raise SystemExit(
            f"orca orchestration send failed for `{target_dispatch}`: {detail}\n"
            f'If the session can no longer be resumed, start fresh with `{layout.GIT_BIN} launch --repo "{repo}" --role {role} --task {task_id} --spec-file <path>`.'
        )

    try:
        orca_out = json.loads(res.stdout)
        info["orca"] = orca_out
    except json.JSONDecodeError:
        orca_out = None
        info["stdout"] = res.stdout.strip()

    new_dispatch = _extract_dispatch_id(orca_out) or target_dispatch
    tasks.record_task_dispatch(repo, task_id, role, new_dispatch)
    info["dispatchId"] = new_dispatch
    return info
