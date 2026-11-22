#!/usr/bin/env python3
"""Repo-First Contract (`factory.json`) loader.

Keeps project-specific facts (test/lint commands, branch, audit/enforce mode, WIP limits)
strictly decoupled from the shared Software Factory engine.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

DEFAULT_PROJECT_CONFIG: dict[str, Any] = {
    "schemaVersion": 1,
    "mode": "enforce",  # "audit" | "enforce"
    "defaultBranch": "main",
    "commands": {
        "test": [],
        "lint": [],
        "archLint": [],
        "postEdit": [],
    },
    "capacity": {
        "maxWorkers": 3,
        "reviewWipLimit": 3,
        "reservedSpareBeds": {
            "async": 2,
            "sync": 1,
        },
    },
    "review": {
        "maxRevisions": 2,
        "implementerAgent": "codex",
        "verifierAgent": "claude",
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _normalize_cmd_list(val: Any) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        return [val] if val.strip() else []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    return []


def find_project_config_file(start: Optional[str]) -> Optional[Path]:
    """Walk up from start looking for `factory.json` or `.factory/project-config.json`."""
    if not start:
        return None
    cur = Path(os.path.realpath(start))
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        for rel in (Path("factory.json"), Path(".factory/project-config.json")):
            p = candidate / rel
            if p.is_file():
                return p
    return None


def load_project_config(root_or_cwd: Optional[str]) -> tuple[dict[str, Any], Optional[Path]]:
    """Return merged project config and its source path (None if repo is not factory-enabled)."""
    cfg_path = find_project_config_file(root_or_cwd)
    if cfg_path is None:
        return _deep_merge(DEFAULT_PROJECT_CONFIG, {}), None
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, json.JSONDecodeError):
        raw = {}

    merged = _deep_merge(DEFAULT_PROJECT_CONFIG, raw)
    cmds = merged.get("commands") or {}
    merged["commands"] = {
        "test": _normalize_cmd_list(cmds.get("test")),
        "lint": _normalize_cmd_list(cmds.get("lint")),
        "archLint": _normalize_cmd_list(cmds.get("archLint")),
        "postEdit": _normalize_cmd_list(cmds.get("postEdit")),
    }
    mode = str(merged.get("mode", "enforce")).lower()
    merged["mode"] = mode if mode in ("audit", "enforce") else "enforce"
    return merged, cfg_path
