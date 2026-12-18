"""Output style checks (Markdown bold prohibition and Stop-hook reply style checks)."""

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

REPLY_ORCA_VISUAL_RE = re.compile(r"::orca-visual\{")
REPLY_HTML_TAG_RE = re.compile(
    r"<\s*(?:table|div|style|script|iframe|svg|html|body|head|section|article|header|footer|nav|form|ul|ol|tr|td|th|img|canvas|pre|br|hr|details|summary|h[1-6]|p|span|a)(?=[\s>/])",
    re.I,
)
REPLY_FORBIDDEN_HEADING_RE = re.compile(
    r"^[ \t]*#{1,4}[ \t]*(残った論点|次の一手|まとめ|おわりに|次のステップ)(?:[\s（(：:].*)?$"
)
REPLY_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+")
REPLY_BULLET_RE = re.compile(r"^[ \t]*[-*][ \t]+(.+)$")
REPLY_ORDERED_RE = re.compile(r"^[ \t]*\d+[.)][ \t]+")
REPLY_QUOTED_JP_RE = re.compile(r"「[^」\n]*」|『[^』\n]*』")
REPLY_TRAILING_QUESTION_RE = re.compile(
    r"(?:[?？]|(?:でしょうか|いかがですか|どうしますか|どうでしょうか|どうですか|ありませんか|よろしいですか|よいですか|いいですか|ましょうか)[。.]?)\s*$"
)
REPLY_TRAILING_VAGUE_PROMPT_RE = re.compile(
    r"(?:感じるところは|違和感はありますか|引っかかっているのは|どちらがいい|どれがいい)"
)
REPLY_BULLET_ONLY_MIN_LINES = 6
REPLY_PLAN_HEADER_RE = re.compile(r"^調査計画[:：]\s*\S")
REPLY_PLAN_APPROVAL_RE = re.compile(
    r"^承認対象[:：].*(?:researcher|調査計画|調査(?:の)?(?:起動|開始|着手|実施))",
    re.I,
)
REPLY_APPROVAL_PREFIX_RE = re.compile(r"^承認対象[:：]\s*\S")
REPLY_NESTED_BULLET_RE = re.compile(r"^(?:[ ]{2,}|\t+)[-*][ \t]+")
REPLY_PLAN_REQUIRED_KEYS = ("目的", "対象", "軸", "出力")
REPLY_PLAN_KEY_RE = re.compile(r"^(目的|対象|軸|出力)[:：]\s*\S")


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


def _non_fenced_lines(text: str) -> list[str]:
    """Return lines outside fenced code blocks (` ``` ` / `~~~`)."""
    out: list[str] = []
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
        out.append(raw_line)
    return out


def _check_research_plan_frame(lines: list[str]) -> Optional[str]:
    """Enforce Pattern D fixed frame when the reply is a research-plan confirmation (`scope_confirm`)."""
    nonempty = [line for line in lines if line.strip()]
    if not nonempty:
        return None
    first = nonempty[0].strip()
    last = nonempty[-1].strip()
    if not (REPLY_PLAN_HEADER_RE.match(first) or REPLY_PLAN_APPROVAL_RE.match(last)):
        return None

    issues: list[str] = []
    has_header = bool(REPLY_PLAN_HEADER_RE.match(first))
    has_approval = bool(REPLY_APPROVAL_PREFIX_RE.match(last))
    if not has_header:
        issues.append("先頭行が「調査計画: <主題>」ではない")
    if not has_approval:
        issues.append("最終行が「承認対象: <内容>」ではない")
    if any(REPLY_HEADING_RE.match(line) for line in nonempty):
        issues.append("見出し（#）が含まれている")
    if any(REPLY_NESTED_BULLET_RE.match(line) for line in nonempty):
        issues.append("入れ子箇条書きが含まれている")

    start_idx = 1 if has_header else 0
    end_idx = len(nonempty) - 1 if has_approval else len(nonempty)
    middle = nonempty[start_idx:end_idx] if start_idx <= end_idx else []

    seen_keys: list[str] = []
    unknown_bullet = False
    extra_prose = False
    for line in middle:
        if REPLY_HEADING_RE.match(line) or REPLY_NESTED_BULLET_RE.match(line):
            continue
        m_bul = REPLY_BULLET_RE.match(line)
        if m_bul:
            m_key = REPLY_PLAN_KEY_RE.match(m_bul.group(1).strip())
            if m_key:
                seen_keys.append(m_key.group(1))
            else:
                unknown_bullet = True
        else:
            extra_prose = True

    if extra_prose:
        issues.append("前置きや補足行が含まれている")
    missing = [k for k in REPLY_PLAN_REQUIRED_KEYS if k not in seen_keys]
    if missing:
        issues.append(f"必須項目不足（{'・'.join(missing)}）")
    if unknown_bullet or len(seen_keys) != len(REPLY_PLAN_REQUIRED_KEYS):
        if not missing:
            issues.append("箇条書きが規定の 4 行（目的・対象・軸・出力）と一致しない")

    if not issues:
        return None
    return (
        f"調査計画の確認（パターン D）が固定枠から外れています（{'、'.join(issues)}）。"
        "見出し・前置き・入れ子箇条書きを省き、1 行目「調査計画: <主題>」、箇条書き 4 行（目的 / 対象 / 軸 / 出力）、"
        "最終行「承認対象: <内容>」だけで書き直してください"
    )


def check_reply_style(text: str) -> list[str]:
    """Return reply style violations for final assistant responses (empty list when compliant)."""
    if not text or not text.strip():
        return []

    violations: list[str] = []

    # 1. Markdown bold (reuse existing code-aware detector)
    bold_hits = find_markdown_bold(text)
    if bold_hits:
        preview = ", ".join(repr(s[:30]) for s in bold_hits[:3])
        violations.append(f"Markdown 太字が含まれています（{preview}）。太字を外して見出し・箇条書き・コードスパンで示してください")

    lines = _non_fenced_lines(text)
    has_html_or_visual = False
    forbidden_headings: list[str] = []
    multi_sentence_bullets = 0
    bullet_lines = 0
    prose_lines = 0
    last_nonempty = ""

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        last_nonempty = stripped
        cleaned = MD_INLINE_CODE_RE.sub(" ", raw_line)

        if not has_html_or_visual and (REPLY_ORCA_VISUAL_RE.search(cleaned) or REPLY_HTML_TAG_RE.search(cleaned)):
            has_html_or_visual = True

        m_forb = REPLY_FORBIDDEN_HEADING_RE.match(cleaned)
        if m_forb:
            h = m_forb.group(1)
            if h not in forbidden_headings:
                forbidden_headings.append(h)

        if MD_HR_RE.match(raw_line) or REPLY_HEADING_RE.match(raw_line):
            continue

        m_bul = REPLY_BULLET_RE.match(raw_line)
        if m_bul:
            bullet_lines += 1
            body = REPLY_QUOTED_JP_RE.sub(" ", MD_INLINE_CODE_RE.sub(" ", m_bul.group(1)))
            if body.count("。") >= 2:
                multi_sentence_bullets += 1
            continue

        if REPLY_ORDERED_RE.match(raw_line):
            continue

        prose_lines += 1

    # 2. Inline HTML / ::orca-visual{
    if has_html_or_visual:
        violations.append("チャット内 HTML または `::orca-visual{` が含まれています。ファイルへ保存して URL またはパスだけ載せてください")

    # 3. Forbidden headings
    if forbidden_headings:
        joined = "・".join(f"「{h}」" for h in forbidden_headings)
        violations.append(f"禁止見出し（{joined}）が含まれています。削除してください")

    # 4. Trailing question / vague feedback prompt (only on final non-empty non-fenced line)
    if last_nonempty:
        tail = REPLY_QUOTED_JP_RE.sub(" ", MD_INLINE_CODE_RE.sub(" ", last_nonempty)).strip()
        if REPLY_TRAILING_QUESTION_RE.search(tail) or REPLY_TRAILING_VAGUE_PROMPT_RE.search(tail):
            violations.append("末尾が疑問文・感想聞き・丸投げになっています。平叙文で閉じてください")

    # 5. Multiple sentences inside a single bullet item
    if multi_sentence_bullets > 0:
        violations.append("箇条書きの 1 項目内に句点「。」が 2 個以上含まれています。1 項目 1 文にするか地の文へ書き換えてください")

    # 6. Bullet-only wall (6+ bullet lines with zero prose lines; report frame has non-bullet header/footer lines)
    if prose_lines == 0 and bullet_lines >= REPLY_BULLET_ONLY_MIN_LINES:
        violations.append(
            f"地の文がなく箇条書き行だけが {bullet_lines} 行続いています。説明や因果は地の文で書き、並列要素だけ箇条書きにしてください"
        )

    # 7. Pattern D fixed frame check for research-plan confirmation (`scope_confirm`)
    plan_err = _check_research_plan_frame(lines)
    if plan_err:
        violations.append(plan_err)

    return violations
