"""Role × action permission policy for PreToolUse.

Hides:
- Which tools are write tools, shell tools, and hidden subagent tools
- Path rules for protected wiring, `.factory/` state, `docs_dir`, worktree boundaries, and managed repos
- Shell command checks via standard `shlex` tokenization:
  destructive safety, git/gh gates, `factory-git` role gate, `LAUNCH-GATE`, and redirection targets
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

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
READ_TOOLS = frozenset({"read_file", "read", "view_file", "view_file_outline", "view_code_item"})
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
    {"-a", "--all", "-r", "--remotes", "-l", "--list", "-v", "-vv", "--verbose", "--show-current", "-i", "--ignore-case", "--no-color", "--no-column", "--no-abbrev"}
)
GIT_BRANCH_READONLY_OPT_VAL_FLAGS = frozenset({"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--color", "--column", "--abbrev"})
GIT_BRANCH_READONLY_REQ_VAL_FLAGS = frozenset({"--sort", "--format"})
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
GH_ADVISOR_ALLOWED = frozenset(
    {
        "issue create",
        "issue edit",
        "issue comment",
    }
)
CONCIERGE_READABLE_DOC_EXTS = frozenset({".md", ".mdx"})
ORCA_SPAWN_SUBCMDS = frozenset({"worktree", "agent", "orchestration"})
ORCA_ORCH_REPORT_SUBCMDS = frozenset({"send", "ask", "reply", "worker-done", "inbox", "check", "worker-show", "worker-list", "task-list"})

FGIT_READONLY_SUBCMDS = frozenset({"status", "quota", "git-agent"})
FGIT_ORCH_SUBCMDS = frozenset({"launch", "close-session", "register-session"})
FGIT_GIT_WRITE_SUBCMDS = frozenset({"init", "start", "finish", "close"})

PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", re.M)
SUBSHELL_RE = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")
HEREDOC_DELIM_RE = re.compile(r"(-?)\s*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\([^\s;&|()<>]+)|([A-Za-z_][A-Za-z0-9_.-]*))")
ASSIGN_RE = re.compile(r"(?:^|[\s;&|(])([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;&|)]*)")

SEGMENT_SEPS = frozenset({"&&", "||", ";", "|", "|&", "&", "(", ")", "\n"})
REDIRECT_OPS = frozenset({">", ">>", "&>", "&>>", ">|"})


@dataclass(frozen=True)
class PolicyContext:
    role: Optional[str]  # "concierge" | "advisor" | "designer" | "worker" | "operator" | None (undeclared)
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
        return None
    try:
        ignored = subprocess.run(["git", "-C", str(top), "check-ignore", "-q", resolved], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ignored = False
    if ignored:
        return None
    mine = os.path.realpath(str(main_checkout)) == os.path.realpath(str(ctx.main_repo))
    return "リポが追跡するソースは、ワーカー・レビュー・コミットを通す" if mine else "ほかの工場リポのソースは、そのリポの窓口の担当"


def check_concierge_read_path(raw_path: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    """Keep concierge context clean by blocking direct reads of tracked product source/test files."""
    if ctx.role != "concierge":
        return None
    resolved = os.path.realpath(raw_path if os.path.isabs(raw_path) else os.path.join(ctx.cwd or os.getcwd(), raw_path))

    if (
        layout.is_within(resolved, ctx.docs_dir)
        or layout.is_within(resolved, ctx.tmp_dir)
        or layout.is_within(resolved, layout.ENGINE_ROOT)
        or any(layout.is_within(resolved, d) for d in ctx.scratch_dirs)
    ):
        return None
    for root in {ctx.worktree_root, ctx.main_repo}:
        if layout.is_within(resolved, os.path.realpath(os.path.join(str(root), ".factory"))):
            return None
    if layout.is_any_worktree_design_path(resolved):
        return None

    if Path(resolved).suffix.lower() in CONCIERGE_READABLE_DOC_EXTS:
        return None

    top, main_checkout = layout.resolve_repo(os.path.dirname(resolved))
    if not top or not main_checkout or not layout.config_path(main_checkout).is_file():
        return None
    try:
        ignored = subprocess.run(["git", "-C", str(top), "check-ignore", "-q", resolved], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ignored = False
    if ignored:
        return None

    return (
        "CONTEXT-GUARD",
        f"[CONTEXT-GUARD:concierge] 窓口がプロダクトのソース・テストを直接読むとコンテキストが肥大化します（{resolved}）。"
        f'Alternative: 調査担当（`{layout.GIT_BIN} launch --repo "{ctx.main_repo}" --role advisor ...`）に調査・要約させてください。'
        f"作業フォルダ（`{ctx.docs_dir}`）や `.factory/`・`/tmp/factory/` は窓口がそのまま読めます。",
    )


def check_write_path(raw_path: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    role = ctx.role
    label = ctx.role_label
    resolved = os.path.realpath(raw_path if os.path.isabs(raw_path) else os.path.join(ctx.cwd or os.getcwd(), raw_path))

    # 1. Protected factory wiring files (no declared non-operator session edits these by hand)
    if role not in ("operator", None):
        norm = resolved.replace("\\", "/")
        for prot in layout.PROTECTED_PATHS:
            if norm.endswith("/" + prot):
                return ("RBAC", f"[RBAC:{label}] Protected harness file cannot be modified: {prot}. Alternative: leave harness files untouched.")

    # 2. Well-defined factory document folder (checked before `.factory/` because default docs_dir is `.factory/work`)
    if layout.is_within(resolved, ctx.docs_dir):
        if role == "designer":
            return (
                "RBAC",
                f"[RBAC:designer] デザイナーは共有作業フォルダ `{ctx.docs_dir}` へ書き込めない（{resolved}）。"
                f"Alternative: デザイン成果物（`design.html`・`design.md`）は隔離 worktree の `.factory/design/` に閉じ込める。",
            )
        if role is None or layout.is_allowed_doc(resolved, ctx.docs_dir):
            return None
        return (
            "RBAC",
            f"[RBAC:{label}] 作業フォルダ `{ctx.docs_dir}` に置けるのは決まった工場ファイルだけ（{resolved}）。"
            f"Alternative: 置いてよいのは `handoff.md`、`decisions/<主題>.md`、`active/<task>/{{review.md,draft.md,report.md}}` のみ。"
            f"デザイン成果物は隔離 worktree 内の `.factory/design/` に閉じ込め、Git 依頼文・起動用 spec・試作スクリプト・中間 JSON/HTML は一時置き場 `{ctx.tmp_dir}` に書く。",
        )

    # 3. Every agent's own scratch area & `/tmp/factory/<repo>`
    if any(layout.is_within(resolved, d) for d in ctx.scratch_dirs):
        return None

    # 4. `.factory/` is reserved for factory state files (except `.factory/project-rule.md` for non-worker/designer roles
    #    and isolated worktree `.factory/design/` artifacts for designer sessions)
    for root in {ctx.worktree_root, ctx.main_repo}:
        fdir = os.path.realpath(os.path.join(str(root), ".factory"))
        if layout.is_within(resolved, fdir):
            if role not in ("worker", "designer") and resolved == os.path.realpath(str(layout.project_rule_path(ctx.main_repo))):
                return None
            if role == "designer" and layout.is_allowed_design_doc(resolved, ctx.allowed_root, ctx.main_repo):
                return None
            return (
                "RBAC",
                f"[RBAC:{label}] `.factory/` は工場の状態ファイル専用で、書き込めない（{resolved}）。"
                f"Alternative: 調査・レビュー・引き継ぎは作業フォルダ `{ctx.docs_dir}` に書く。"
                f"デザイン成果物（`design.html`・`design.md`）は隔離 worktree の `.factory/design/` に書く（`designer` 専用）。"
                f"このリポにしかない決まりだけは `.factory/{layout.REPO_RULES}` に書ける（worker・designer 除く）。",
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
                f"[RBAC:concierge] {why}（{resolved}）。Alternative: 常駐 Git で worktree を作り、`factory-git launch` でワーカーへ渡す。"
                "リポが追跡していないファイルと、リポの外のファイルは窓口が自分で編集できる。",
            )
        return None

    if role in ("advisor", "designer", "operator"):
        return (
            "RBAC",
            f"[RBAC:{role}] Source code editing is prohibited for `{role}` ({resolved}). "
            f"Alternative: Write notes/reviews in `{ctx.docs_dir}` (`advisor`), design artifacts in an isolated worktree's `.factory/design/` (`designer`), or temporary files in `{ctx.tmp_dir}`.",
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
        cur = _strip_heredoc_bodies(queue.pop(0))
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


def _is_git_readonly(sub: Optional[str], rest: list[str]) -> bool:
    if not sub:
        return True
    if sub in GIT_READONLY:
        return True
    if sub == "worktree" and rest and rest[0] == "list":
        return True
    if sub == "branch":
        return _is_git_branch_readonly(rest)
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


def _expand_vars(target: str, cmd: str) -> str:
    if "$" not in target:
        return target
    known = {**os.environ, **{m.group(1): m.group(2).strip("\"'") for m in ASSIGN_RE.finditer(cmd)}}
    for _ in range(3):
        target = re.sub(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", lambda m: known.get(m.group(1), m.group(0)), target)
    return target


def _factory_git_subcmd(toks: list[str]) -> Optional[str]:
    exe = os.path.basename(toks[0])
    if exe == "factory-git":
        return toks[1] if len(toks) > 1 else ""
    if exe.startswith("python") and len(toks) >= 2 and os.path.basename(toks[1]) == "factory_git.py":
        return toks[2] if len(toks) > 2 else ""
    return None


def _check_shell(cmd: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    role = ctx.role
    label = ctx.role_label
    can_git_write = role in ("operator", None)
    can_orca_spawn = role in ("concierge", "operator", None)

    for raw_cmd_toks, redirects in _parse_command_segments(cmd):
        toks = _strip_cmd_prefixes(raw_cmd_toks)
        if toks:
            if _is_destructive_rm(toks):
                return ("SAFETY", f"[SAFETY:{label}] Destructive command blocked. Alternative: use a non-destructive command or ask the user explicitly.")

            exe = os.path.basename(toks[0])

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
                if not _is_git_readonly(sub, rest) and not can_git_write:
                    return (
                        "GIT-GATE",
                        f"[GIT-GATE:{label}] `git {sub}` is restricted to the resident operator session (ROLE=operator). "
                        "Alternative: use read-only git (`git status`, `git diff`, `git log`, `git worktree list`, `git branch --show-current`) "
                        "or delegate write operations to the resident operator session via `orca orchestration send`.",
                    )

            if exe == "gh":
                s1 = toks[1] if len(toks) > 1 else ""
                pair = f"{s1} {toks[2]}".strip() if len(toks) > 2 else s1
                advisor_ok = role == "advisor" and pair in GH_ADVISOR_ALLOWED
                if s1 not in GH_READONLY and pair not in GH_READONLY and not can_git_write and not advisor_ok:
                    return (
                        "GIT-GATE",
                        f"[GIT-GATE:{label}] `gh {pair}` is restricted to the resident operator session (ROLE=operator). "
                        "Alternative: delegate `gh issue` / `gh pr` write operations to the resident operator session via `orca orchestration send`.",
                    )

            fgit_sub = _factory_git_subcmd(toks)
            if fgit_sub is not None and role is not None and fgit_sub not in FGIT_READONLY_SUBCMDS:
                if fgit_sub in FGIT_ORCH_SUBCMDS and not can_orca_spawn:
                    return (
                        "RBAC",
                        f"[RBAC:{label}] `factory-git {fgit_sub}` is prohibited for `{label}`. "
                        "Alternative: report back to the concierge via `orca orchestration send`.",
                    )
                if fgit_sub in FGIT_GIT_WRITE_SUBCMDS and not can_git_write:
                    return (
                        "GIT-GATE",
                        f"[GIT-GATE:{label}] `factory-git {fgit_sub}` is restricted to the resident operator session (ROLE=operator). "
                        "Alternative: delegate worktree/commit/close operations to the resident operator session via `orca orchestration send`.",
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
                        f"Alternative: use `{layout.GIT_BIN} launch --repo \"{ctx.main_repo}\" --role worker|designer|advisor|operator [--playbook <name>] ...` "
                        "so the role token, playbook, opposite-vendor reviewer, and discussion context are wired deterministically.",
                    )

        for raw_target in redirects:
            target = _expand_vars(raw_target, cmd)
            if "$" in target:
                continue
            if target in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "&1", "&2", "-") or target.startswith("/dev/fd/") or target.endswith(":"):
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
            f"Spawn a visible Orca session via `{layout.GIT_BIN} launch --repo \"{ctx.main_repo}\" --role worker|designer|advisor|operator [--playbook <name>] ...`."
            if ctx.role == "concierge"
            else "Do not spawn hidden subagents; finish your scoped task and report back to the concierge."
        )
        err = ("VISIBILITY", f"[VISIBILITY:{ctx.role_label}] Hidden subagent tool `{name}` is disabled so all delegated sessions stay visible in Orca. Alternative: {alt}")
    elif name in WRITE_TOOLS:
        for p in event.target_paths:
            err = check_write_path(p, ctx)
            if err:
                break
    elif name in READ_TOOLS and ctx.role == "concierge":
        for p in event.target_paths:
            err = check_concierge_read_path(p, ctx)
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
