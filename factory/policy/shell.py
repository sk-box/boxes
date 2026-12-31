"""Shell command parsing, state tracking, and safety/git/gh/orca/factory-git policy gates."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Optional

from factory import layout, sessions
from factory.policy.paths import (
    PolicyContext,
    check_mkdir_path,
    check_write_path,
    inline_visual_error,
    is_inline_visual_path,
    is_orca_chat_scratch,
    is_orca_chat_scratch_visual,
    is_orca_inline_visual_skill,
)
from factory.policy.style import (
    check_gh_markdown_bold,
    extract_heredoc_bodies,
    find_markdown_bold,
    is_markdown_path,
    markdown_bold_error,
    strip_heredoc_bodies,
)

GIT_READONLY = frozenset(
    {
        "status",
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
        "diff-index",
        "diff-files",
        "blame",
        "grep",
        "describe",
        "check-ignore",
        "show-ref",
        "show-branch",
        "name-rev",
        "cherry",
        "range-diff",
        "count-objects",
        "var",
        "help",
        "version",
        "whatchanged",
        "verify-commit",
        "verify-tag",
        "check-attr",
        "check-ref-format",
        "fsck",
    }
)
GIT_BRANCH_READONLY_SHORT_FLAGS = frozenset({"a", "r", "l", "v", "i", "q"})
GIT_BRANCH_READONLY_LONG_FLAGS = frozenset(
    {"--all", "--remotes", "--list", "--verbose", "--show-current", "--ignore-case", "--quiet", "--no-color", "--no-column", "--no-abbrev"}
)
GIT_BRANCH_READONLY_OPT_VAL_FLAGS = frozenset({"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--color", "--column", "--abbrev"})
GIT_BRANCH_READONLY_REQ_VAL_FLAGS = frozenset({"--sort", "--format"})
GIT_REMOTE_READONLY_SUBCMDS = frozenset({"get-url", "show"})

GIT_TAG_READONLY_SHORT_FLAGS = frozenset({"l", "v", "i"})
GIT_TAG_READONLY_LONG_FLAGS = frozenset({"--list", "--verify", "--ignore-case", "--no-column", "--no-color"})
GIT_TAG_READONLY_OPT_VAL_FLAGS = frozenset({"-n", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--color", "--column"})
GIT_TAG_READONLY_REQ_VAL_FLAGS = frozenset({"--sort", "--format"})

GIT_CONFIG_READONLY_FLAGS = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list", "--show-origin", "--show-scope", "--name-only"}
)
GIT_CONFIG_WRITE_FLAGS = frozenset(
    {"--add", "--replace-all", "--unset", "--unset-all", "--rename-section", "--remove-section", "-e", "--edit"}
)
GIT_WORKER_WORKTREE_LOCAL_WRITES = frozenset(
    {"fetch", "merge", "rebase", "cherry-pick", "revert", "add", "rm", "mv", "commit", "restore", "stash", "reset"}
)
GIT_REBASE_VAL_FLAGS = frozenset(
    {"--onto", "-s", "--strategy", "-X", "--strategy-option", "-x", "--exec", "-C", "--whitespace", "--empty", "--reapply-cherry-picks"}
)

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
        "--version",
        "--help",
        "-h",
    }
)
GH_API_READONLY_VAL_FLAGS = frozenset({"--cache", "-H", "--header", "--hostname", "-q", "--jq", "-p", "--preview", "-t", "--template"})
GH_API_READONLY_BOOL_FLAGS = frozenset({"--allow-escape-sequences", "-i", "--include", "--paginate", "--silent", "--slurp", "--verbose", "-h", "--help"})
GH_API_READONLY_SHORT_BOOL = frozenset({"i", "h"})
GH_API_FIELD_FLAGS = frozenset({"-f", "--raw-field", "-F", "--field"})

SHELL_SCRIPT_EXES = frozenset({"node", "ruby", "perl", "sh", "bash", "zsh"})
ORCA_SPAWN_SUBCMDS = frozenset({"worktree", "agent", "orchestration"})
ORCA_ORCH_REPORT_SUBCMDS = frozenset({"send", "ask", "reply", "worker-done", "inbox", "check", "worker-show", "worker-list", "task-list"})
ORCA_TASK_UPDATE_NOTE_VAL_FLAGS = frozenset(
    {"--note", "--note-file", "--from", "--dispatch-capability", "--retry-request", "--environment", "--pairing-code"}
)
ORCA_TASK_UPDATE_NOTE_BOOL_FLAGS = frozenset({"--json", "--full", "--help"})

FGIT_READONLY_SUBCMDS = frozenset({"status", "quota", "sandbox list", "preview url", "preview env", "config show", "review-pack"})
FGIT_ORCH_SUBCMDS = frozenset({"launch", "followup", "close-session"})
FGIT_TASK_LEAD_WRITE_SUBCMDS = frozenset(
    {"start", "finish", "push", "rebase", "pr create", "pr edit", "sandbox create", "sandbox rm", "sandbox prune", "preview sync"}
)
FGIT_CONCIERGE_WRITE_SUBCMDS = frozenset(
    {"init", "land", "close", "sandbox create", "sandbox rm", "sandbox prune", "preview sync", "config set"}
)
FGIT_GIT_WRITE_SUBCMDS = FGIT_TASK_LEAD_WRITE_SUBCMDS | FGIT_CONCIERGE_WRITE_SUBCMDS
FGIT_CONFIG_HUMAN_ONLY_FLAGS = frozenset(
    {
        "--remove-check",
        "--clear-checks",
        "--remove-pre-merge-check",
        "--clear-pre-merge-checks",
        "--remove-protected-branch",
        "--autonomy",
        "--default-branch",
        "--clear-preview",
    }
)

SUBSHELL_RE = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")
SEGMENT_SEPS = frozenset({"&&", "||", ";", "|", "|&", "&", "\n"})
REDIRECT_OPS = frozenset({">", ">>", "&>", "&>>", ">|"})
ASSIGN_TOKEN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
PROTECTED_BASENAMES = frozenset(
    {Path(p).name for p in layout.PROTECTED_PATHS} | {"sessions.json", "tasks.json", "sandboxes.json"}
)
SCRIPT_PROTECTED_MARKERS = (
    "factory.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
    ".agents/hooks.json",
    ".factory/sessions.json",
    ".factory/tasks.json",
    ".factory/sandboxes.json",
)
SCRIPT_WRITE_HINT_RE = re.compile(
    r"(?:write|open\s*\([^)]*['\"][wax+]|dump\s*\(|unlink|remove|rmtree|rename|replace|truncate|writeFile|appendFile|rmSync|unlinkSync|renameSync|sed\s+-i|>\s*|\btee\b)",
    re.I,
)
SCRIPT_VISUAL_HINT_RE = re.compile(r"(?:\.(?:html?|svg)\b|<(?:html|body|div|table|svg|script|style)\b|::orca-visual)", re.I)


@dataclass
class _ShellState:
    cwd: str
    oldpwd: str
    dir_stack: list[str] = field(default_factory=list)
    vars: dict[str, str] = field(default_factory=dict)
    last_arg: str = ""
    cwd_unknown: bool = False

    def copy(self) -> _ShellState:
        return _ShellState(
            cwd=self.cwd,
            oldpwd=self.oldpwd,
            dir_stack=list(self.dir_stack),
            vars=dict(self.vars),
            last_arg=self.last_arg,
            cwd_unknown=self.cwd_unknown,
        )


@dataclass(frozen=True)
class _ShellAction:
    kind: str  # "cmd" | "push" | "pop"
    tokens: tuple[str, ...] = ()
    redirects: tuple[str, ...] = ()
    sep_after: str = ""


def _shlex_tokens(text: str) -> list[str]:
    """Tokenize a shell snippet with POSIX quote handling and operator splitting."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|<>()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        raw = list(lexer)
    except ValueError:
        return text.split()
    # Split combined operator tokens containing parens (e.g. `);` -> `)`, `;`).
    out: list[str] = []
    op_chars = set(";&|<>()\n")
    for tok in raw:
        if tok and len(tok) > 1 and all(c in op_chars for c in tok) and ("(" in tok or ")" in tok):
            buf = ""
            for ch in tok:
                if ch in ("(", ")"):
                    if buf:
                        out.append(buf)
                        buf = ""
                    out.append(ch)
                else:
                    buf += ch
            if buf:
                out.append(buf)
        else:
            out.append(tok)
    return out


def _extract_cmd_substitutions(snippet: str) -> tuple[str, list[str]]:
    """Replace `$(...)` and backtick command substitutions with `$__CMD_SUB__` and return inner commands."""
    inners: list[str] = []

    def _repl(m: re.Match[str]) -> str:
        inner = (m.group(1) or m.group(2) or "").strip()
        if inner:
            inners.append(inner)
        return "$__CMD_SUB__"

    cur = snippet
    # Unwrap innermost-first for nested `$(...)` up to a small bounded depth.
    for _ in range(4):
        nxt, count = SUBSHELL_RE.subn(_repl, cur)
        cur = nxt
        if count == 0:
            break
    return cur, inners


def _parse_shell_actions(cmd: str) -> list[_ShellAction]:
    """Parse shell commands while preserving `(...)` subshell boundaries and separators."""
    actions: list[_ShellAction] = []
    cleaned = strip_heredoc_bodies(cmd)

    def _emit_snippet(snippet: str) -> None:
        raw_tokens = _shlex_tokens(snippet)
        cur_cmd: list[str] = []
        cur_redirects: list[str] = []
        i = 0
        n = len(raw_tokens)

        def _flush(sep: str) -> None:
            nonlocal cur_cmd, cur_redirects
            if cur_cmd or cur_redirects:
                actions.append(_ShellAction("cmd", tuple(cur_cmd), tuple(cur_redirects), sep))
                cur_cmd, cur_redirects = [], []

        while i < n:
            tok = raw_tokens[i]
            if tok == "(":
                _flush("")
                actions.append(_ShellAction("push"))
                i += 1
                continue
            if tok == ")":
                _flush("")
                actions.append(_ShellAction("pop"))
                i += 1
                continue
            if tok in SEGMENT_SEPS or (tok and all(c in "\n;" for c in tok)):
                _flush(tok)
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
            if tok.isdigit() and i + 1 < n and raw_tokens[i + 1] in (REDIRECT_OPS | {">&", "<", "<&"}):
                i += 1
                continue
            cur_cmd.append(tok)
            i += 1
        _flush("")

    outer, inners = _extract_cmd_substitutions(cleaned)
    _emit_snippet(outer)

    seen_inner: set[str] = set()
    queue = list(inners)
    while queue:
        inner = queue.pop(0)
        if not inner or inner in seen_inner:
            continue
        seen_inner.add(inner)
        sub_outer, sub_inners = _extract_cmd_substitutions(inner)
        actions.append(_ShellAction("push"))
        _emit_snippet(sub_outer)
        actions.append(_ShellAction("pop"))
        queue.extend(sub_inners)

    return actions


def _parse_command_segments(cmd: str) -> list[tuple[list[str], list[str]]]:
    """Compatibility helper returning `[(cmd_tokens, redirect_targets), ...]`."""
    return [(list(a.tokens), list(a.redirects)) for a in _parse_shell_actions(cmd) if a.kind == "cmd"]


def _expand_token(raw: str, state: _ShellState) -> str:
    if "$" not in raw:
        return raw
    cur = raw
    for _ in range(3):
        def _sub(m: re.Match[str]) -> str:
            name = m.group(1) or m.group(2) or ""
            if name == "_":
                return state.last_arg if state.last_arg else m.group(0)
            if name == "PWD":
                return state.cwd
            if name == "OLDPWD":
                return state.oldpwd
            return state.vars.get(name, m.group(0))

        nxt = VAR_REF_RE.sub(_sub, cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _split_assignments_and_prefixes(toks: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    assigns: list[tuple[str, str]] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        m = ASSIGN_TOKEN_RE.match(t)
        if m and not t.startswith("-"):
            assigns.append((m.group(1), m.group(2)))
            i += 1
            continue
        if t in ("env", "command", "nohup", "time"):
            i += 1
            continue
        break
    return assigns, toks[i:]


def _resolve_dir_change(target: str, state: _ShellState) -> tuple[str, bool]:
    expanded = _expand_token(target, state)
    if "$" in expanded or "`" in expanded:
        return state.cwd, True
    expanded = os.path.expanduser(expanded)
    if os.path.isabs(expanded):
        return os.path.normpath(expanded), False
    if state.cwd_unknown:
        return state.cwd, True
    return os.path.normpath(os.path.join(state.cwd, expanded)), False


def _apply_shell_builtin_state(toks: list[str], state: _ShellState) -> bool:
    """Update `state` for `cd`/`pushd`/`popd`/`export`/`local`/`readonly`; returns True if handled."""
    if not toks:
        return False
    exe = os.path.basename(toks[0])
    if exe in ("export", "local", "readonly", "declare", "typeset"):
        for t in toks[1:]:
            if t.startswith("-"):
                continue
            m = ASSIGN_TOKEN_RE.match(t)
            if m:
                state.vars[m.group(1)] = _expand_token(m.group(2), state)
        return True
    if exe == "unset":
        for t in toks[1:]:
            if not t.startswith("-"):
                state.vars.pop(t, None)
        return True
    if exe == "cd":
        args = []
        after_dd = False
        for t in toks[1:]:
            if not after_dd and t == "--":
                after_dd = True
                continue
            if not after_dd and t in ("-L", "-P", "-e", "-@"):
                continue
            args.append(t)
        if not args:
            new_cwd, unknown = os.path.expanduser("~"), False
        elif args[0] == "-":
            new_cwd, unknown = state.oldpwd, state.cwd_unknown
        else:
            new_cwd, unknown = _resolve_dir_change(args[0], state)
        state.oldpwd = state.cwd
        state.cwd = new_cwd
        state.cwd_unknown = unknown
        return True
    if exe == "pushd":
        args = [t for t in toks[1:] if not t.startswith("-") or t == "-"]
        if args:
            state.dir_stack.append(state.cwd)
            new_cwd, unknown = _resolve_dir_change(args[0], state)
            state.oldpwd = state.cwd
            state.cwd = new_cwd
            state.cwd_unknown = unknown
        return True
    if exe == "popd":
        if state.dir_stack:
            state.oldpwd = state.cwd
            state.cwd = state.dir_stack.pop()
            state.cwd_unknown = False
        return True
    return False


def _git_subcmd_and_rest(toks: list[str]) -> tuple[Optional[str], list[str], Optional[str]]:
    i = 1
    with_val = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix", "--attr-source"}
    git_c: Optional[str] = None
    while i < len(toks):
        t = toks[i]
        if t in with_val:
            if t == "-C" and i + 1 < len(toks):
                nxt = toks[i + 1]
                git_c = nxt if (git_c is None or os.path.isabs(nxt)) else os.path.join(git_c, nxt)
            i += 2
            continue
        if t.startswith("-C") and len(t) > 2:
            nxt = t[2:]
            git_c = nxt if (git_c is None or os.path.isabs(nxt)) else os.path.join(git_c, nxt)
            i += 1
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t, toks[i + 1 :], git_c
    return None, [], git_c


def _is_bundled_short_flags(tok: str, allowed_chars: frozenset[str]) -> bool:
    return tok.startswith("-") and not tok.startswith("--") and len(tok) > 1 and all(ch in allowed_chars for ch in tok[1:])


def _is_git_branch_readonly(rest: list[str]) -> bool:
    list_mode = False
    after_dd = False
    i = 0
    n = len(rest)
    while i < n:
        t = rest[i]
        if not after_dd and t == "--":
            after_dd = True
            i += 1
            continue
        if after_dd:
            if list_mode:
                i += 1
                continue
            return False
        if t in ("-h", "--help"):
            return True
        if t in GIT_BRANCH_READONLY_LONG_FLAGS:
            if t == "--list":
                list_mode = True
            i += 1
            continue
        if _is_bundled_short_flags(t, GIT_BRANCH_READONLY_SHORT_FLAGS):
            if "l" in t[1:]:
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
    while i < len(rest) and (rest[i] == "--verbose" or _is_bundled_short_flags(rest[i], frozenset({"v"}))):
        i += 1
    if i >= len(rest):
        return True
    return rest[i] in GIT_REMOTE_READONLY_SUBCMDS


def _is_git_tag_readonly(rest: list[str]) -> bool:
    if not rest:
        return True
    list_or_verify = False
    after_dd = False
    i = 0
    n = len(rest)
    while i < n:
        t = rest[i]
        if not after_dd and t == "--":
            after_dd = True
            i += 1
            continue
        if after_dd:
            if list_or_verify:
                i += 1
                continue
            return False
        if t in ("-h", "--help"):
            return True
        if t in GIT_TAG_READONLY_LONG_FLAGS:
            if t in ("--list", "--verify"):
                list_or_verify = True
            i += 1
            continue
        if _is_bundled_short_flags(t, GIT_TAG_READONLY_SHORT_FLAGS):
            if "l" in t[1:] or "v" in t[1:]:
                list_or_verify = True
            i += 1
            continue
        if t in GIT_TAG_READONLY_REQ_VAL_FLAGS:
            if i + 1 >= n:
                return False
            list_or_verify = True
            i += 2
            continue
        if t in GIT_TAG_READONLY_OPT_VAL_FLAGS or (t.startswith("-n") and len(t) > 2 and t[2:].isdigit()):
            list_or_verify = True
            if t in GIT_TAG_READONLY_OPT_VAL_FLAGS:
                i += 2 if (i + 1 < n and not rest[i + 1].startswith("-")) else 1
            else:
                i += 1
            continue
        if "=" in t:
            opt = t.split("=", 1)[0]
            if opt in GIT_TAG_READONLY_OPT_VAL_FLAGS or opt in GIT_TAG_READONLY_REQ_VAL_FLAGS:
                list_or_verify = True
                i += 1
                continue
        if list_or_verify and not t.startswith("-"):
            i += 1
            continue
        return False
    return list_or_verify


def _is_git_config_readonly(rest: list[str]) -> bool:
    if not rest:
        return False
    has_read_flag = False
    pos_args: list[str] = []
    val_flags = frozenset({"-f", "--file", "--blob", "--default", "--type"})
    i = 0
    n = len(rest)
    while i < n:
        t = rest[i]
        if t in ("-h", "--help"):
            return True
        if t in GIT_CONFIG_WRITE_FLAGS or any(t.startswith(f + "=") for f in GIT_CONFIG_WRITE_FLAGS):
            return False
        if t in GIT_CONFIG_READONLY_FLAGS:
            has_read_flag = True
            i += 1
            continue
        if t in val_flags:
            i += 2 if i + 1 < n else 1
            continue
        if t.startswith("-"):
            i += 1
            continue
        pos_args.append(t)
        i += 1
    if has_read_flag:
        return True
    # `git config <key>` (1 positional arg) reads a value; 2+ positional args write `<key> <value>`.
    return len(pos_args) == 1


def _is_git_symbolic_ref_readonly(rest: list[str]) -> bool:
    pos = 0
    for t in rest:
        if t in ("-h", "--help"):
            return True
        if t in ("-d", "--delete", "-m"):
            return False
        if t.startswith("-"):
            continue
        pos += 1
    return pos <= 1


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
        if (
            t in GH_API_READONLY_BOOL_FLAGS
            or ("=" in t and t.split("=", 1)[0] in GH_API_READONLY_BOOL_FLAGS)
            or _is_bundled_short_flags(t, GH_API_READONLY_SHORT_BOOL)
        ):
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
    if any(t in ("-h", "--help") for t in rest):
        return True
    if sub == "diff":
        return not any(t == "--output" or t.startswith("--output=") for t in rest)
    if sub in GIT_READONLY:
        return True
    if sub == "worktree" and rest and rest[0] == "list":
        return True
    if sub == "branch":
        return _is_git_branch_readonly(rest)
    if sub == "remote":
        return _is_git_remote_readonly(rest)
    if sub == "stash":
        first = next((t for t in rest if not t.startswith("-")), "")
        return first in ("list", "show")
    if sub == "tag":
        return _is_git_tag_readonly(rest)
    if sub == "config":
        return _is_git_config_readonly(rest)
    if sub == "symbolic-ref":
        return _is_git_symbolic_ref_readonly(rest)
    if sub == "reflog":
        first = next((t for t in rest if not t.startswith("-")), "")
        return first in ("", "show")
    if sub == "submodule":
        first = next((t for t in rest if not t.startswith("-")), "")
        return first in ("status", "summary")
    if sub == "notes":
        first = next((t for t in rest if not t.startswith("-")), "")
        return first in ("list", "show")
    if sub == "hash-object":
        return not any(t == "--write" or _is_bundled_short_flags(t, frozenset({"w"})) or (t.startswith("-") and not t.startswith("--") and "w" in t[1:]) for t in rest)
    return False


def _git_has_explicit_repo_override(toks: list[str], state: _ShellState) -> bool:
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        if var in state.vars and state.vars.get(var) != os.environ.get(var):
            return True
    i = 1
    while i < len(toks):
        t = toks[i]
        if t in ("--git-dir", "--work-tree"):
            return True
        if t.startswith("--git-dir=") or t.startswith("--work-tree="):
            return True
        if t in ("-C", "-c", "--namespace", "--config-env", "--super-prefix", "--attr-source"):
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    return False


def _git_active_or_rebasing_branch(wt_dir: str) -> Optional[str]:
    """Return current branch name, or the rebasing head-name branch when detached inside an active rebase."""
    try:
        res = subprocess.run(["git", "-C", wt_dir, "branch", "--show-current"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    cur = res.stdout.strip()
    if cur:
        return cur
    # Detached HEAD is only permitted when continuing/aborting an active rebase on a feature branch.
    try:
        gdir_res = subprocess.run(["git", "-C", wt_dir, "rev-parse", "--git-dir"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if gdir_res.returncode != 0 or not gdir_res.stdout.strip():
        return None
    gdir = Path(gdir_res.stdout.strip())
    if not gdir.is_absolute():
        gdir = (Path(wt_dir) / gdir).resolve()
    for sub in ("rebase-merge", "rebase-apply"):
        head_name = gdir / sub / "head-name"
        if head_name.is_file():
            raw = head_name.read_text(encoding="utf-8", errors="ignore").strip()
            if raw.startswith("refs/heads/"):
                return raw[len("refs/heads/") :]
            return raw or None
    return None


def _is_git_rebase_branch_switch(rest: list[str]) -> bool:
    """True if `git rebase` passes a `<branch>` positional arg that would switch away from the current branch."""
    pos: list[str] = []
    i = 0
    n = len(rest)
    after_dd = False
    while i < n:
        t = rest[i]
        if not after_dd and t == "--":
            after_dd = True
            i += 1
            continue
        if not after_dd and t.startswith("-"):
            if t in GIT_REBASE_VAL_FLAGS:
                i += 2 if i + 1 < n else 1
                continue
            i += 1
            continue
        pos.append(t)
        i += 1
    # `git rebase <upstream>` or `git rebase --onto <newbase> <upstream>` has <=1 positional arg;
    # a 2nd positional arg is `<branch>` and switches branches.
    return len(pos) > 1


def _is_git_checkout_file_restore(rest: list[str]) -> bool:
    """True only for file-restore forms (`git checkout -- <path>`, `--ours`/`--theirs`), never branch switching."""
    if not rest:
        return False
    for t in rest:
        if t == "--":
            break
        if t in ("-b", "-B", "--orphan", "-t", "--track", "--detach"):
            return False
        if t.startswith(("-b", "-B")) and not t.startswith("--") and len(t) > 2:
            return False
    return "--" in rest or "--ours" in rest or "--theirs" in rest


def _is_worker_isolated_git_allowed(
    sub: Optional[str],
    rest: list[str],
    git_c: Optional[str],
    exp_toks: list[str],
    cmd_state: _ShellState,
    ctx: PolicyContext,
) -> bool:
    """Permit safe local-worktree Git operations for `worker` strictly inside its isolated non-protected feature worktree."""
    if ctx.role != "worker" or not sub:
        return False
    allowed_real = os.path.realpath(str(ctx.allowed_root))
    main_real = os.path.realpath(str(ctx.main_repo))
    if not allowed_real or allowed_real == main_real:
        return False
    if _git_has_explicit_repo_override(exp_toks, cmd_state):
        return False

    if git_c:
        expanded_c = os.path.expanduser(git_c)
        if not os.path.isabs(expanded_c):
            if cmd_state.cwd_unknown:
                return False
            target_dir = os.path.normpath(os.path.join(cmd_state.cwd, expanded_c))
        else:
            target_dir = os.path.normpath(expanded_c)
    else:
        if cmd_state.cwd_unknown:
            return False
        target_dir = cmd_state.cwd

    resolved_target = os.path.realpath(target_dir)
    if not layout.is_within(resolved_target, allowed_real):
        return False
    top, _ = layout.resolve_repo(resolved_target)
    if not top or os.path.realpath(str(top)) != allowed_real:
        return False

    if sub == "checkout":
        if not _is_git_checkout_file_restore(rest):
            return False
    elif sub not in GIT_WORKER_WORKTREE_LOCAL_WRITES:
        return False

    if sub == "add":
        for t in rest:
            if t == "--":
                break
            if t in ("-f", "--force") or (t.startswith("-") and not t.startswith("--") and "f" in t[1:]):
                return False
    elif sub == "fetch":
        for t in rest:
            if not t.startswith("-") and ":" in t:
                return False
    elif sub == "rebase":
        if _is_git_rebase_branch_switch(rest):
            return False

    branch = _git_active_or_rebasing_branch(allowed_real)
    if not branch:
        return False
    forbidden = set(ctx.protected_branches)
    if ctx.default_branch:
        forbidden.add(ctx.default_branch)
    if branch in forbidden:
        return False
    return True


def _is_destructive_rm(toks: list[str]) -> bool:
    if os.path.basename(toks[0]) != "rm":
        return False
    has_r = False
    has_f = False
    targets: list[str] = []
    after_dd = False
    for t in toks[1:]:
        if not after_dd and t == "--":
            after_dd = True
            continue
        if not after_dd and t.startswith("--"):
            if t == "--recursive":
                has_r = True
            elif t == "--force":
                has_f = True
            continue
        if not after_dd and t.startswith("-") and len(t) > 1:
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
    if sub in ("sandbox", "pr", "preview", "config") and len(toks) > idx + 1:
        return f"{sub} {toks[idx + 1]}"
    return sub


def _config_set_weakening_flag(toks: list[str]) -> Optional[str]:
    for t in toks:
        opt = t.split("=", 1)[0]
        if opt in FGIT_CONFIG_HUMAN_ONLY_FLAGS:
            return opt
    return None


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


def _extract_sed_inplace_targets(args: list[str]) -> list[str]:
    in_place = False
    in_place_separate = False
    has_expr_flag = False
    pos: list[str] = []
    i = 0
    n = len(args)
    after_dd = False
    while i < n:
        t = args[i]
        if not after_dd and t == "--":
            after_dd = True
            i += 1
            continue
        if not after_dd and t.startswith("-") and t != "-":
            if t == "-i":
                in_place = True
                in_place_separate = True
                i += 1
                continue
            if t.startswith("-i") or t == "--in-place" or t.startswith("--in-place="):
                in_place = True
                i += 1
                continue
            if t in ("-e", "-f", "--expression", "--file"):
                has_expr_flag = True
                i += 2 if i + 1 < n else 1
                continue
            if t.startswith(("-e", "-f", "--expression=", "--file=")):
                has_expr_flag = True
                i += 1
                continue
            i += 1
            continue
        pos.append(t)
        i += 1
    if not in_place or not pos:
        return []
    # Handle BSD `sed -i '' ...` / `sed -i .bak ...` vs GNU `sed -i 's/...' file`.
    if in_place_separate and len(pos) >= 2 and (pos[0] == "" or (pos[0].startswith(".") and "/" not in pos[0])):
        pos = pos[1:]
    if has_expr_flag:
        return [p for p in pos if p]
    return [p for p in pos[1:] if p]


def _extract_perl_ruby_inplace_targets(args: list[str]) -> list[str]:
    in_place = False
    pos: list[str] = []
    val_flags = frozenset({"-e", "-E", "-I", "-M", "-m", "-r", "-C", "-x", "-F"})
    i = 0
    n = len(args)
    after_dd = False
    while i < n:
        t = args[i]
        if not after_dd and t == "--":
            after_dd = True
            i += 1
            continue
        if not after_dd and t.startswith("-") and t != "-":
            if t == "-i" or t.startswith("-i"):
                in_place = True
                i += 1
                continue
            if not t.startswith("--") and "i" in t[1:] and all(c in "iIpnaelw0" for c in t[1:]):
                in_place = True
                i += 1
                continue
            if t in val_flags:
                i += 2 if i + 1 < n else 1
                continue
            i += 1
            continue
        pos.append(t)
        i += 1
    return pos if in_place else []


def _extract_positional_args(args: list[str], val_flags: frozenset[str]) -> tuple[list[str], Optional[str]]:
    pos: list[str] = []
    target_dir: Optional[str] = None
    i = 0
    n = len(args)
    after_dd = False
    while i < n:
        t = args[i]
        if not after_dd and t == "--":
            after_dd = True
            i += 1
            continue
        if not after_dd and t.startswith("-") and t != "-":
            if t in ("-t", "--target-directory") and i + 1 < n:
                target_dir = args[i + 1]
                i += 2
                continue
            if t.startswith("--target-directory="):
                target_dir = t.split("=", 1)[1]
                i += 1
                continue
            if t in val_flags:
                i += 2 if i + 1 < n else 1
                continue
            i += 1
            continue
        pos.append(t)
        i += 1
    return pos, target_dir


def _extract_shell_write_targets(toks: list[str]) -> tuple[list[str], list[str]]:
    """Return `(write_file_targets, mkdir_dir_targets)` for a single expanded shell command."""
    if not toks:
        return [], []
    exe = os.path.basename(toks[0])
    args = toks[1:]

    if exe == "sed":
        return _extract_sed_inplace_targets(args), []
    if exe in ("perl", "ruby"):
        return _extract_perl_ruby_inplace_targets(args), []
    if exe in ("cp", "mv", "install", "ln"):
        val_flags = frozenset({"-S", "--suffix", "-m", "-o", "-g", "-b", "--backup"})
        pos, target_dir = _extract_positional_args(args, val_flags)
        targets: list[str] = []
        if target_dir:
            if pos:
                for src in pos:
                    targets.append(os.path.join(target_dir, os.path.basename(src.rstrip("/"))))
            else:
                targets.append(target_dir)
            if exe == "mv":
                targets.extend(pos)
        elif len(pos) >= 2:
            dest = pos[-1]
            srcs = pos[:-1]
            if dest.endswith("/") and len(srcs) >= 1:
                for src in srcs:
                    targets.append(os.path.join(dest, os.path.basename(src.rstrip("/"))))
            else:
                targets.append(dest)
            if exe == "mv":
                targets.extend(srcs)
        elif len(pos) == 1 and exe == "install":
            targets.append(pos[0])
        return targets, []
    if exe == "tee":
        pos, _ = _extract_positional_args(args, frozenset())
        return [p for p in pos if p != "-"], []
    if exe == "rm":
        pos, _ = _extract_positional_args(args, frozenset())
        return pos, []
    if exe == "touch":
        pos, _ = _extract_positional_args(args, frozenset({"-t", "-d", "-r", "--date", "--reference"}))
        return pos, []
    if exe == "truncate":
        pos, _ = _extract_positional_args(args, frozenset({"-s", "-r", "--size", "--reference"}))
        return pos, []
    if exe == "sponge":
        pos, _ = _extract_positional_args(args, frozenset())
        return pos, []
    if exe == "dd":
        return [a[3:] for a in args if a.startswith("of=") and len(a) > 3], []
    if exe == "mkdir":
        pos, _ = _extract_positional_args(args, frozenset({"-m", "--mode", "-Z"}))
        return [], pos
    return [], []


def _check_resolved_target(
    raw_target: str,
    state: _ShellState,
    ctx: PolicyContext,
    *,
    is_mkdir: bool = False,
    suffix: str = "",
) -> Optional[tuple[str, str]]:
    if not raw_target:
        return None
    if not is_mkdir and "ORCA_CHAT_SCRATCH_DIR" in raw_target and is_inline_visual_path(raw_target):
        return inline_visual_error(raw_target, ctx)

    target = _expand_token(raw_target, state)
    if "$" in target or "`" in target:
        # Unresolved dynamic path: still block obvious protected harness filenames.
        if ctx.role is not None and not is_mkdir:
            base = Path(target).name
            if base in PROTECTED_BASENAMES:
                return ("RBAC", f"[RBAC:{ctx.role_label}] Protected harness file cannot be modified: {base}. Alternative: leave harness files untouched.")
        return None
    if target in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "&1", "&2", "-") or target.startswith("/dev/fd/") or target.endswith(":"):
        return None

    expanded_path = os.path.expanduser(target)
    if state.cwd_unknown and not os.path.isabs(expanded_path):
        if not is_mkdir and is_orca_chat_scratch_visual(target, ctx):
            return inline_visual_error(target, ctx)
        if ctx.role is not None and not is_mkdir:
            base = Path(expanded_path).name
            if base in PROTECTED_BASENAMES:
                return ("RBAC", f"[RBAC:{ctx.role_label}] Protected harness file cannot be modified: {base}. Alternative: leave harness files untouched.")
        return None

    effective_ctx = replace(ctx, cwd=state.cwd)
    err = check_mkdir_path(target, effective_ctx) if is_mkdir else check_write_path(target, effective_ctx)
    if err:
        return (err[0], f"{err[1]}{suffix}") if suffix else err
    return None


def _check_inline_script_guards(exe: str, raw_toks: list[str], exp_toks: list[str], cmd: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    if not (exe.startswith("python") or exe in SHELL_SCRIPT_EXES):
        return None
    joined = " ".join(raw_toks) + " " + " ".join(exp_toks)
    if ("ORCA_CHAT_SCRATCH_DIR" in joined or "orca/chat-scratch" in joined) and SCRIPT_VISUAL_HINT_RE.search(joined):
        return inline_visual_error("ORCA_CHAT_SCRATCH_DIR", ctx)
    if ctx.role is not None:
        # Check for inline script edits targeting protected harness or factory state files.
        script_text = " ".join(exp_toks[1:])
        for marker in SCRIPT_PROTECTED_MARKERS:
            if marker in script_text and SCRIPT_WRITE_HINT_RE.search(script_text):
                alt = (
                    f'use `{layout.GIT_BIN} config set` (concierge) or ask the user to update `{marker}`.'
                    if marker == "factory.json"
                    else "leave harness and `.factory/` state files untouched."
                )
                return ("RBAC", f"[RBAC:{ctx.role_label}] Protected harness file cannot be modified via `{exe}`: {marker}. Alternative: {alt}")
    return None


def check_shell(cmd: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    role = ctx.role
    label = ctx.role_label
    can_raw_git_write = role is None
    can_gh_write = role in ("concierge", None)
    can_orca_spawn = role in ("concierge", "task-lead", None)

    init_cwd = ctx.cwd or os.getcwd()
    state = _ShellState(
        cwd=init_cwd,
        oldpwd=init_cwd,
        vars={k: v for k, v in os.environ.items() if k != "_"},
    )
    state_stack: list[_ShellState] = []
    in_pipeline = False

    for action in _parse_shell_actions(cmd):
        if action.kind == "push":
            state_stack.append(state.copy())
            in_pipeline = False
            continue
        if action.kind == "pop":
            if state_stack:
                state = state_stack.pop()
            in_pipeline = False
            continue

        raw_cmd_toks = list(action.tokens)
        redirects = list(action.redirects)
        is_pipe_segment = in_pipeline or action.sep_after in ("|", "|&")
        eval_state = state.copy() if is_pipe_segment else state

        assigns, rest_toks = _split_assignments_and_prefixes(raw_cmd_toks)
        if not rest_toks:
            for k, v in assigns:
                eval_state.vars[k] = _expand_token(v, eval_state)
            cmd_state = eval_state
        else:
            cmd_state = eval_state.copy() if assigns else eval_state
            for k, v in assigns:
                cmd_state.vars[k] = _expand_token(v, cmd_state)

        exp_toks = [_expand_token(t, cmd_state) for t in rest_toks]
        effective_ctx = replace(ctx, cwd=cmd_state.cwd)

        if exp_toks:
            if _is_destructive_rm(exp_toks):
                return ("SAFETY", f"[SAFETY:{label}] Destructive command blocked. Alternative: use a non-destructive command or ask the user explicitly.")

            exe = os.path.basename(exp_toks[0])

            for t in exp_toks[1:]:
                if is_orca_inline_visual_skill(t):
                    return inline_visual_error(t, effective_ctx)
            if exe in ("printenv", "env") and any(t == "ORCA_CHAT_SCRATCH_DIR" for t in exp_toks[1:]):
                return inline_visual_error("ORCA_CHAT_SCRATCH_DIR", effective_ctx)

            script_err = _check_inline_script_guards(exe, rest_toks, exp_toks, cmd, effective_ctx)
            if script_err:
                return script_err

            write_files, mkdir_dirs = _extract_shell_write_targets(exp_toks)
            for target in write_files:
                err = _check_resolved_target(target, cmd_state, ctx)
                if err:
                    return err
            for target_dir in mkdir_dirs:
                err = _check_resolved_target(target_dir, cmd_state, ctx, is_mkdir=True)
                if err:
                    return err

            if exe == "git":
                sub, rest, git_c = _git_subcmd_and_rest(exp_toks)
                if _is_destructive_git(sub, rest):
                    return ("SAFETY", f"[SAFETY:{label}] Destructive command blocked. Alternative: use a non-destructive command or ask the user explicitly.")
                if sub == "push":
                    pb = _push_targets_protected(rest, git_c, effective_ctx)
                    if pb:
                        return (
                            "SAFETY",
                            f"[SAFETY:{label}] Direct push to protected branch `{pb}` is blocked. "
                            "Alternative: push to a feature branch and open a PR after explicit approval.",
                        )
                if (
                    not _is_git_readonly(sub, rest)
                    and not can_raw_git_write
                    and not _is_worker_isolated_git_allowed(sub, rest, git_c, exp_toks, cmd_state, effective_ctx)
                ):
                    if role == "task-lead":
                        alt = (
                            "use task-scoped `factory-git` wrappers (`start`, `finish`, `push`, `rebase`, `pr create|edit`, `sandbox ...`) "
                            "or delegate in-worktree conflict resolution (`git fetch`/`rebase`/`merge`) to `worker`."
                        )
                    elif role == "concierge":
                        alt = (
                            "use `factory-git close` / `factory-git sandbox ...` / `gh` for integration & issue ops, "
                            "or delegate task-scoped git operations to `task-lead`."
                        )
                    elif role == "worker":
                        alt = (
                            "local non-destructive Git (`fetch`, `rebase`, `merge`, `add`, `commit`, `restore`) is allowed only inside your isolated worktree on a non-protected feature branch; "
                            "`git push`, branch switching, worktree lifecycle, and main-checkout mutations belong to `task-lead` / `concierge` via `factory-git`."
                        )
                    else:
                        alt = "use read-only git (`git status`, `git diff`, `git log`, `git worktree list`, `git branch -avv`) and let `task-lead` or `concierge` run `factory-git`."
                    return (
                        "GIT-GATE",
                        f"[GIT-GATE:{label}] Raw write `git {sub}` is blocked for declared factory sessions to protect the main checkout and branch invariants. Alternative: {alt}",
                    )

            if exe == "gh":
                s1 = exp_toks[1] if len(exp_toks) > 1 else ""
                pair = f"{s1} {exp_toks[2]}".strip() if len(exp_toks) > 2 else s1
                is_gh_ro = s1 in GH_READONLY or pair in GH_READONLY or (s1 == "api" and _is_gh_api_readonly(exp_toks[2:]))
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
                err = check_gh_markdown_bold(exp_toks, cmd, effective_ctx)
                if err:
                    return err

            fgit_sub = _factory_git_subcmd(exp_toks)
            if fgit_sub is not None and role is not None and fgit_sub not in FGIT_READONLY_SUBCMDS:
                if fgit_sub in FGIT_ORCH_SUBCMDS and not can_orca_spawn:
                    return (
                        "RBAC",
                        f"[RBAC:{label}] `factory-git {fgit_sub}` is prohibited for `{label}`. "
                        "Alternative: report back to your coordinator via `orca orchestration send`.",
                    )
                if role == "concierge" and fgit_sub == "launch":
                    target_role, _, has_task = _launch_flags(exp_toks)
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
                    target_role, _, _ = _launch_flags(exp_toks)
                    if target_role != "task-lead":
                        return (
                            "RBAC",
                            f"[RBAC:concierge] Direct `followup` to `{target_role or 'worker'}` is restricted to `task-lead`. "
                            f'Alternative: steer the task via `{layout.GIT_BIN} followup --repo "{ctx.main_repo}" --role task-lead --task <id> --spec-file <path>` (or `launch --role task-lead --task <id>`).',
                        )
                if role == "task-lead" and fgit_sub == "launch":
                    target_role, _, _ = _launch_flags(exp_toks)
                    if target_role == "task-lead":
                        return (
                            "RBAC",
                            "[RBAC:task-lead] Nested `task-lead` launch is prohibited to keep orchestration strictly two-tiered. "
                            "Alternative: launch leaf roles (`researcher`, `planner`, `architect`, `designer`, `worker`, `reviewer`).",
                        )
                if role == "task-lead" and fgit_sub == "followup":
                    target_role, _, _ = _launch_flags(exp_toks)
                    if target_role == "task-lead":
                        return (
                            "RBAC",
                            "[RBAC:task-lead] `task-lead` cannot send `followup` to another `task-lead`. "
                            "Alternative: send `followup` only to `worker` or `reviewer` helpers.",
                        )
                if fgit_sub == "config set":
                    weak_flag = _config_set_weakening_flag(exp_toks)
                    if weak_flag is not None:
                        return (
                            "GIT-GATE",
                            f"[GIT-GATE:{label}] `factory-git config set {weak_flag}` weakens safety/autonomy boundaries and is restricted to undeclared human sessions. "
                            "Alternative: ask the user to run this command directly (concierge may only add checks/protected branches or update preview/workDir).",
                        )
                if fgit_sub in FGIT_GIT_WRITE_SUBCMDS:
                    allowed_fgit = (
                        FGIT_TASK_LEAD_WRITE_SUBCMDS
                        if role == "task-lead"
                        else (FGIT_CONCIERGE_WRITE_SUBCMDS if role == "concierge" else frozenset())
                    )
                    if fgit_sub not in allowed_fgit:
                        if role == "task-lead":
                            alt = (
                                "ask `concierge` to register checks/settings via `factory-git config set`, "
                                "or report back via `worker_done` so `concierge` can run approval-gated `factory-git close`."
                                if fgit_sub == "config set"
                                else "report back to `concierge` via `worker_done` so `concierge` can run approval-gated `factory-git close`."
                            )
                        elif role == "concierge":
                            alt = f'delegate task-scoped git operations via `{layout.GIT_BIN} launch --repo "{ctx.main_repo}" --role task-lead ...`.'
                        else:
                            alt = "let `task-lead` (for task worktrees/commits/PRs) or `concierge` (for close/config/cleanup) run `factory-git`."
                        return (
                            "GIT-GATE",
                            f"[GIT-GATE:{label}] `factory-git {fgit_sub}` is not permitted for `{label}`. Alternative: {alt}",
                        )

            if exe in ("orca", "orca-dev"):
                sub = exp_toks[1] if len(exp_toks) > 1 else ""
                sub2 = exp_toks[2] if len(exp_toks) > 2 else ""
                is_report = sub == "orchestration" and (
                    sub2 in ORCA_ORCH_REPORT_SUBCMDS
                    or (sub2 == "task-update" and _is_orca_task_update_note_only(exp_toks[3:]))
                )
                if sub in ORCA_SPAWN_SUBCMDS and not is_report and not can_orca_spawn:
                    cmd_label = f"orca {sub} {sub2}".strip()
                    return (
                        "RBAC",
                        f"[RBAC:{label}] `{cmd_label}` is prohibited for `{label}`. "
                        "Alternative: use `orca orchestration send` / `ask` / `reply` to report back to your coordinator.",
                    )
                if role is not None and sub == "orchestration" and sub2 == "worker-start":
                    return (
                        "LAUNCH-GATE",
                        f"[LAUNCH-GATE:{label}] Do not invoke raw `orca orchestration worker-start` directly. "
                        f"Alternative: use `{layout.GIT_BIN} launch --repo \"{ctx.main_repo}\" --role task-lead|researcher|planner|architect|designer|worker|reviewer [--playbook <name>] ...` "
                        "so the role token, playbook, opposite-vendor reviewer, and discussion context are wired deterministically.",
                    )

        for raw_target in redirects:
            err = _check_resolved_target(raw_target, cmd_state, ctx, suffix=" (shell redirection)")
            if err:
                return err
            expanded_target = _expand_token(raw_target, cmd_state)
            if "$" not in expanded_target and is_markdown_path(expanded_target):
                for hb in extract_heredoc_bodies(cmd):
                    hits = find_markdown_bold(hb)
                    if hits:
                        return markdown_bold_error(hits, expanded_target, effective_ctx)
                if exp_toks and os.path.basename(exp_toks[0]) in ("echo", "printf"):
                    hits = find_markdown_bold(" ".join(exp_toks[1:]))
                    if hits:
                        return markdown_bold_error(hits, expanded_target, effective_ctx)

        if not is_pipe_segment:
            if rest_toks:
                _apply_shell_builtin_state(rest_toks, state)
            if exp_toks:
                state.last_arg = exp_toks[-1]

        in_pipeline = action.sep_after in ("|", "|&")

    return None
