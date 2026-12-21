"""Path boundaries, role-based access control, and inline-visual scratch guards."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from factory import layout

CONCIERGE_READABLE_DOC_EXTS = frozenset({".md", ".mdx"})
ORCA_CHAT_SCRATCH_ROOT = os.path.realpath(os.path.expanduser("~/Library/Application Support/orca/chat-scratch"))
ORCA_INLINE_VISUAL_SKILL_MARKER = "native-chat-visuals/skills/orca-chat-visuals"
PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", re.M)


@dataclass(frozen=True)
class PolicyContext:
    role: Optional[str]  # "concierge" | "task-lead" | "researcher" | "planner" | "architect" | "designer" | "worker" | "reviewer" | None (undeclared)
    main_repo: Path
    worktree_root: Path
    allowed_root: Path
    docs_dir: Path
    tmp_dir: Path
    scratch_dirs: tuple[str, ...]
    protected_branches: tuple[str, ...]
    cwd: str
    sandbox_roots: tuple[Path, ...] = ()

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
    """Keep concierge and task-lead contexts clean by blocking direct reads of tracked product source/test files."""
    if ctx.role not in ("concierge", "task-lead"):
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
        f"[CONTEXT-GUARD:{ctx.role}] 調整ロールがプロダクトのソース・テストを直接読むとコンテキストが肥大化します（{resolved}）。"
        f'Alternative: 専門ロール（`{layout.GIT_BIN} launch --repo "{ctx.main_repo}" --role researcher|planner|architect|reviewer ...`）に調査・要約させてください。'
        f"作業フォルダ（`{ctx.docs_dir}`）や `.factory/`・`/tmp/factory/` はそのまま読めます。",
    )


def resolve_path(raw_path: str, ctx: PolicyContext) -> str:
    expanded = os.path.expanduser(raw_path)
    return os.path.realpath(expanded if os.path.isabs(expanded) else os.path.join(ctx.cwd or os.getcwd(), expanded))


def is_orca_chat_scratch(raw_path: str, ctx: PolicyContext) -> bool:
    if "ORCA_CHAT_SCRATCH_DIR" in raw_path:
        return True
    resolved = resolve_path(raw_path, ctx)
    if layout.is_within(resolved, ORCA_CHAT_SCRATCH_ROOT):
        return True
    env_dir = os.environ.get("ORCA_CHAT_SCRATCH_DIR", "").strip()
    if env_dir and layout.is_within(resolved, os.path.realpath(os.path.expanduser(env_dir))):
        return True
    return False


def is_orca_inline_visual_skill(raw_path: str) -> bool:
    norm = raw_path.replace("\\", "/")
    return ORCA_INLINE_VISUAL_SKILL_MARKER in norm or norm.endswith("/orca-chat-visuals/SKILL.md")


def inline_visual_error(target_label: str, ctx: PolicyContext) -> tuple[str, str]:
    return (
        "STYLE",
        f"[STYLE:{ctx.role_label}] チャット出力への HTML インライン表示（`orca-chat-visuals` / `::orca-visual`）は禁止されています（{target_label}）。"
        f"Alternative: HTML ファイルを作る場合は `{ctx.tmp_dir}` や `.factory/design/` 等に保存し、チャット返答には URL またはファイルパスだけを載せてください。",
    )


def _is_in_sandbox(resolved: str, ctx: PolicyContext) -> bool:
    """True when `resolved` lies inside a registered disposable sandbox worktree (excluding `.git`)."""
    main_real = os.path.realpath(str(ctx.main_repo))
    for sb in ctx.sandbox_roots:
        sb_real = os.path.realpath(str(sb))
        if not sb_real or sb_real == main_real:
            continue
        if layout.is_within(resolved, sb_real):
            sb_git = os.path.realpath(os.path.join(sb_real, ".git"))
            if resolved == sb_git or layout.is_within(resolved, sb_git):
                return False
            return True
    return False


def check_write_path(raw_path: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    role = ctx.role
    label = ctx.role_label
    resolved = resolve_path(raw_path, ctx)

    # 0. Orca inline-visual scratch area is disallowed for all roles (share HTML via filepath/URL instead)
    if is_orca_chat_scratch(raw_path, ctx):
        return inline_visual_error(resolved, ctx)

    # 1. Protected factory wiring files (no declared session edits these by hand)
    if role is not None:
        norm = resolved.replace("\\", "/")
        for prot in layout.PROTECTED_PATHS:
            if norm.endswith("/" + prot):
                return ("RBAC", f"[RBAC:{label}] Protected harness file cannot be modified: {prot}. Alternative: leave harness files untouched.")

    # 2. Well-defined factory document folder (checked before `.factory/` because default docs_dir is `.factory/work`)
    if layout.is_within(resolved, ctx.docs_dir):
        if role is None or layout.is_allowed_doc(resolved, ctx.docs_dir, role=role):
            return None
        return (
            "RBAC",
            f"[RBAC:{label}] 作業フォルダ `{ctx.docs_dir}` への書き込みが許可されていないパスまたは役割です（{resolved}）。"
            f"Alternative: `decisions/<主題>.{{md,html}}` は `concierge`/`planner`、"
            f"`active/<task>/research.md` は `concierge`/`researcher`、"
            f"`active/<task>/review.md` は `concierge`/`reviewer`、`draft.md` は `concierge`/`task-lead`/`planner`/`architect`、"
            f"`report.md` は `concierge`/`task-lead`/`planner`/`architect`/`reviewer`/`worker` のみ。"
            f"デザイン成果物は隔離 worktree の `.factory/design/`（`designer` 専用）、一時ファイルは `{ctx.tmp_dir}` に書く。",
        )

    # 3. Every agent's own scratch area & `/tmp/factory/<repo>`
    if any(layout.is_within(resolved, d) for d in ctx.scratch_dirs):
        return None

    # 4. `.factory/` is reserved for factory state files (except `.factory/project-rule.md` and `.factory/handover.md`
    #    for `concierge`, and isolated worktree `.factory/design/` artifacts for `designer`)
    protected_roots: set[Path] = {ctx.worktree_root, ctx.main_repo, ctx.allowed_root, *ctx.sandbox_roots}
    target_wt, target_main = layout.resolve_repo(os.path.dirname(resolved))
    if target_wt and target_main and (
        os.path.realpath(str(target_main)) == os.path.realpath(str(ctx.main_repo))
        or layout.config_path(target_main).is_file()
    ):
        protected_roots.add(target_wt)
        protected_roots.add(target_main)
    for root in protected_roots:
        fdir = os.path.realpath(os.path.join(str(root), ".factory"))
        if layout.is_within(resolved, fdir):
            if role == "concierge" and resolved in {
                os.path.realpath(str(layout.project_rule_path(ctx.main_repo))),
                os.path.realpath(str(layout.handover_path(ctx.main_repo))),
            }:
                return None
            if role == "designer" and layout.is_allowed_design_doc(resolved, ctx.allowed_root, ctx.main_repo):
                return None
            return (
                "RBAC",
                f"[RBAC:{label}] `.factory/` は工場の状態ファイル専用で、書き込めない（{resolved}）。"
                f"Alternative: 調査・レビュー・下書きは作業フォルダ `{ctx.docs_dir}` に書く。"
                f"デザイン成果物（`design.html`・`design.md`）は隔離 worktree の `.factory/design/` に書く（`designer` 専用）。"
                f"このリポにしかない決まり `.factory/{layout.REPO_RULES}` と一時引き継ぎメモ `.factory/{layout.HANDOVER_FILE}` は `concierge` のみ編集可。",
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
                f"[RBAC:concierge] {why}（{resolved}）。Alternative: `factory-git launch --role task-lead` でタスク実行監督へ委譲する。"
                "リポが追跡していないファイルと、リポの外のファイルは窓口が自分で編集できる。",
            )
        return None

    if role in ("reviewer", "architect") and _is_in_sandbox(resolved, ctx):
        return None

    if role in ("task-lead", "researcher", "planner", "architect", "reviewer", "designer"):
        return (
            "RBAC",
            f"[RBAC:{role}] Source code editing is prohibited for `{role}` ({resolved}). "
            f"Alternative: Write notes/reviews in `{ctx.docs_dir}` (`task-lead`/`researcher`/`planner`/`architect`/`reviewer`), design artifacts in an isolated worktree's `.factory/design/` (`designer`), or temporary files in `{ctx.tmp_dir}`.",
        )

    return None


def check_patch_paths(text: str, ctx: PolicyContext) -> Optional[tuple[str, str]]:
    if "*** Begin Patch" not in text:
        return None
    for path in PATCH_PATH_RE.findall(text):
        err = check_write_path(path, ctx)
        if err:
            return err
    return None
