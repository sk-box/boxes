"""Role × action permission policy for PreToolUse.

Hides:
- Which tools are write tools, shell tools, and hidden subagent tools
- Path rules for protected wiring, `.factory/` state, `docs_dir`, worktree boundaries, and managed repos
- Shell command checks (destructive safety, git/gh gates, blocking raw `orca orchestration worker-start`,
  and redirection target validation)
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from factory import layout
from factory.agents import Event, Verdict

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
SHELL_TOOLS = frozenset({"run_command", "bash", "shell", "exec"})
HIDDEN_SUBAGENT_TOOLS = frozenset({"invoke_subagent", "run_workflow", "swarm", "task", "agent"})

GIT_READONLY = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "rev-parse",
        "rev-list",
        "merge-base",
        "ls-files",
        "ls-tree",
        "ls-remote",
        "cat-file",
        "for-each-ref",
        "shortlog",
        "diff-tree",
        "blame",
        "grep",
        "describe",
        "check-ignore",
    }
)
GIT_BRANCH_READONLY_FLAGS = frozenset(
    {"-a", "--all", "-r", "--remotes", "-l", "--list", "-v", "-vv", "--show-current", "--contains", "--merged", "--no-merged"}
)
GH_READONLY = frozenset({"status", "auth status", "pr view", "pr list", "pr diff", "pr checks", "issue view", "issue list", "repo view"})
ORCA_SPAWN_SUBCMDS = frozenset({"worktree", "agent", "orchestration"})
ORCA_ORCH_REPORT_SUBCMDS = frozenset({"send", "ask", "reply", "worker-done", "inbox", "check", "worker-show", "worker-list", "task-list"})

DANGEROUS_PATTERNS = (
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\b\s+(?:/(?:\s|$|\*)|~(?:/|\s|$)|\$HOME(?:/|\s|$)|/\*)",
    r"\bgit\s+push\b.*(--force|-f\b|--force-with-lease)",
    r"\bgit\s+reset\s+--hard\b",
    r"\bgit\s+clean\s+-[a-zA-Z]*f[a-zA-Z]*d\b",
    r"\bgit\s+branch\s+-D\b",
)

PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", re.M)
SUBSHELL_RE = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")
REDIRECT_RE = re.compile(r"(?:^|\s)(?:[0-9]*)(>>?)\s*([^\s;&|=<>()]+)")
HEREDOC_DELIM_RE = re.compile(r"(-?)\s*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\([^\s;&|()<>]+)|([A-Za-z_][A-Za-z0-9_.-]*))")
ASSIGN_RE = re.compile(r"(?:^|[\s;&|(])([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;&|)]*)")


@dataclass(frozen=True)
class PolicyContext:
    role: Optional[str]  # "concierge" | "side" | "worker" | "git" | None (undeclared)
    main_repo: Path
    worktree_root: Path
    allowed_root: Path
    docs_dir: Path
    tmp_dir: Path
    scratch_dirs: tuple[str, ...]
    protected_branches: tuple[str, ...]
    cwd: str

    @property
    def role_label(self) -> str:
        return self.role or "unassigned"


def _needs_a_worker(resolved: str, ctx: PolicyContext) -> Optional[str]:
    """Why this path is off-limits for the concierge, or None when the concierge may edit it."""
    if layout.is_within(resolved, layout.ENGINE_ROOT):
        return "工場そのもののファイルは、工場を保守するセッションが直す"
    top, main_checkout = layout.resolve_repo(os.path.dirname(resolved))
    if not top or not main_checkout:
        return None
    if not layout.config_path(main_checkout).is_file():
        return None  # a repo the factory does not manage
    try:
        ignored = subprocess.run(["git", "-C", str(top), "check-ignore", "-q", resolved], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ignored = False
    if ignored:
        return None
    mine = os.path.realpath(str(main_checkout)) == os.path.realpath(str(ctx.main_repo))
    return "リポが追跡するソースは、ワーカー・レビュー・コミットを通す" if mine else "ほかの工場リポのソースは、そのリポの窓口の担当"


def check_write_path(raw_path: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    role = ctx.role
    label = ctx.role_label
    resolved = os.path.realpath(raw_path if os.path.isabs(raw_path) else os.path.join(ctx.cwd or os.getcwd(), raw_path))

    # 1. Protected factory wiring files (no declared non-git session edits these by hand)
    if role not in ("git", None):
        norm = resolved.replace("\\", "/")
        for prot in layout.PROTECTED_PATHS:
            if norm.endswith("/" + prot):
                return ("RBAC", f"[RBAC:{label}] Protected harness file cannot be modified: {prot}. Alternative: leave harness files untouched.")

    # 2. Well-defined factory document folder (checked before `.factory/` because default docs_dir is `.factory/work`)
    if layout.is_within(resolved, ctx.docs_dir):
        if role is None or layout.is_allowed_doc(resolved, ctx.docs_dir):
            return None
        return (
            "RBAC",
            f"[RBAC:{label}] 作業フォルダ `{ctx.docs_dir}` に置けるのは決まった工場ファイルだけ（{resolved}）。"
            f"Alternative: 置いてよいのは `handoff.md`、`decisions/<主題>.md`、`active/<task>/{{spec.md,spec.html,review.md,draft.md,report.md}}` のみ。"
            f"Git 依頼文・起動用 spec・試作スクリプト・中間 JSON/HTML は一時置き場 `{ctx.tmp_dir}` に書く。",
        )

    # 3. Every agent's own scratch area & `/tmp/factory/<repo>`
    if any(layout.is_within(resolved, d) for d in ctx.scratch_dirs):
        return None

    # 4. `.factory/` is reserved for factory state files (except `.factory/project-rule.md`)
    for root in {ctx.worktree_root, ctx.main_repo}:
        fdir = os.path.realpath(os.path.join(str(root), ".factory"))
        if layout.is_within(resolved, fdir):
            if resolved == os.path.realpath(str(layout.project_rule_path(ctx.main_repo))):
                return None
            return (
                "RBAC",
                f"[RBAC:{label}] `.factory/` は工場の状態ファイル専用で、書き込めない（{resolved}）。"
                f"Alternative: 書類（spec・調査・レビュー・引き継ぎ）は作業フォルダ `{ctx.docs_dir}` に書く。"
                f"このリポにしかない決まりだけは `.factory/{layout.REPO_RULES}` に書ける。",
            )

    if role is None:
        return None

    # 5. Role-specific boundaries
    if role == "worker":
        if not layout.is_within(resolved, ctx.allowed_root):
            return ("RBAC", f"[RBAC:worker] Path outside assigned worktree: {resolved}. Alternative: edit only files under {ctx.allowed_root}.")
        return None

    if role == "concierge":
        why = _needs_a_worker(resolved, ctx)
        if why:
            return (
                "RBAC",
                f"[RBAC:concierge] {why}（{resolved}）。Alternative: 実装はワーカーに渡す（`factory-git start`）。"
                "リポが追跡していないファイルと、リポの外のファイルは窓口が自分で編集できる。",
            )
        return None

    if role in ("side", "git"):
        return (
            "RBAC",
            f"[RBAC:{role}] Source code editing is prohibited for `{role}` ({resolved}). "
            f"Alternative: Write notes/specs only in the work folder (`{ctx.docs_dir}`) or `{ctx.tmp_dir}`.",
        )

    return None


def _check_patch_paths(text: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    if "*** Begin Patch" not in text:
        return None
    for path in PATCH_PATH_RE.findall(text):
        err = check_write_path(path, ctx)
        if err:
            return err
    return None


def _split_unquoted_chains(cmd: str) -> list[str]:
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


def _heredoc_delims_on_line(line: str) -> list[tuple[str, bool]]:
    found: list[tuple[str, bool]] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and not in_double and line[i : i + 2] == "<<" and line[i : i + 3] != "<<<":
            m = HEREDOC_DELIM_RE.match(line, i + 2)
            if m:
                delim = next((g for g in m.groups()[1:] if g), "")
                if delim:
                    found.append((delim, m.group(1) == "-"))
                    i = m.end()
                    continue
        i += 1
    return found


def _strip_heredoc_bodies(cmd: str) -> str:
    if "<<" not in cmd:
        return cmd
    out: list[str] = []
    pending: list[tuple[str, bool]] = []
    for line in cmd.splitlines(keepends=True):
        if pending:
            delim, strip_tabs = pending[0]
            body_line = line.rstrip("\r\n")
            if strip_tabs:
                body_line = body_line.lstrip("\t")
            if body_line == delim:
                pending.pop(0)
            continue
        out.append(line)
        pending.extend(_heredoc_delims_on_line(line))
    return "".join(out)


def _command_segments(cmd: str) -> list[str]:
    out: list[str] = []
    queue = [cmd]
    while queue:
        cur = _strip_heredoc_bodies(queue.pop(0))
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


def _expand_vars(target: str, cmd: str) -> str:
    if "$" not in target:
        return target
    known = {**os.environ, **{m.group(1): m.group(2).strip("\"'") for m in ASSIGN_RE.finditer(cmd)}}
    for _ in range(3):
        target = re.sub(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", lambda m: known.get(m.group(1), m.group(0)), target)
    return target


def _check_shell(cmd: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    role = ctx.role
    label = ctx.role_label
    can_git_write = role in ("git", None)
    can_orca_spawn = role in ("concierge", "git", None)

    for pat in DANGEROUS_PATTERNS:
        if re.search(pat, cmd):
            return ("SAFETY", f"[SAFETY:{label}] Destructive command blocked. Alternative: use a non-destructive command or ask the user explicitly.")

    for seg in _command_segments(cmd):
        toks = _tokens(seg)
        if not toks:
            continue
        exe = os.path.basename(toks[0])

        if exe == "git":
            sub, rest = _git_subcmd_and_rest(toks)
            if sub == "push" and ctx.protected_branches:
                for pb in ctx.protected_branches:
                    if any(t == pb or t.endswith(f":{pb}") for t in toks[2:]):
                        return (
                            "SAFETY",
                            f"[SAFETY:{label}] Direct push to protected branch `{pb}` is blocked. "
                            "Alternative: push to a feature branch and open a PR after explicit approval.",
                        )
            if not _is_git_readonly(sub, rest) and not can_git_write:
                return (
                    "GIT-GATE",
                    f"[GIT-GATE:{label}] `git {sub}` is restricted to the resident Git/GitHub session (ROLE=git). "
                    "Alternative: use read-only git (`git status`, `git diff`, `git log`, `git worktree list`, `git branch --show-current`) "
                    "or delegate write operations to the resident Git session via `orca orchestration send` (never ask the human to copy-paste commands).",
                )

        if exe == "gh":
            s1 = toks[1] if len(toks) > 1 else ""
            pair = f"{s1} {toks[2]}".strip() if len(toks) > 2 else s1
            if s1 not in GH_READONLY and pair not in GH_READONLY and not can_git_write:
                return (
                    "GIT-GATE",
                    f"[GIT-GATE:{label}] `gh {pair}` is restricted to the resident Git/GitHub session (ROLE=git). "
                    "Alternative: delegate `gh issue` / `gh pr` write operations to the resident Git session via `orca orchestration send`.",
                )

        if exe in ("orca", "orca-dev"):
            sub = toks[1] if len(toks) > 1 else ""
            sub2 = toks[2] if len(toks) > 2 else ""
            is_report = sub == "orchestration" and sub2 in ORCA_ORCH_REPORT_SUBCMDS
            if sub in ORCA_SPAWN_SUBCMDS and not is_report and not can_orca_spawn:
                cmd_label = f"orca {sub} {sub2}".strip()
                return (
                    "RBAC",
                    f"[RBAC:{label}] `{cmd_label}` is prohibited for `{label}`. "
                    "Alternative: use `orca orchestration send` / `ask` / `reply` to report back to the concierge.",
                )
            if role is not None and sub == "orchestration" and sub2 == "worker-start":
                return (
                    "LAUNCH-GATE",
                    f"[LAUNCH-GATE:{label}] Do not invoke raw `orca orchestration worker-start` directly. "
                    f"Alternative: use `{layout.GIT_BIN} launch --repo \"{ctx.main_repo}\" --role worker|review|side|discussion|git ...` "
                    "so the role token, opposite-vendor reviewer, and discussion context are wired deterministically.",
                )

        for m in REDIRECT_RE.finditer(_strip_quoted_literals(seg)):
            target = _expand_vars(m.group(2).strip("'\""), cmd)
            if "$" in target:
                continue
            if target in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "&1", "&2") or target.startswith("/dev/fd/") or target.endswith(":"):
                continue
            err = check_write_path(target, ctx)
            if err:
                return err[0], f"{err[1]} (shell redirection)"

    return None


def decide_pre_tool_use(event: Event, ctx: PolicyContext) -> Verdict:
    name = event.tool_name
    err: Optional[tuple[str, str]] = None

    if name in HIDDEN_SUBAGENT_TOOLS and ctx.role is not None:
        alt = (
            f"Spawn a visible Orca session via `{layout.GIT_BIN} launch --repo \"{ctx.main_repo}\" --role side|discussion|worker|review ...`."
            if ctx.role == "concierge"
            else "Do not spawn hidden subagents; finish your scoped task and report back to the concierge."
        )
        err = ("VISIBILITY", f"[VISIBILITY:{ctx.role_label}] Hidden subagent tool `{name}` is disabled so all delegated sessions stay visible in Orca. Alternative: {alt}")
    elif name in WRITE_TOOLS:
        for p in event.target_paths:
            err = check_write_path(p, ctx)
            if err:
                break
    elif name == "apply_patch":
        err = _check_patch_paths(str(event.tool_args.get("command") or ""), ctx)
    elif name in SHELL_TOOLS:
        cmd = event.shell_command
        if cmd.strip():
            err = _check_patch_paths(cmd, ctx) or _check_shell(cmd, ctx)

    if not err:
        return Verdict(allow=True)
    return Verdict(allow=False, code=err[0], reason=err[1])
