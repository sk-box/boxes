"""Output style checks (Markdown bold prohibition across writes, patches, heredocs, and gh bodies)."""

from __future__ import annotations

import os
import re
from collections import Counter
from pathlib import Path
from typing import Any, Optional

from factory.policy.paths import PATCH_PATH_RE, PolicyContext

MARKDOWN_EXTS = frozenset({".md", ".mdx"})
GH_BODY_SUBCMDS = frozenset({"issue create", "issue edit", "issue comment", "pr create", "pr edit", "pr comment"})

MD_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
MD_INLINE_CODE_RE = re.compile(r"(`+)[^\n]*?\1")
MD_HR_RE = re.compile(r"^\s*(?:[*_-]\s*){3,}$")
MD_BOLD_STAR_RE = re.compile(r"(?<![*/\\])(\*{2,3})(?!\*)(?!\s)(?:[^*\n]|(?<!\*)\*(?!\*))+?(?<!\s)(?<!\\)\1(?![*/])")
MD_BOLD_UNDER_RE = re.compile(
    r"(?:^|(?<=[\s(\[「『（【]))(__)(?!_)(?!\s)(?:[^_\n]|(?<!_)_(?!_))+?(?<!\s)\1(?=$|[\s)\]」』）】.,;:!?。、])"
)
MD_DUNDER_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
HEREDOC_DELIM_RE = re.compile(r"(-?)\s*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\([^\s;&|()<>]+)|([A-Za-z_][A-Za-z0-9_.-]*))")
ASSIGN_RE = re.compile(r"(?:^|[\s;&|(])([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;&|)]*)")


def is_markdown_path(raw_path: str) -> bool:
    return Path(raw_path).suffix.lower() in MARKDOWN_EXTS


def expand_vars(target: str, cmd: str) -> str:
    if "$" not in target:
        return target
    known = {**os.environ, **{m.group(1): m.group(2).strip("\"'") for m in ASSIGN_RE.finditer(cmd)}}
    for _ in range(3):
        target = re.sub(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", lambda m: known.get(m.group(1), m.group(0)), target)
    return target


def find_markdown_bold(text: str) -> list[str]:
    """Return Markdown bold spans (`**...**`, `***...***`, `__...__`) outside fenced/inline code."""
    if not text or ("**" not in text and "__" not in text):
        return []
    hits: list[str] = []
    fence_char = ""
    fence_len = 0
    for raw_line in text.splitlines():
        m_fence = MD_FENCE_RE.match(raw_line)
        if m_fence:
            marker = m_fence.group(1)
            if not fence_char:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not raw_line[m_fence.end() :].strip():
                fence_char, fence_len = "", 0
            continue
        if fence_char:
            continue
        if MD_HR_RE.match(raw_line):
            continue
        cleaned = MD_INLINE_CODE_RE.sub(" ", raw_line)
        for m in MD_BOLD_STAR_RE.finditer(cleaned):
            hits.append(m.group(0))
        for m in MD_BOLD_UNDER_RE.finditer(cleaned):
            inner = m.group(0)[2:-2]
            if not MD_DUNDER_IDENT_RE.match(inner):
                hits.append(m.group(0))
    return hits


def _new_markdown_bold(old_text: str, new_text: str) -> list[str]:
    new_hits = find_markdown_bold(new_text)
    if not new_hits:
        return []
    if not old_text:
        return new_hits
    old_counts = Counter(find_markdown_bold(old_text))
    added: list[str] = []
    for h in new_hits:
        if old_counts[h] > 0:
            old_counts[h] -= 1
        else:
            added.append(h)
    return added


def markdown_bold_error(samples: list[str], target_label: str, ctx: PolicyContext) -> tuple[str, str]:
    preview = ", ".join(repr(s[:40]) for s in samples[:3])
    return (
        "STYLE",
        f"[STYLE:{ctx.role_label}] Markdown の太字（`**...**`・`__...__`）は禁止されています（{target_label}: {preview}）。"
        "Alternative: 太字を外し、見出し・箇条書き・コードスパンで構造を示してください。",
    )


def _extract_write_pairs(tool_args: dict[str, Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for key in ("Content", "content", "CodeContent"):
        val = tool_args.get(key)
        if isinstance(val, str) and val:
            pairs.append(("", val))
    for old_k, new_k in (
        ("Target", "Replacement"),
        ("old_string", "new_string"),
        ("TargetContent", "ReplacementContent"),
    ):
        new_v = tool_args.get(new_k)
        if isinstance(new_v, str) and new_v:
            old_v = tool_args.get(old_k)
            pairs.append((old_v if isinstance(old_v, str) else "", new_v))
    for list_k, old_k, new_k in (
        ("edits", "old_string", "new_string"),
        ("ReplacementChunks", "TargetContent", "ReplacementContent"),
    ):
        items = tool_args.get(list_k)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get(new_k), str):
                    old_v = item.get(old_k)
                    pairs.append((old_v if isinstance(old_v, str) else "", item[new_k]))
    return pairs


def check_write_markdown_bold(paths: list[str], tool_args: dict[str, Any], ctx: PolicyContext) -> Optional[tuple[str, str]]:
    md_paths = [p for p in paths if is_markdown_path(p)]
    if not md_paths:
        return None
    for old_text, new_text in _extract_write_pairs(tool_args):
        added = _new_markdown_bold(old_text, new_text)
        if added:
            return markdown_bold_error(added, md_paths[0], ctx)
    return None


def check_patch_markdown_bold(text: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    if "*** Begin Patch" not in text:
        return None
    cur_path = ""
    old_lines: list[str] = []
    new_lines: list[str] = []

    def _flush() -> Optional[tuple[str, str]]:
        if cur_path and is_markdown_path(cur_path) and new_lines:
            added = _new_markdown_bold("\n".join(old_lines), "\n".join(new_lines))
            if added:
                return markdown_bold_error(added, cur_path, ctx)
        return None

    for line in text.splitlines():
        m = PATCH_PATH_RE.match(line)
        if m:
            err = _flush()
            if err:
                return err
            cur_path = m.group(1)
            old_lines, new_lines = [], []
            continue
        if line.startswith("*** End Patch"):
            err = _flush()
            if err:
                return err
            cur_path = ""
            old_lines, new_lines = [], []
            continue
        if not cur_path:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            new_lines.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            old_lines.append(line[1:])
    return _flush()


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


def strip_heredoc_bodies(cmd: str) -> str:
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


def extract_heredoc_bodies(cmd: str) -> list[str]:
    if "<<" not in cmd:
        return []
    bodies: list[str] = []
    pending: list[tuple[str, bool]] = []
    cur_lines: list[str] = []
    for line in cmd.splitlines(keepends=True):
        if pending:
            delim, strip_tabs = pending[0]
            body_line = line.rstrip("\r\n")
            if strip_tabs:
                body_line = body_line.lstrip("\t")
            if body_line == delim:
                bodies.append("".join(cur_lines))
                cur_lines = []
                pending.pop(0)
            else:
                cur_lines.append(line)
            continue
        pending.extend(_heredoc_delims_on_line(line))
    if cur_lines:
        bodies.append("".join(cur_lines))
    return bodies


def check_gh_markdown_bold(toks: list[str], cmd: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    s1 = toks[1] if len(toks) > 1 else ""
    pair = f"{s1} {toks[2]}".strip() if len(toks) > 2 else s1
    if pair not in GH_BODY_SUBCMDS:
        return None
    i = 3
    n = len(toks)
    while i < n:
        t = toks[i]
        body_val: Optional[str] = None
        body_file: Optional[str] = None
        if t in ("--body", "-b") and i + 1 < n:
            body_val = toks[i + 1]
            i += 2
        elif t.startswith("--body="):
            body_val = t.split("=", 1)[1]
            i += 1
        elif t in ("--body-file", "-F") and i + 1 < n:
            body_file = toks[i + 1]
            i += 2
        elif t.startswith("--body-file="):
            body_file = t.split("=", 1)[1]
            i += 1
        else:
            i += 1
            continue

        if body_val is not None:
            hits = find_markdown_bold(body_val)
            if hits:
                return markdown_bold_error(hits, f"gh {pair} --body", ctx)
        if body_file is not None:
            if body_file == "-":
                for hb in extract_heredoc_bodies(cmd):
                    hits = find_markdown_bold(hb)
                    if hits:
                        return markdown_bold_error(hits, f"gh {pair} --body-file -", ctx)
            else:
                expanded = expand_vars(body_file, cmd)
                if "$" not in expanded:
                    p = Path(expanded if os.path.isabs(expanded) else os.path.join(ctx.cwd or os.getcwd(), expanded))
                    if p.is_file():
                        try:
                            hits = find_markdown_bold(p.read_text(encoding="utf-8", errors="ignore"))
                        except OSError:
                            hits = []
                        if hits:
                            return markdown_bold_error(hits, f"gh {pair} --body-file {p}", ctx)
    return None
