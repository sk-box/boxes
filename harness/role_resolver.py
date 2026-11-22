#!/usr/bin/env python3
"""Deterministic role & workspace context resolver for factory sessions."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass
class SessionContext:
    role: str
    source: str
    task_id: Optional[str] = None
    allowed_root: Optional[str] = None
    factory_root: Optional[str] = None
    main_repo_root: Optional[str] = None
    stop_gate_commands: tuple[str, ...] = ()
    post_edit_commands: tuple[str, ...] = ()


def _load_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return None


def find_factory_dir(start: Optional[str]) -> Optional[Path]:
    """Walk upward from start to find a directory containing `.factory`."""
    if not start:
        return None
    cur = Path(os.path.realpath(start))
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        fdir = candidate / ".factory"
        if fdir.is_dir():
            return fdir
    return None


def resolve_session_context(payload: dict[str, Any]) -> SessionContext:
    """Resolve the active role deterministically.

    Precedence:
    1. Explicit environment variable `FACTORY_ROLE`
    2. Session registry `.factory/state/sessions.json` keyed by `conversationId`
    3. Local worktree marker `.factory/role.json` walking up from `cwd` / `workspacePaths`
    4. Fallback: `unassigned` (never locks out non-factory sessions)
    """
    cwd = payload.get("cwd") or ""
    ws_paths = payload.get("workspacePaths") or []
    search_roots = [p for p in [cwd, *ws_paths] if p]

    factory_dir: Optional[Path] = None
    for root in search_roots:
        factory_dir = find_factory_dir(root)
        if factory_dir is not None:
            break

    factory_root = str(factory_dir.parent) if factory_dir else None
    marker = _load_json(factory_dir / "role.json") if factory_dir else None
    main_repo = marker.get("mainRepoRoot") if isinstance(marker, dict) else None

    # 1. Environment variable override
    env_role = os.environ.get("FACTORY_ROLE", "").strip().lower()
    if env_role:
        allowed = os.environ.get("FACTORY_ALLOWED_ROOT") or factory_root or (os.path.realpath(cwd) if cwd else None)
        task_id = os.environ.get("FACTORY_TASK_ID")
        return SessionContext(
            role=env_role,
            source="env:FACTORY_ROLE",
            task_id=task_id,
            allowed_root=os.path.realpath(allowed) if allowed else None,
            factory_root=factory_root,
            main_repo_root=main_repo or factory_root,
        )

    # 2. Session registry lookup by conversationId / session_id
    conv_id = payload.get("conversationId") or payload.get("session_id") or ""
    if factory_dir and conv_id:
        registry = _load_json(factory_dir / "state" / "sessions.json")
        if isinstance(registry, dict) and conv_id in registry:
            entry = registry[conv_id]
            if isinstance(entry, dict) and entry.get("role"):
                allowed = entry.get("allowedRoot") or factory_root
                return SessionContext(
                    role=str(entry["role"]).lower(),
                    source=f"registry:{conv_id}",
                    task_id=entry.get("taskId"),
                    allowed_root=os.path.realpath(allowed) if allowed else None,
                    factory_root=factory_root,
                    main_repo_root=entry.get("mainRepoRoot") or main_repo or factory_root,
                    stop_gate_commands=tuple(entry.get("stopGateCommands") or ()),
                    post_edit_commands=tuple(entry.get("postEditCommands") or ()),
                )

    # 3. Local worktree marker `.factory/role.json`
    if isinstance(marker, dict) and marker.get("role"):
        allowed = marker.get("allowedRoot") or factory_root
        return SessionContext(
            role=str(marker["role"]).lower(),
            source=f"marker:{factory_dir / 'role.json'}",
            task_id=marker.get("taskId"),
            allowed_root=os.path.realpath(allowed) if allowed else None,
            factory_root=factory_root,
            main_repo_root=main_repo or factory_root,
            stop_gate_commands=tuple(marker.get("stopGateCommands") or ()),
            post_edit_commands=tuple(marker.get("postEditCommands") or ()),
        )

    # 4. Safe fallback
    return SessionContext(
        role="unassigned",
        source="fallback",
        allowed_root=factory_root,
        factory_root=factory_root,
        main_repo_root=factory_root,
    )
