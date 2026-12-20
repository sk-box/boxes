"""Shell command parsing and safety/git/gh/orca/factory-git policy gates."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from typing import Optional

from factory import layout, sessions
from factory.policy.paths import (
    PolicyContext,
    check_write_path,
    inline_visual_error,
    is_orca_chat_scratch,
    is_orca_inline_visual_skill,
)
from factory.policy.style import (
    check_gh_markdown_bold,
    expand_vars,
    extract_heredoc_bodies,
    find_markdown_bold,
    is_markdown_path,
    markdown_bold_error,
    strip_heredoc_bodies,
)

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
    {"-a", "--all", "-r", "--remotes", "-l", "--list", "-v", "-vv", "--verbose", "--show-current", "-i", "--ignore-case", "--no-color", "--no-column", "--no-abbrev"}
)
GIT_BRANCH_READONLY_OPT_VAL_FLAGS = frozenset({"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--color", "--column", "--abbrev"})
GIT_BRANCH_READONLY_REQ_VAL_FLAGS = frozenset({"--sort", "--format"})
GIT_REMOTE_READONLY_SUBCMDS = frozenset({"get-url", "show"})

GH_READONLY = frozenset(
    {
        "status",
        "auth status",
        "pr view",
        "pr list",
        "pr diff",
        "pr checks",
        "pr status",
        "issue view",
        "issue list",
        "issue status",
        "label list",
        "repo view",
        "repo list",
        "release view",
        "release list",
        "run view",
        "run list",
        "workflow view",
        "workflow list",
        "search issues",
        "search prs",
        "search repos",
        "search code",
        "search commits",
    }
)
GH_API_READONLY_VAL_FLAGS = frozenset({"--cache", "-H", "--header", "--hostname", "-q", "--jq", "-p", "--preview", "-t", "--template"})
GH_API_READONLY_BOOL_FLAGS = frozenset({"--allow-escape-sequences", "-i", "--include", "--paginate", "--silent", "--slurp", "--verbose", "-h", "--help"})
GH_API_FIELD_FLAGS = frozenset({"-f", "--raw-field", "-F", "--field"})

SHELL_FILE_WRITE_EXES = frozenset({"cp", "mv", "tee", "install", "ln", "touch", "mkdir"})
SHELL_SCRIPT_EXES = frozenset({"node", "ruby", "perl"})
ORCA_SPAWN_SUBCMDS = frozenset({"worktree", "agent", "orchestration"})
ORCA_ORCH_REPORT_SUBCMDS = frozenset({"send", "ask", "reply", "worker-done", "inbox", "check", "worker-show", "worker-list", "task-list"})
ORCA_TASK_UPDATE_NOTE_VAL_FLAGS = frozenset(
    {"--note", "--note-file", "--from", "--dispatch-capability", "--retry-request", "--environment", "--pairing-code"}
)
ORCA_TASK_UPDATE_NOTE_BOOL_FLAGS = frozenset({"--json", "--full", "--help"})

FGIT_READONLY_SUBCMDS = frozenset({"status", "quota", "sandbox list", "preview url", "preview env"})
FGIT_ORCH_SUBCMDS = frozenset({"launch", "followup", "close-session"})
FGIT_TASK_LEAD_WRITE_SUBCMDS = frozenset(
    {"start", "finish", "push", "rebase", "pr create", "pr edit", "sandbox create", "sandbox rm", "sandbox prune", "preview sync"}
)
FGIT_CONCIERGE_WRITE_SUBCMDS = frozenset({"init", "close", "sandbox create", "sandbox rm", "sandbox prune", "preview sync"})
FGIT_GIT_WRITE_SUBCMDS = FGIT_TASK_LEAD_WRITE_SUBCMDS | FGIT_CONCIERGE_WRITE_SUBCMDS

SUBSHELL_RE = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")
SEGMENT_SEPS = frozenset({"&&", "||", ";", "|", "|&", "&", "(", ")", "\n"})
REDIRECT_OPS = frozenset({">", ">>", "&>", "&>>", ">|"})


def _shlex_tokens(text: str) -> list[str]:
    """Tokenize a shell snippet with POSIX quote handling and operator splitting."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|<>()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return text.split()


def _parse_command_segments(cmd: str) -> list[tuple[list[str], list[str]]]:
    """Return `[(cmd_tokens, redirect_targets), ...]` across chains, newlines, and subshells."""
    segments: list[tuple[list[str], list[str]]] = []
    queue = [cmd]
    while queue:
        cur = strip_heredoc_bodies(queue.pop(0))
        for m in SUBSHELL_RE.finditer(cur):
            inner = m.group(1) or m.group(2)
            if inner:
                queue.append(inner)

        raw_tokens = _shlex_tokens(cur)
        cur_cmd: list[str] = []
        cur_redirects: list[str] = []
        i = 0
        n = len(raw_tokens)
        while i < n:
            tok = raw_tokens[i]
            if tok in SEGMENT_SEPS or all(c in "\n;" for c in tok):
                if cur_cmd or cur_redirects:
                    segments.append((cur_cmd, cur_redirects))
                    cur_cmd, cur_redirects = [], []
                i += 1
                continue
            if tok in REDIRECT_OPS:
                if i + 1 < n:
                    nxt = raw_tokens[i + 1]
                    if nxt == "&" and i + 2 < n:
                        i += 3  # e.g. `2> & 1`
                        continue
                    cur_redirects.append(nxt)
                    i += 2
                    continue
                i += 1
                continue
            if tok == ">&":
                if i + 1 < n:
                    nxt = raw_tokens[i + 1]
                    if not (nxt.isdigit() or nxt == "-"):
                        cur_redirects.append(nxt)
                    i += 2
                    continue
                i += 1
                continue
            if tok in ("<", "<<", "<<<", "<&"):
                i += 2 if i + 1 < n else 1
                continue
            # Drop standalone fd number directly preceding a redirect operator (e.g. `2` before `>`).
            if tok.isdigit() and i + 1 < n and raw_tokens[i + 1] in (REDIRECT_OPS | {">&", "<", "<&"}):
                i += 1
                continue
            cur_cmd.append(tok)
            i += 1
        if cur_cmd or cur_redirects:
            segments.append((cur_cmd, cur_redirects))
    return segments


def _strip_cmd_prefixes(toks: list[str]) -> list[str]:
    i = 0
    while i < len(toks):
        t = toks[i]
        if ("=" in t and not t.startswith("-") and t.split("=", 1)[0].isidentifier()) or t in ("env", "command", "nohup", "time"):
            i += 1
            continue
        break
    return toks[i:]


def _git_subcmd_and_rest(toks: list[str]) -> tuple[Optional[str], list[str], Optional[str]]:
    i = 1
    with_val = {"-C", "-c", "--git-dir", "--work-tree"}
    git_c: Optional[str] = None
    while i < len(toks):
        if toks[i] in with_val:
            if toks[i] == "-C" and i + 1 < len(toks):
                git_c = toks[i + 1]
            i += 2
            continue
        if toks[i].startswith("-C") and len(toks[i]) > 2:
            git_c = toks[i][2:]
            i += 1
            continue
        if toks[i].startswith("-"):
            i += 1
            continue
        return toks[i], toks[i + 1 :], git_c
    return None, [], git_c


def _is_git_branch_readonly(rest: list[str]) -> bool:
    list_mode = False
    i = 0
    n = len(rest)
    while i < n:
        t = rest[i]
        if t in GIT_BRANCH_READONLY_FLAGS:
            if t in ("-l", "--list"):
                list_mode = True
            i += 1
            continue
        if t in GIT_BRANCH_READONLY_REQ_VAL_FLAGS:
            if i + 1 >= n:
                return False
            i += 2
            continue
        if t in GIT_BRANCH_READONLY_OPT_VAL_FLAGS:
            i += 2 if (i + 1 < n and not rest[i + 1].startswith("-")) else 1
            continue
        if "=" in t:
            opt = t.split("=", 1)[0]
            if opt in GIT_BRANCH_READONLY_OPT_VAL_FLAGS or opt in GIT_BRANCH_READONLY_REQ_VAL_FLAGS:
                i += 1
                continue
        if list_mode and not t.startswith("-"):
            i += 1
            continue
        return False
    return True


def _is_git_remote_readonly(rest: list[str]) -> bool:
    i = 0
    while i < len(rest) and rest[i] in ("-v", "--verbose"):
        i += 1
    if i >= len(rest):
        return True
    return rest[i] in GIT_REMOTE_READONLY_SUBCMDS


def _is_gh_api_readonly(rest: list[str]) -> bool:
    if not rest:
        return False
    explicit_method: Optional[str] = None
    has_fields = False
    endpoints: list[str] = []
    i = 0
    n = len(rest)
    while i < n:
        t = rest[i]
        if t == "--":
            endpoints.extend(rest[i + 1 :])
            break
        if t in ("-X", "--method"):
            if i + 1 >= n:
                return False
            explicit_method = rest[i + 1].upper()
            i += 2
            continue
        if t.startswith("--method="):
            explicit_method = t.split("=", 1)[1].upper()
            i += 1
            continue
        if t.startswith("-X") and len(t) > 2:
            explicit_method = t[2:].upper()
            i += 1
            continue
        if t == "--input" or t.startswith("--input="):
            return False
        if t in GH_API_FIELD_FLAGS:
            if i + 1 >= n:
                return False
            has_fields = True
            i += 2
            continue
        if any(t.startswith(f + "=") for f in ("--raw-field", "--field")) or (
            (t.startswith("-f") or t.startswith("-F")) and len(t) > 2
        ):
            has_fields = True
            i += 1
            continue
        if t in GH_API_READONLY_VAL_FLAGS:
            if i + 1 >= n:
                return False
            i += 2
            continue
        if "=" in t and t.split("=", 1)[0] in GH_API_READONLY_VAL_FLAGS:
            i += 1
            continue
        if any(t.startswith(sf) and len(t) > 2 for sf in ("-H", "-q", "-p", "-t")):
            i += 1
            continue
        if t in GH_API_READONLY_BOOL_FLAGS or ("=" in t and t.split("=", 1)[0] in GH_API_READONLY_BOOL_FLAGS):
            i += 1
            continue
        if t.startswith("-"):
            return False
        endpoints.append(t)
        i += 1
    if not endpoints:
        return False
    if any(ep.strip("/").lower() == "graphql" for ep in endpoints):
        return False
    if explicit_method is not None:
        return explicit_method in ("GET", "HEAD")
    return not has_fields


def _is_orca_task_update_note_only(rest: list[str]) -> bool:
    has_note = False
    i = 0
    n = len(rest)
    while i < n:
        t = rest[i]
        if t in ORCA_TASK_UPDATE_NOTE_VAL_FLAGS:
            if i + 1 >= n:
                return False
            if t in ("--note", "--note-file"):
                has_note = True
            i += 2
            continue
        if "=" in t:
            opt = t.split("=", 1)[0]
            if opt in ORCA_TASK_UPDATE_NOTE_VAL_FLAGS:
                if opt in ("--note", "--note-file"):
                    has_note = True
                i += 1
                continue
            return False
        if t in ORCA_TASK_UPDATE_NOTE_BOOL_FLAGS:
            i += 1
            continue
        return False
    return has_note


def _is_git_readonly(sub: Optional[str], rest: list[str]) -> bool:
    if not sub:
        return True
    if sub in GIT_READONLY:
        return True
    if sub == "worktree" and rest and rest[0] == "list":
        return True
    if sub == "branch":
        return _is_git_branch_readonly(rest)
    if sub == "remote":
        return _is_git_remote_readonly(rest)
    return False


def _is_destructive_rm(toks: list[str]) -> bool:
    if os.path.basename(toks[0]) != "rm":
        return False
    has_r = False
    has_f = False
    targets: list[str] = []
    for t in toks[1:]:
        if t == "--":
            continue
        if t.startswith("--"):
            if t == "--recursive":
                has_r = True
            elif t == "--force":
                has_f = True
            continue
        if t.startswith("-") and len(t) > 1:
            if "r" in t or "R" in t:
                has_r = True
            if "f" in t:
                has_f = True
            continue
        targets.append(t)
    if not (has_r and has_f):
        return False
    for tgt in targets:
        if tgt in ("/", "/*", "~", "~/", "$HOME", "$HOME/", "${HOME}", "${HOME}/") or tgt.startswith("~/*"):
            return True
    return False


def _is_destructive_git(sub: Optional[str], rest: list[str]) -> bool:
    if sub == "reset" and "--hard" in rest:
        return True
    if sub == "branch" and "-D" in rest:
        return True
    if sub == "clean":
        has_f = any(t == "--force" or (t.startswith("-") and not t.startswith("--") and "f" in t) for t in rest)
        has_d = any(t.startswith("-") and not t.startswith("--") and "d" in t for t in rest)
        if has_f and has_d:
            return True
    if sub == "push":
        for t in rest:
            if t in ("--force", "-f", "--force-with-lease") or t.startswith("--force-with-lease="):
                return True
            if not t.startswith("-") and t.startswith("+"):
                return True
    return False


def _push_targets_protected(rest: list[str], git_c: Optional[str], ctx: PolicyContext) -> Optional[str]:
    if not ctx.protected_branches:
        return None
    protected = set(ctx.protected_branches)
    # Extract non-flag positional args: [remote, refspec...]
    pos: list[str] = []
    skip_next = False
    for t in rest:
        if skip_next:
            skip_next = False
            continue
        if t in ("--repo", "-o", "--push-option", "--receive-pack", "--exec"):
            skip_next = True
            continue
        if t.startswith("-"):
            continue
        pos.append(t)

    refspecs = pos[1:] if len(pos) >= 2 else []
    for ref in refspecs:
        dest = ref.split(":", 1)[1] if ":" in ref else ref
        dest = dest.lstrip("+")
        if dest.startswith("refs/heads/"):
            dest = dest[len("refs/heads/") :]
        if dest in protected:
            return dest

    # Bare `git push` or `git push origin` pushes the current checked-out branch
    if not refspecs:
        check_cwd = git_c or ctx.cwd or str(ctx.worktree_root)
        if not os.path.isabs(check_cwd):
            check_cwd = os.path.join(ctx.cwd or os.getcwd(), check_cwd)
        try:
            res = subprocess.run(["git", "-C", check_cwd, "branch", "--show-current"], capture_output=True, text=True, timeout=5)
            cur = res.stdout.strip() if res.returncode == 0 else ""
            if cur in protected:
                return cur
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def _factory_git_subcmd(toks: list[str]) -> Optional[str]:
    exe = os.path.basename(toks[0])
    idx: Optional[int] = None
    if exe == "factory-git":
        idx = 1
    elif exe.startswith("python") and len(toks) >= 2 and os.path.basename(toks[1]) == "factory_git.py":
        idx = 2
    if idx is None:
        return None
    sub = toks[idx] if len(toks) > idx else ""
    if sub in ("sandbox", "pr", "preview") and len(toks) > idx + 1:
        return f"{sub} {toks[idx + 1]}"
    return sub


def _launch_flags(toks: list[str]) -> tuple[Optional[str], bool, bool]:
    target_role: Optional[str] = None
    has_spec = False
    has_task = False
    i = 0
    n = len(toks)
    while i < n:
        t = toks[i]
        if t == "--role" and i + 1 < n:
            raw = toks[i + 1].strip().lower()
            target_role = sessions.normalize_role(raw) or raw
            i += 2
            continue
        if t.startswith("--role="):
            raw = t.split("=", 1)[1].strip().lower()
            target_role = sessions.normalize_role(raw) or raw
            i += 1
            continue
        if t in ("--spec", "--spec-file"):
            if i + 1 < n and toks[i + 1].strip():
                has_spec = True
            i += 2
            continue
        if t.startswith("--spec=") or t.startswith("--spec-file="):
            if t.split("=", 1)[1].strip():
                has_spec = True
            i += 1
            continue
        if t == "--task":
            if i + 1 < n and toks[i + 1].strip():
                has_task = True
            i += 2
            continue
        if t.startswith("--task="):
            if t.split("=", 1)[1].strip():
                has_task = True
            i += 1
            continue
        i += 1
    return target_role, has_spec, has_task


def check_shell(cmd: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    role = ctx.role
    label = ctx.role_label
    can_raw_git_write = role is None
    can_gh_write = role in ("concierge", None)
    can_orca_spawn = role in ("concierge", "task-lead", None)

    for raw_cmd_toks, redirects in _parse_command_segments(cmd):
        toks = _strip_cmd_prefixes(raw_cmd_toks)
        if toks:
            if _is_destructive_rm(toks):
                return ("SAFETY", f"[SAFETY:{label}] Destructive command blocked. Alternative: use a non-destructive command or ask the user explicitly.")

            exe = os.path.basename(toks[0])

            for t in toks[1:]:
                if is_orca_inline_visual_skill(t):
                    return inline_visual_error(t, ctx)
            if exe in ("printenv", "env") and any(t == "ORCA_CHAT_SCRATCH_DIR" for t in toks[1:]):
                return inline_visual_error("ORCA_CHAT_SCRATCH_DIR", ctx)
            if exe in SHELL_FILE_WRITE_EXES:
                for t in toks[1:]:
                    if not t.startswith("-") and is_orca_chat_scratch(expand_vars(t, cmd), ctx):
                        return inline_visual_error(t, ctx)
            if (exe.startswith("python") or exe in SHELL_SCRIPT_EXES) and (
                "ORCA_CHAT_SCRATCH_DIR" in cmd or "orca/chat-scratch" in cmd
            ):
                return inline_visual_error("ORCA_CHAT_SCRATCH_DIR", ctx)

            if exe == "git":
                sub, rest, git_c = _git_subcmd_and_rest(toks)
                if _is_destructive_git(sub, rest):
                    return ("SAFETY", f"[SAFETY:{label}] Destructive command blocked. Alternative: use a non-destructive command or ask the user explicitly.")
                if sub == "push":
                    pb = _push_targets_protected(rest, git_c, ctx)
                    if pb:
                        return (
                            "SAFETY",
                            f"[SAFETY:{label}] Direct push to protected branch `{pb}` is blocked. "
                            "Alternative: push to a feature branch and open a PR after explicit approval.",
                        )
                if not _is_git_readonly(sub, rest) and not can_raw_git_write:
                    if role == "task-lead":
                        alt = (
                            "use task-scoped `factory-git` wrappers (`start`, `finish`, `push`, `rebase`, `pr create|edit`, `sandbox ...`) "
                            "or read-only git (`git status`, `git diff`, `git log`, `git worktree list`, `git branch --show-current`)."
                        )
                    elif role == "concierge":
                        alt = (
                            "use `factory-git close` / `factory-git sandbox ...` / `gh` for integration & issue ops, "
                            "or delegate task-scoped git operations to `task-lead`."
                        )
                    else:
                        alt = "use read-only git (`git status`, `git diff`, `git log`, `git worktree list`, `git branch --show-current`) and let `task-lead` or `concierge` run `factory-git`."
                    return (
                        "GIT-GATE",
                        f"[GIT-GATE:{label}] Raw write `git {sub}` is blocked for declared factory sessions to protect the main checkout. Alternative: {alt}",
                    )

            if exe == "gh":
                s1 = toks[1] if len(toks) > 1 else ""
                pair = f"{s1} {toks[2]}".strip() if len(toks) > 2 else s1
                is_gh_ro = s1 in GH_READONLY or pair in GH_READONLY or (s1 == "api" and _is_gh_api_readonly(toks[2:]))
                if not is_gh_ro and not can_gh_write:
                    if role == "task-lead":
                        alt = (
                            "use `factory-git pr create|edit --task <id> ...` for task PRs; "
                            "approval-gated `gh pr merge` and Issue mutations belong to `concierge`."
                        )
                    else:
                        alt = "write drafts to a file and let `concierge` (or `task-lead` via `factory-git pr create|edit`) perform GitHub writes."
                    return (
                        "GIT-GATE",
                        f"[GIT-GATE:{label}] `gh {pair}` is restricted to `concierge`. Alternative: {alt}",
                    )
                err = check_gh_markdown_bold(toks, cmd, ctx)
                if err:
                    return err

            fgit_sub = _factory_git_subcmd(toks)
            if fgit_sub is not None and role is not None and fgit_sub not in FGIT_READONLY_SUBCMDS:
                if fgit_sub in FGIT_ORCH_SUBCMDS and not can_orca_spawn:
                    return (
                        "RBAC",
                        f"[RBAC:{label}] `factory-git {fgit_sub}` is prohibited for `{label}`. "
                        "Alternative: report back to your coordinator via `orca orchestration send`.",
                    )
                if role == "concierge" and fgit_sub == "launch":
                    target_role, _, has_task = _launch_flags(toks)
                    if target_role in ("worker", "designer"):
                        return (
                            "RBAC",
                            f"[RBAC:concierge] Direct launch of `{target_role}` from concierge is blocked to keep intermediate notifications out of the chat. "
                            f'Alternative: delegate the task via `{layout.GIT_BIN} launch --repo "{ctx.main_repo}" --role task-lead [--task <id>] --title "<title>" --spec-file <path>` (or `followup --role task-lead`).',
                        )
                    if target_role in ("reviewer", "architect", "researcher") and has_task:
                        return (
                            "RBAC",
                            f"[RBAC:concierge] Task-scoped `{target_role}` (`--task ...`) must run under `task-lead` so internal loops do not interrupt concierge. "
                            f'Alternative: delegate via `{layout.GIT_BIN} launch --repo "{ctx.main_repo}" --role task-lead --task <id> ...` (one-off investigation or external PR review without `--task` stays allowed directly).',
                        )
                if role == "concierge" and fgit_sub == "followup":
                    target_role, _, _ = _launch_flags(toks)
                    if target_role != "task-lead":
                        return (
                            "RBAC",
                            f"[RBAC:concierge] Direct `followup` to `{target_role or 'worker'}` is restricted to `task-lead`. "
                            f'Alternative: steer the task via `{layout.GIT_BIN} followup --repo "{ctx.main_repo}" --role task-lead --task <id> --spec-file <path>` (or `launch --role task-lead --task <id>`).',
                        )
                if role == "task-lead" and fgit_sub == "launch":
                    target_role, _, _ = _launch_flags(toks)
                    if target_role == "task-lead":
                        return (
                            "RBAC",
                            "[RBAC:task-lead] Nested `task-lead` launch is prohibited to keep orchestration strictly two-tiered. "
                            "Alternative: launch leaf roles (`researcher`, `planner`, `architect`, `designer`, `worker`, `reviewer`).",
                        )
                if role == "task-lead" and fgit_sub == "followup":
                    target_role, _, _ = _launch_flags(toks)
                    if target_role == "task-lead":
                        return (
                            "RBAC",
                            "[RBAC:task-lead] `task-lead` cannot send `followup` to another `task-lead`. "
                            "Alternative: send `followup` only to `worker` or `reviewer` helpers.",
                        )
                if fgit_sub in FGIT_GIT_WRITE_SUBCMDS:
                    allowed_fgit = (
                        FGIT_TASK_LEAD_WRITE_SUBCMDS
                        if role == "task-lead"
                        else (FGIT_CONCIERGE_WRITE_SUBCMDS if role == "concierge" else frozenset())
                    )
                    if fgit_sub not in allowed_fgit:
                        if role == "task-lead":
                            alt = "report back to `concierge` via `worker_done` so `concierge` can run approval-gated `factory-git close`."
                        elif role == "concierge":
                            alt = f'delegate task-scoped git operations via `{layout.GIT_BIN} launch --repo "{ctx.main_repo}" --role task-lead ...`.'
                        else:
                            alt = "let `task-lead` (for task worktrees/commits/PRs) or `concierge` (for close/cleanup) run `factory-git`."
                        return (
                            "GIT-GATE",
                            f"[GIT-GATE:{label}] `factory-git {fgit_sub}` is not permitted for `{label}`. Alternative: {alt}",
                        )

            if exe in ("orca", "orca-dev"):
                sub = toks[1] if len(toks) > 1 else ""
                sub2 = toks[2] if len(toks) > 2 else ""
                is_report = sub == "orchestration" and (
                    sub2 in ORCA_ORCH_REPORT_SUBCMDS
                    or (sub2 == "task-update" and _is_orca_task_update_note_only(toks[3:]))
                )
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
                        f"Alternative: use `{layout.GIT_BIN} launch --repo \"{ctx.main_repo}\" --role task-lead|researcher|planner|architect|designer|worker|reviewer [--playbook <name>] ...` "
                        "so the role token, playbook, opposite-vendor reviewer, and discussion context are wired deterministically.",
                    )

        for raw_target in redirects:
            if "ORCA_CHAT_SCRATCH_DIR" in raw_target:
                return inline_visual_error(raw_target, ctx)
            target = expand_vars(raw_target, cmd)
            if "$" in target:
                continue
            if target in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "&1", "&2", "-") or target.startswith("/dev/fd/") or target.endswith(":"):
                continue
            err = check_write_path(target, ctx)
            if err:
                return err[0], f"{err[1]} (shell redirection)"
            if is_markdown_path(target):
                for hb in extract_heredoc_bodies(cmd):
                    hits = find_markdown_bold(hb)
                    if hits:
                        return markdown_bold_error(hits, target, ctx)
                if toks and os.path.basename(toks[0]) in ("echo", "printf"):
                    hits = find_markdown_bold(" ".join(toks[1:]))
                    if hits:
                        return markdown_bold_error(hits, target, ctx)

    return None
