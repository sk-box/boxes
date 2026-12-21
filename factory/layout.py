"""Repository layout, path resolution, and wiring/document path rules.

Hides:
- How the main checkout and current worktree root are located (`.git` dir/file & `commondir`)
- Where factory state files, wiring files, documents, and disposable tmp files live
- Which filenames are allowed in the document folder (`docs_dir`)
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterator, Optional

ENGINE_ROOT = Path(__file__).resolve().parent.parent
HOOK_BIN = ENGINE_ROOT / "bin" / "factory-hook"
GIT_BIN = ENGINE_ROOT / "bin" / "factory-git"
FACTORY_ROOT_TOKEN = "{{FACTORY_ROOT}}"


def render_engine_text(text: str) -> str:
    """Expand engine-root placeholders in roles/playbooks to this checkout's path."""
    return text.replace(FACTORY_ROOT_TOKEN, str(ENGINE_ROOT))

# Single source of truth for all factory wiring/config files excluded via `.git/info/exclude`
# and protected from hand-editing by agent sessions.
WIRING_FILES: tuple[str, ...] = (
    ".factory/",
    "factory.json",
    ".agents/hooks.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
)
PROTECTED_PATHS: tuple[str, ...] = (
    "factory.json",
    ".agents/hooks.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
)
# Factory wiring/state paths that must never be committed by `factory-git finish` (even if tracked in older repos).
FINISH_UNSTAGE_PATHS: tuple[str, ...] = (
    ".factory",
    ".agents/hooks.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
)

REPO_RULES = "project-rule.md"
HANDOVER_FILE = "handover.md"
DEFAULT_WORK_DIR = ".factory/work"
AUTONOMY_MODES = frozenset({"standard", "auto"})
DEFAULT_AUTONOMY = "standard"
WORK_ACTIVE_FILES = frozenset({"review.md", "draft.md", "report.md", "research.md"})
WORKTREE_DESIGN_DIR = ".factory/design"
WORKTREE_DESIGN_FILES = frozenset({"design.html", "design.md"})


def load_json(path: Path, default: Any = None) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    return default


def load_dict(path: Path) -> dict[str, Any]:
    data = load_json(path, {})
    return data if isinstance(data, dict) else {}


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _state_lock(main_repo: Path, name: str) -> Iterator[None]:
    lock_path = state_file(main_repo, name)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextmanager
def repo_lock(main_repo: Path) -> Iterator[None]:
    """Serialize repo-level state/git mutations across concurrent concierge / task-lead sessions."""
    with _state_lock(main_repo, "git.lock"):
        yield


@contextmanager
def premerge_lock(main_repo: Path) -> Iterator[None]:
    """Serialize heavy preMergeChecks (shared test DB, builds) without blocking repo_lock."""
    with _state_lock(main_repo, "premerge.lock"):
        yield


def is_within(child: str | Path, parent: str | Path) -> bool:
    try:
        c = os.path.realpath(str(child))
        p = os.path.realpath(str(parent))
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _git_common_dir_from_file(git_file: Path) -> Optional[Path]:
    """Resolve git common dir from a worktree's `.git` file without spawning git."""
    try:
        first = git_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not first.startswith("gitdir:"):
        return None
    raw = first.split(":", 1)[1].strip()
    gitdir = Path(raw)
    if not gitdir.is_absolute():
        gitdir = (git_file.parent / gitdir).resolve()
    else:
        gitdir = gitdir.resolve()
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            rel = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            if rel:
                return (gitdir / rel).resolve()
        except OSError:
            pass
    return gitdir


def resolve_repo(start: str | Path) -> tuple[Optional[Path], Optional[Path]]:
    """Return `(worktree_root, main_repo)` for a path inside a git repo, or `(None, None)`."""
    if not start:
        return None, None
    cur = Path(os.path.realpath(str(start)))
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    if cur.is_file():
        cur = cur.parent
    for d in (cur, *cur.parents):
        dot_git = d / ".git"
        if dot_git.is_dir():
            resolved = d.resolve()
            return resolved, resolved
        if dot_git.is_file():
            common = _git_common_dir_from_file(dot_git)
            if common is not None:
                return d.resolve(), common.parent.resolve()
            # Fallback to git CLI if `.git` file format is unusual
            try:
                res = subprocess.run(
                    ["git", "-C", str(d), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return d.resolve(), Path(res.stdout.strip()).resolve().parent
            except (OSError, subprocess.SubprocessError):
                pass
            return d.resolve(), d.resolve()
    return None, None


def git_common_dir(repo: Path) -> Path:
    dot_git = repo / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if dot_git.is_file():
        common = _git_common_dir_from_file(dot_git)
        if common is not None:
            return common
    res = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(res.stdout.strip()).resolve()


def config_path(main_repo: Path) -> Path:
    return main_repo / "factory.json"


def load_config(main_repo: Optional[Path]) -> dict[str, Any]:
    if not main_repo:
        return {}
    return load_dict(config_path(main_repo))


def autonomy_mode(cfg: Optional[dict[str, Any]] = None) -> str:
    """Return effective autonomy mode (`standard` | `auto`), failing closed to `standard`."""
    if not isinstance(cfg, dict):
        return DEFAULT_AUTONOMY
    raw = cfg.get("autonomy")
    if isinstance(raw, str) and raw.strip().lower() == "auto":
        return "auto"
    return DEFAULT_AUTONOMY


def normalize_autonomy(raw: Optional[str]) -> str:
    if raw is None:
        return DEFAULT_AUTONOMY
    val = str(raw).strip().lower()
    if val not in AUTONOMY_MODES:
        raise SystemExit(f"Unsupported autonomy mode: {raw} (expected one of: {', '.join(sorted(AUTONOMY_MODES))})")
    return val


def state_file(main_repo: Path, name: str) -> Path:
    return main_repo / ".factory" / name


def project_rule_path(main_repo: Path) -> Path:
    return main_repo / ".factory" / REPO_RULES


def handover_path(main_repo: Path) -> Path:
    return main_repo / ".factory" / HANDOVER_FILE


def docs_dir(main_repo: Path, cfg: Optional[dict[str, Any]] = None) -> Path:
    """Single document directory for a repo: configured `workDir` or `.factory/work`."""
    c = cfg if cfg is not None else load_config(main_repo)
    work_rel = str(c.get("workDir") or DEFAULT_WORK_DIR)
    expanded = os.path.expanduser(work_rel)
    return Path(os.path.realpath(os.path.join(str(main_repo), expanded)))


def task_docs_dir(main_repo: Path, task_id: str, cfg: Optional[dict[str, Any]] = None) -> Optional[Path]:
    if not task_id or "/" in task_id or "\\" in task_id or task_id in (".", ".."):
        return None
    return docs_dir(main_repo, cfg) / "active" / task_id


def cleanup_task_docs(main_repo: Path, task_id: str, cfg: Optional[dict[str, Any]] = None) -> bool:
    target = task_docs_dir(main_repo, task_id, cfg)
    if target and target.is_dir():
        shutil.rmtree(target)
        return True
    return False


def is_allowed_doc(resolved: str | Path, work_dir: str | Path, role: Optional[str] = None) -> bool:
    """Only well-defined factory working files belong in `docs_dir`, scoped by role."""
    try:
        rel = os.path.relpath(os.path.realpath(str(resolved)), os.path.realpath(str(work_dir)))
    except ValueError:
        return False
    parts = Path(rel).parts
    if len(parts) == 2 and parts[0] == "decisions":
        if not (parts[1].endswith((".md", ".html")) and not parts[1].startswith(".")):
            return False
        return role in (None, "concierge", "planner")
    if len(parts) == 3 and parts[0] == "active":
        if not (bool(parts[1]) and not parts[1].startswith(".") and parts[2] in WORK_ACTIVE_FILES):
            return False
        fname = parts[2]
        if fname == "review.md":
            return role in (None, "concierge", "reviewer")
        if fname == "research.md":
            return role in (None, "concierge", "researcher")
        if fname == "draft.md":
            return role in (None, "concierge", "task-lead", "planner", "architect")
        return role in (None, "concierge", "task-lead", "planner", "architect", "reviewer", "worker")
    return False


def design_dir(worktree_root: Path) -> Path:
    """Isolated worktree-only directory for design artifacts (excluded from git & cleaned with worktree)."""
    return Path(os.path.realpath(str(worktree_root))) / WORKTREE_DESIGN_DIR


def is_allowed_design_doc(resolved: str | Path, worktree_root: str | Path, main_repo: str | Path) -> bool:
    """Only well-defined design artifacts belong in an isolated worktree's `.factory/design/`."""
    wt = os.path.realpath(str(worktree_root))
    main = os.path.realpath(str(main_repo))
    if not wt or wt == main:
        return False
    ddir = os.path.realpath(os.path.join(wt, WORKTREE_DESIGN_DIR))
    res = os.path.realpath(str(resolved))
    if not is_within(res, ddir):
        return False
    try:
        rel = os.path.relpath(res, ddir)
    except ValueError:
        return False
    parts = Path(rel).parts
    return len(parts) == 1 and parts[0] in WORKTREE_DESIGN_FILES


def is_any_worktree_design_path(resolved: str | Path) -> bool:
    """True when `resolved` sits inside an isolated worktree's `.factory/design/`."""
    res = os.path.realpath(str(resolved))
    wt, main = resolve_repo(os.path.dirname(res))
    if not wt or not main or os.path.realpath(str(wt)) == os.path.realpath(str(main)):
        return False
    return is_within(res, os.path.join(os.path.realpath(str(wt)), WORKTREE_DESIGN_DIR))


def tmp_dir(main_repo: Optional[Path]) -> Optional[Path]:
    if not main_repo:
        return None
    return Path(os.path.realpath(os.path.join("/tmp/factory", main_repo.name)))


def exclude_wiring(repo: Path) -> None:
    """Exclude all factory wiring/state files via `<common-dir>/info/exclude` (applies to main & worktrees)."""
    exclude_file = git_common_dir(repo) / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
    existing_set = set(existing.splitlines())
    to_add = [ln for ln in WIRING_FILES if ln not in existing_set]
    if to_add:
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        exclude_file.write_text(existing + prefix + "\n".join(to_add) + "\n", encoding="utf-8")
