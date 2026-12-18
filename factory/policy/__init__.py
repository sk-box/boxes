"""Role × action permission policy for PreToolUse.

Public surface:
- `PolicyContext`
- `decide_pre_tool_use`
- `check_write_path`, `check_concierge_read_path`, `find_markdown_bold`
"""

from __future__ import annotations

from typing import Optional

from factory import layout
from factory.agents import Event, Verdict
from factory.policy.paths import (
    PolicyContext,
    check_concierge_read_path,
    check_patch_paths,
    check_write_path,
    inline_visual_error,
    is_orca_inline_visual_skill,
)
from factory.policy.shell import check_shell
from factory.policy.style import (
    check_patch_markdown_bold,
    check_reply_style,
    check_write_markdown_bold,
    find_markdown_bold,
)

WRITE_TOOLS = frozenset(
    {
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
)
READ_TOOLS = frozenset({"read_file", "read", "view_file", "view_file_outline", "view_code_item"})
SHELL_TOOLS = frozenset({"run_command", "bash", "shell", "exec"})
HIDDEN_SUBAGENT_TOOLS = frozenset({"invoke_subagent", "run_workflow", "swarm", "task", "agent"})

__all__ = [
    "PolicyContext",
    "check_concierge_read_path",
    "check_reply_style",
    "check_write_path",
    "decide_pre_tool_use",
    "find_markdown_bold",
]


def decide_pre_tool_use(event: Event, ctx: PolicyContext) -> Verdict:
    name = event.tool_name
    err: Optional[tuple[str, str]] = None

    if name in HIDDEN_SUBAGENT_TOOLS and ctx.role is not None:
        if ctx.role == "concierge":
            alt = f'Spawn a visible Orca session via `{layout.GIT_BIN} launch --repo "{ctx.main_repo}" --role task-lead|researcher|planner|architect|designer|worker|reviewer [--playbook <name>] ...`.'
        elif ctx.role == "task-lead":
            alt = f'Spawn a visible Orca helper via `{layout.GIT_BIN} launch --repo "{ctx.main_repo}" --role researcher|planner|architect|designer|worker|reviewer [--playbook <name>] ...`.'
        else:
            alt = "Do not spawn hidden subagents; finish your scoped task and report back to your coordinator."
        err = ("VISIBILITY", f"[VISIBILITY:{ctx.role_label}] Hidden subagent tool `{name}` is disabled so all delegated sessions stay visible in Orca. Alternative: {alt}")
    elif name in WRITE_TOOLS:
        for p in event.target_paths:
            err = check_write_path(p, ctx)
            if err:
                break
        if not err:
            err = check_write_markdown_bold(event.target_paths, event.tool_args, ctx)
    elif name in READ_TOOLS:
        for p in event.target_paths:
            if is_orca_inline_visual_skill(p):
                err = inline_visual_error(p, ctx)
                break
        if not err and ctx.role in ("concierge", "task-lead"):
            for p in event.target_paths:
                err = check_concierge_read_path(p, ctx)
                if err:
                    break
    elif name == "apply_patch":
        patch_text = str(event.tool_args.get("command") or "")
        err = check_patch_paths(patch_text, ctx) or check_patch_markdown_bold(patch_text, ctx)
    elif name in SHELL_TOOLS:
        cmd = event.shell_command
        if cmd.strip():
            err = check_patch_paths(cmd, ctx) or check_patch_markdown_bold(cmd, ctx) or check_shell(cmd, ctx)

    if not err:
        return Verdict(allow=True)
    return Verdict(allow=False, code=err[0], reason=err[1])
