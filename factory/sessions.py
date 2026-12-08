"""Session role declarations, automatic concierge takeover, and resident git-operator lookup.

Hides:
- `.factory/sessions.json` schema and lookup rules
- Role token parsing (`urc` / `urp` / `ura` / `urd` / `urw` / `urr` / `urg`, plus legacy `urs` / `uro`)
- Automatic retirement of the previous concierge (and its resident git-operator) on `urc`
- Role guide composition (`roles/<role>.md` + `conventions/reply.md` + `.factory/project-rule.md`)
- Handoff freshness inspection
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

from factory import layout

ROLE_TO_TOKEN: dict[str, str] = {
    "concierge": "urc",
    "planner": "urp",
    "architect": "ura",
    "designer": "urd",
    "worker": "urw",
    "reviewer": "urr",
    "git-operator": "urg",
}
ROLE_TOKENS: dict[str, str] = {
    **{tok: role for role, tok in ROLE_TO_TOKEN.items()},
    # Legacy token aliases so existing sessions/skills keep resolving cleanly
    "urs": "planner",
    "uro": "git-operator",
}
LEGACY_ROLE_ALIASES: dict[str, str] = {
    "side": "planner",
    "advisor": "planner",
    "assistant": "planner",
    "git": "git-operator",
    "operator": "git-operator",
}
VALID_ROLES = frozenset(ROLE_TO_TOKEN.keys())
ROLE_TOKEN_RE = re.compile(r"^[ \t`*]*[/$]?(" + "|".join(ROLE_TOKENS) + r")[ \t`*]*$", re.I)
TASK_MARKER_RE = re.compile(r"^[ \t]*=== TASK ===[ \t]*$", re.M)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def normalize_role(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    r = raw.strip().lower()
    r = LEGACY_ROLE_ALIASES.get(r, r)
    return r if r in VALID_ROLES else None


def _role_of(entry: Any) -> Optional[str]:
    return normalize_role(entry.get("role") if isinstance(entry, dict) else entry)


def orca_ids() -> list[str]:
    """Orca tab IDs inherited from the environment (not unique across child agent CLIs)."""
    ids = (os.environ.get("ORCA_AGENT_SESSION_ID", "").strip(), os.environ.get("ORCA_PANE_KEY", "").strip())
    return [i for i in ids if i]


def session_keys(own_ids: tuple[str, ...] | list[str]) -> list[str]:
    """Own session IDs come first and alone so child CLIs do not inherit a parent tab's role."""
    own = [i for i in own_ids if i]
    return own or orca_ids()


def sessions_path(main_repo: Path) -> Path:
    return layout.state_file(main_repo, "sessions.json")


def git_agent_path(main_repo: Path) -> Path:
    return layout.state_file(main_repo, "git-agent.json")


def lookup_session(main_repo: Optional[Path], own_ids: tuple[str, ...] | list[str]) -> tuple[Optional[str], dict[str, Any]]:
    """Return `(role, entry)` for the current session, or `(None, {})` if undeclared."""
    if not main_repo:
        return None, {}
    sessions = layout.load_dict(sessions_path(main_repo))
    if not sessions:
        return None, {}

    for sid in session_keys(own_ids):
        if sid in sessions:
            entry = sessions[sid]
            r = _role_of(entry)
            if r:
                return r, (entry if isinstance(entry, dict) else {"role": r})

    # A resident git session registered via `register-session` before declaring `urg` is known only by Orca's ID.
    for sid in orca_ids():
        entry = sessions.get(sid)
        if isinstance(entry, dict) and "registeredAt" in entry and "declaredAt" not in entry:
            r = _role_of(entry)
            if r:
                return r, entry

    return None, {}


def _orca_bin() -> Optional[str]:
    if os.environ.get("FACTORY_ORCA_LIVE") == "0":
        return None
    return shutil.which("orca")


def live_orca_sessions() -> Optional[set[str]]:
    """Session IDs Orca currently lists, or None when Orca cannot be queried."""
    orca = _orca_bin()
    if not orca:
        return None
    try:
        res = subprocess.run([orca, "agent", "list", "--json"], capture_output=True, text=True, timeout=20)
        return {str(a.get("orcaSessionId")) for a in json.loads(res.stdout)["result"]["agents"]}
    except Exception:
        return None


def _rename_tab(session_id: str, name: str, timeout: int = 3) -> None:
    orca = _orca_bin()
    if not orca or not session_id:
        return
    try:
        subprocess.run(
            [orca, "chat", "rename", "--session", session_id, "--name", name, "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def handoff_info(main_repo: Path, cfg: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
    """Inspect `docs_dir/handoff.md` freshness and length."""
    path = layout.docs_dir(main_repo, cfg) / "handoff.md"
    if not path.is_file():
        return None
    age_h = (dt.datetime.now().timestamp() - path.stat().st_mtime) / 3600
    lines = len(path.read_text(encoding="utf-8", errors="ignore").splitlines())
    warnings: list[str] = []
    if age_h > 3:
        warnings.append(f"written {age_h:.0f} hours ago: check the current state yourself before relying on it")
    if lines > 60:
        warnings.append(f"{lines} lines: it should be one screen of current state, rewrite it once you have taken over")
    return {"path": str(path), "ageHours": round(age_h, 1), "lines": lines, "warnings": warnings}


def declare(
    main_repo: Path,
    own_ids: tuple[str, ...] | list[str],
    role: str,
    worktree: Optional[Path] = None,
) -> dict[str, Any]:
    """Record a session's declared role.

    When `role == "concierge"`, automatically retires the previous concierge and its resident git
    session (replacing the manual `takeover` command).
    """
    keys = session_keys(own_ids)
    if not keys or role not in VALID_ROLES:
        return {"changed": False}

    spath = sessions_path(main_repo)
    sessions = layout.load_dict(spath)
    current = sessions.get(keys[0])
    already_declared = isinstance(current, dict) and bool(current.get("declaredAt"))
    if _role_of(current) == role and already_declared:
        return {"changed": False}

    orca = (orca_ids() or [""])[0]
    retired: dict[str, str] = {}
    retired_orca_tabs: dict[str, str] = {}

    if role == "concierge":
        my_ids = set(keys) | ({orca} if orca else set())
        for k, v in list(sessions.items()):
            r = _role_of(v)
            if r not in ("concierge", "git-operator"):
                continue
            v_orca = v.get("orca") if isinstance(v, dict) else None
            if k in my_ids or (v_orca and v_orca in my_ids):
                continue
            retired[k] = r
            tab_id = str(v_orca or (v.get("orcaSessionId") if isinstance(v, dict) else "") or k).strip()
            if tab_id:
                retired_orca_tabs[tab_id] = r
            sessions.pop(k, None)
        # Always drop any stale git-agent.json: a resident git-operator belongs strictly to the concierge that started it.
        git_agent_path(main_repo).unlink(missing_ok=True)

    record_keys = list(dict.fromkeys(keys + ([orca] if (role == "git-operator" and orca) else [])))
    for k in record_keys:
        prev = sessions.get(k) if isinstance(sessions.get(k), dict) else {}
        entry: dict[str, Any] = {**prev, "role": role, "declaredAt": _now()}
        if orca:
            entry["orca"] = orca
        if worktree is not None and role in ("worker", "designer"):
            entry["worktree"] = str(worktree.resolve())
        sessions[k] = entry

    try:
        layout.save_json(spath, sessions)
    except OSError:
        return {"changed": False}

    if role == "concierge":
        labels = {"concierge": "旧窓口", "git-operator": "旧 Git 常駐"}
        for tab_id, r in retired_orca_tabs.items():
            _rename_tab(tab_id, f"【終了】閉じてよい（{labels[r]}）", timeout=3)
        if orca:
            _rename_tab(orca, f"★窓口 {main_repo.name}", timeout=3)

    if role == "git-operator" and orca:
        ga_path = git_agent_path(main_repo)
        existing = layout.load_dict(ga_path)
        if existing.get("dispatchId") and not existing.get("orcaSessionId"):
            updated = {**existing, "role": "git-operator", "sessionId": orca, "orcaSessionId": orca}
            if existing.get("sessionId") and existing.get("sessionId") != orca and not existing.get("terminalId"):
                updated["terminalId"] = existing["sessionId"]
            try:
                layout.save_json(ga_path, updated)
                for k in record_keys:
                    sessions[k] = {**sessions[k], "dispatchId": existing["dispatchId"], "orcaSessionId": orca}
                layout.save_json(spath, sessions)
            except OSError:
                pass
        _rename_tab(orca, f"Git 常駐 {main_repo.name}", timeout=3)

    return {"changed": True, "role": role, "retired": retired}


def parse_role_token(text: str) -> Optional[str]:
    """Parse a role token ONLY from the first meaningful line of a prompt (or right after `=== TASK ===`).

    Scanning only the header prevents embedded specs or bullets (e.g. `urw` inside a review spec or `- urc`)
    from hijacking a session's role.
    """
    if not text:
        return None
    m_task = TASK_MARKER_RE.search(text)
    body = text[m_task.end() :] if m_task else text
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line in ("<USER_REQUEST>", "</USER_REQUEST>"):
            continue
        m = ROLE_TOKEN_RE.match(line)
        return ROLE_TOKENS[m.group(1).lower()] if m else None
    return None


def build_role_guide(main_repo: Path, role: str, cfg: Optional[dict[str, Any]] = None) -> str:
    """Compose shared role guide + reply principles + repo-specific rules + folder guidance."""
    parts: list[str] = []
    shared_guide = layout.ENGINE_ROOT / "roles" / f"{role}.md"
    if shared_guide.is_file():
        try:
            txt = shared_guide.read_text(encoding="utf-8").strip()
            if txt:
                parts.append(txt)
        except OSError:
            pass

    reply = layout.ENGINE_ROOT / "conventions" / "reply.md"
    if parts and reply.is_file():
        try:
            txt = reply.read_text(encoding="utf-8").strip()
            if txt:
                parts.append(txt)
        except OSError:
            pass

    rule_path = layout.project_rule_path(main_repo)
    if parts and rule_path.is_file():
        try:
            txt = rule_path.read_text(encoding="utf-8").strip()
            if txt:
                parts.append("## このリポだけの決まり（上の共通の手引きと食い違うときは、こちらを優先する）\n\n" + txt)
        except OSError:
            pass

    if not parts:
        return ""

    wdir = layout.docs_dir(main_repo, cfg)
    tdir = layout.tmp_dir(main_repo) or Path("/tmp/factory")
    note = (
        f"作業フォルダ：`{wdir}`（`handoff.md` は `concierge` 専用、`decisions/<主題>.md` は `concierge`/`planner`、`active/<task>/review.md` は `concierge`/`reviewer`、`draft.md` は `concierge`/`planner`/`architect`、`report.md` は `concierge`/`planner`/`architect`/`reviewer`/`worker` のみ）\n"
        f"デザイン成果物：隔離 worktree の `.factory/design/` に閉じ込める（`design.html`・`design.md` のみ、`designer` 専用、worktree 削除と同時に掃除）\n"
        f"一時置き場：`{tdir}`（git-operator への依頼文・起動用 spec・試作スクリプト・中間 JSON/HTML はすべてここ）\n"
        f"`.factory/` は工場の状態ファイル専用で、上記と `.factory/{layout.REPO_RULES}`（`concierge` 専用）以外の書類は置かない。"
    )
    parts.append(note)
    return "\n\n---\n\n".join(parts)


def format_takeover_summary(
    main_repo: Path,
    retired: dict[str, str],
    unfinished_tasks: dict[str, str],
    cfg: Optional[dict[str, Any]] = None,
) -> str:
    """Short context block appended when a new concierge declares `urc`."""
    lines: list[str] = []
    if retired:
        tabs = ", ".join(f"{sid} ({r})" for sid, r in retired.items())
        lines.append(f"- 引退させた旧セッション（ユーザーへ1行で閉じてよいと伝える）：{tabs}")
    h = handoff_info(main_repo, cfg)
    if h:
        warn = f" / 注意: {'; '.join(h['warnings'])}" if h["warnings"] else ""
        lines.append(f"- 引き継ぎメモ：`{h['path']}`（{h['lines']}行・{h['ageHours']}時間前{warn}）")
    else:
        lines.append(f"- 引き継ぎメモ：なし（`{layout.docs_dir(main_repo, cfg) / 'handoff.md'}`）")
    if unfinished_tasks:
        items = ", ".join(f"{tid}={st}" for tid, st in unfinished_tasks.items())
        lines.append(f"- 未完了タスク：{items}（旧窓口が起動したワーカーは旧窓口へ通知されるため `orca agent list --json` で実状態を確認）")
    return "## 引き継ぎ状況（自動取得）\n" + "\n".join(lines) if lines else ""


def resolve_git_orca_session_id(
    sessions: dict[str, Any],
    given_sid: Optional[str],
    dispatch_id: Optional[str],
    live: Optional[set[str]],
) -> Optional[str]:
    """Resolve a real `orcaSessionId` for a resident git session (when `worker-start` returned a structworker handle)."""
    if live is None:
        return given_sid
    if given_sid and given_sid in live:
        return given_sid

    claimed_elsewhere: set[str] = set()
    for k, v in sessions.items():
        if not isinstance(v, dict) or _role_of(v) != "git-operator":
            continue
        did = v.get("dispatchId")
        if did and did != dispatch_id:
            claimed_elsewhere.add(str(v.get("orca") or v.get("orcaSessionId") or k).strip())

    candidates: list[tuple[str, str]] = []
    for k, v in sessions.items():
        if not isinstance(v, dict) or _role_of(v) != "git-operator":
            continue
        orca_id = str(v.get("orca") or v.get("orcaSessionId") or k).strip()
        if orca_id and orca_id in live and orca_id not in claimed_elsewhere:
            ts = str(v.get("declaredAt") or v.get("registeredAt") or "")
            candidates.append((ts, orca_id))
    if candidates:
        candidates.sort()
        return candidates[-1][1]
    return None


def register_session(
    repo: Path,
    role: str,
    session_id: Optional[str] = None,
    pane_key: Optional[str] = None,
    dispatch_id: Optional[str] = None,
) -> dict[str, Any]:
    norm_role = normalize_role(role) or role
    spath = sessions_path(repo)
    sessions = layout.load_dict(spath)
    live = live_orca_sessions() if norm_role == "git-operator" else None
    orca_sid = resolve_git_orca_session_id(sessions, session_id, dispatch_id, live) if norm_role == "git-operator" else session_id

    entry: dict[str, Any] = {
        "role": norm_role,
        "dispatchId": dispatch_id,
        "sessionId": orca_sid or session_id,
        "paneKey": pane_key,
        "registeredAt": _now(),
    }
    if norm_role == "git-operator":
        if orca_sid and (live is None or orca_sid in live):
            entry["orcaSessionId"] = orca_sid
        if session_id and orca_sid and session_id != orca_sid:
            entry["terminalId"] = session_id

    for key in (session_id, orca_sid, pane_key):
        if key:
            prev = sessions.get(key)
            sessions[key] = {**(prev if isinstance(prev, dict) else {}), **entry}

    if norm_role == "git-operator":
        layout.save_json(git_agent_path(repo), entry)
        rename_target = entry.get("orcaSessionId") or session_id
        if rename_target:
            _rename_tab(str(rename_target), f"Git 常駐 {repo.name}", timeout=20)

    layout.save_json(spath, sessions)
    return entry


def git_agent_info(repo: Path) -> dict[str, Any]:
    info = layout.load_json(git_agent_path(repo), None)
    gone = None
    live = live_orca_sessions()
    if info and live is not None:
        # Only mark closed when a real `orcaSessionId` has been recorded and is no longer live.
        # A freshly registered git-operator session waiting for its first `urg` turn has no `orcaSessionId` yet.
        orca_sid = info.get("orcaSessionId")
        if orca_sid and orca_sid not in live:
            gone, info = info, None
    out: dict[str, Any] = {"repo": str(repo), "gitAgent": info, **({"closed": gone} if gone else {})}
    tdir = layout.tmp_dir(repo) or Path(f"/tmp/factory/{repo.name}")
    if info and info.get("dispatchId"):
        out["sendExample"] = f'orca orchestration send --to dispatch:{info["dispatchId"]} --subject "<subject>" --body-file "{tdir}/<request>.md"'
    else:
        out["nextStep"] = [
            f'{layout.GIT_BIN} launch --repo "{repo}" --role git-operator',
        ]
    return out
