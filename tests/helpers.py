"""Thin, transparent fixtures and test helpers for software-factory specifications.

Follows DAMP principles: helpers construct real repos, Events, PolicyContexts,
or invoke real CLI entrypoints without hiding assertions or caller identity.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory import agents, layout, policy, tasks
from harness import hook as harness_hook

HOOK_BIN = ROOT / "bin" / "factory-hook"
FGIT_BIN = ROOT / "bin" / "factory-git"

STRIPPED_ENV_KEYS = (
    "ORCA_AGENT_SESSION_ID",
    "ORCA_PANE_KEY",
    "FACTORY_ROLE",
    "ORCA_CHAT_SCRATCH_DIR",
)


def _build_env(env_extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["FACTORY_ORCA_LIVE"] = "0"
    env["FACTORY_CODEX_TRUST"] = "0"
    for key in STRIPPED_ENV_KEYS:
        env.pop(key, None)
    if env_extra:
        env.update(env_extra)
    return env


@contextlib.contextmanager
def clean_factory_env(env_extra: dict[str, str] | None = None) -> Iterator[None]:
    """Isolate process environment from the caller's Orca/factory session variables."""
    original = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(_build_env(env_extra))
        yield
    finally:
        os.environ.clear()
        os.environ.update(original)


def run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)


def init_git_repo(
    path: Path,
    *,
    default_branch: str = "main",
    files: dict[str, str] | None = None,
) -> Path:
    """Create a minimal git repository with one initial commit."""
    path.mkdir(parents=True, exist_ok=True)
    run_git(["init", "-b", default_branch], path)
    run_git(["config", "user.email", "test@example.com"], path)
    run_git(["config", "user.name", "Test"], path)
    initial_files = files if files is not None else {
        "app.py": "def add(a, b):\n    return a + b\n",
        "test_app.py": (
            "import unittest\n"
            "from app import add\n"
            "class AppTests(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(1, 2), 3)\n"
        ),
    }
    for rel_path, content in initial_files.items():
        target = path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    run_git(["add", "-A"], path)
    run_git(["commit", "-qm", "init"], path)
    return path.resolve()


def init_factory_repo(
    path: Path,
    *,
    default_branch: str = "main",
    branch_prefix: str = "factory/",
    protected_branches: list[str] | None = None,
    checks: list[str] | None = None,
    work_dir: str | None = None,
    files: dict[str, str] | None = None,
) -> Path:
    """Create a git repository and initialize software-factory in-process."""
    repo = init_git_repo(path, default_branch=default_branch, files=files)
    effective_checks = checks if checks is not None else [f"{sys.executable} -m unittest -q"]
    with clean_factory_env():
        tasks.init_repo(
            repo,
            default_branch=default_branch,
            branch_prefix=branch_prefix,
            protected_branches=protected_branches,
            checks=effective_checks,
            work_dir=work_dir,
        )
    return repo


def make_temp_repo_root() -> tuple[tempfile.TemporaryDirectory[str], Path, Path]:
    """Create a TemporaryDirectory and a uniquely-named repo path to avoid `/tmp/factory` collisions."""
    tmp = tempfile.TemporaryDirectory()
    base = Path(tmp.name).resolve()
    repo = base / f"app-{base.name}"
    return tmp, base, repo


def cleanup_factory_tmp(repo: Path) -> None:
    tdir = layout.tmp_dir(repo)
    if tdir and tdir.exists():
        shutil.rmtree(tdir, ignore_errors=True)


def run_factory_git(
    args: list[str],
    *,
    check: bool = True,
    cwd: str | Path | None = None,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute the real `bin/factory-git` CLI binary."""
    return subprocess.run(
        [str(FGIT_BIN), *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=check,
        env=_build_env(env_extra),
    )


def run_hook_cli(
    event_name: str,
    payload: dict[str, Any],
    *,
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute the real `bin/factory-hook` CLI binary with a vendor hook JSON payload."""
    res = subprocess.run(
        [str(HOOK_BIN), event_name],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        env=_build_env(env_extra),
    )
    return json.loads(res.stdout)


def dispatch_hook(
    event_name: str,
    payload: dict[str, Any],
    *,
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Invoke `harness.hook.dispatch` in-process with isolated environment variables."""
    with clean_factory_env(env_extra):
        return harness_hook.dispatch(payload, event_override=event_name)


def declare_role(
    cwd: Path,
    token: str,
    session_id: str,
    *,
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Send a `UserPromptSubmit` role-declaration prompt to `harness.hook.dispatch`."""
    return dispatch_hook(
        "UserPromptSubmit",
        {
            "cwd": str(cwd),
            "hook_event_name": "UserPromptSubmit",
            "session_id": session_id,
            "prompt": token,
        },
        env_extra=env_extra,
    )


def create_mock_orca(bin_dir: Path, script_body: str) -> dict[str, str]:
    """Write an executable fake `orca` binary and return env overrides placing it first on PATH."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    mock_orca = bin_dir / "orca"
    mock_orca.write_text(script_body, encoding="utf-8")
    mock_orca.chmod(mock_orca.stat().st_mode | stat.S_IXUSR)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "FACTORY_ORCA_LIVE": "1"}


def make_policy_context(
    role: str | None,
    main_repo: Path,
    *,
    worktree_root: Path | None = None,
    allowed_root: Path | None = None,
    docs_dir: Path | None = None,
    scratch_dirs: tuple[str, ...] | None = None,
    protected_branches: tuple[str, ...] = (),
    cwd: Path | str | None = None,
    sandbox_roots: tuple[Path, ...] | None = None,
    default_branch: str | None = None,
) -> policy.PolicyContext:
    """Build a `PolicyContext` with explicit, readable overrides."""
    main_resolved = main_repo.resolve()
    wt_resolved = (worktree_root or main_resolved).resolve()
    allowed_resolved = (allowed_root or wt_resolved).resolve()
    effective_docs = (docs_dir or layout.docs_dir(main_resolved)).resolve()
    effective_tmp = layout.tmp_dir(main_resolved) or Path("/tmp/factory")
    if scratch_dirs is None:
        base_scratch = [str(effective_tmp)]
        if hasattr(os, "getuid"):
            base_scratch.insert(0, os.path.realpath(f"/tmp/claude-{os.getuid()}"))
        effective_scratch = tuple(base_scratch)
    else:
        effective_scratch = scratch_dirs
    effective_cwd = str(cwd) if cwd is not None else str(wt_resolved)
    effective_sandboxes = sandbox_roots if sandbox_roots is not None else tasks.sandbox_paths(main_resolved)
    effective_default = default_branch if default_branch is not None else str(layout.load_config(main_resolved).get("defaultBranch") or "main")
    return policy.PolicyContext(
        role=role,
        main_repo=main_resolved,
        worktree_root=wt_resolved,
        allowed_root=allowed_resolved,
        docs_dir=effective_docs,
        tmp_dir=effective_tmp,
        scratch_dirs=effective_scratch,
        protected_branches=protected_branches,
        cwd=effective_cwd,
        sandbox_roots=effective_sandboxes,
        default_branch=effective_default,
    )


def write_tool_event(
    path: str | Path,
    *,
    content: str | None = None,
    tool: str = "write_file",
    cwd: str | Path = "",
) -> agents.Event:
    args: dict[str, Any] = {"Path": str(path)}
    if content is not None:
        args["Content"] = content
    return agents.Event(vendor="antigravity", kind="PreToolUse", cwd=str(cwd), tool_name=tool, tool_args=args)


def edit_tool_event(
    path: str | Path,
    *,
    old_string: str,
    new_string: str,
    cwd: str | Path = "",
) -> agents.Event:
    return agents.Event(
        vendor="claude",
        kind="PreToolUse",
        cwd=str(cwd),
        tool_name="edit",
        tool_args={"file_path": str(path), "old_string": old_string, "new_string": new_string},
    )


def read_tool_event(
    path: str | Path,
    *,
    tool: str = "read_file",
    cwd: str | Path = "",
) -> agents.Event:
    return agents.Event(
        vendor="antigravity",
        kind="PreToolUse",
        cwd=str(cwd),
        tool_name=tool,
        tool_args={"Path": str(path)},
    )


def patch_tool_event(patch_text: str, *, cwd: str | Path = "") -> agents.Event:
    return agents.Event(
        vendor="antigravity",
        kind="PreToolUse",
        cwd=str(cwd),
        tool_name="apply_patch",
        tool_args={"command": patch_text},
    )


def shell_tool_event(command: str, *, cwd: str | Path = "") -> agents.Event:
    return agents.Event(
        vendor="antigravity",
        kind="PreToolUse",
        cwd=str(cwd),
        tool_name="run_command",
        tool_args={"CommandLine": command},
    )


def subagent_tool_event(tool: str = "invoke_subagent", *, cwd: str | Path = "") -> agents.Event:
    return agents.Event(
        vendor="antigravity",
        kind="PreToolUse",
        cwd=str(cwd),
        tool_name=tool,
        tool_args={"Prompt": "research"},
    )
