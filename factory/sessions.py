"""Session role declarations, automatic concierge takeover, and resident git-operator lookup.

Hides:
- `.factory/sessions.json` schema and lookup rules
- Role token parsing (`urc` / `urp` / `ura` / `urd` / `urw` / `urr` / `urg`, plus legacy `urs` / `uro`)
- Automatic retirement of the previous concierge (and its resident git-operator) on `urc`
- Role guide composition (`roles/<role>.md` + `conventions/reply.md` + `.factory/project-rule.md`)
- External live-state snapshot on concierge takeover (tasks, git worktrees, running Orca sessions)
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
    "task-lead": "urt",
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
    "lead": "task-lead",
    "foreman": "task-lead",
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


def _extra_git_worktrees(main_repo: Path) -> list[tuple[str, str]]:
    """Return `(path, branch)` for non-main git worktrees of `main_repo`."""
    try:
        res = subprocess.run(
            ["git", "-C", str(main_repo), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return []
    except (OSError, subprocess.SubprocessError):
        return []

    main_real = os.path.realpath(str(main_repo))
    found: list[tuple[str, str]] = []
    cur_path = ""
    cur_branch = ""
    for line in res.stdout.splitlines() + [""]:
        if not line.strip():
            if cur_path and os.path.realpath(cur_path) != main_real:
                found.append((cur_path, cur_branch or "detached"))
            cur_path, cur_branch = "", ""
            continue
        if line.startswith("worktree "):
            cur_path = line[len("worktree ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            cur_branch = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
    return found


def _running_orca_sessions(main_repo: Path, exclude_ids: set[str]) -> list[dict[str, str]]:
    """Return currently working Orca agent sessions for `main_repo`, excluding own/retired IDs."""
    orca = _orca_bin()
    if not orca:
        return []
    try:
        res = subprocess.run([orca, "agent", "list", "--json"], capture_output=True, text=True, timeout=3)
        if res.returncode != 0:
            return []
        agents = json.loads(res.stdout).get("result", {}).get("agents") or []
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, TypeError):
        return []

    repo_real = os.path.realpath(str(main_repo))
    repo_name = main_repo.name.lower()
    out: list[dict[str, str]] = []
    for a in agents:
        if not isinstance(a, dict):
            continue
        sid = str(a.get("orcaSessionId") or "").strip()
        if not sid or sid in exclude_ids:
            continue
        if str(a.get("state") or "").lower() != "working":
            continue
        wt_id = str(a.get("worktreeId") or "")
        a_repo = str(a.get("repo") or "").lower()
        if not (repo_real in wt_id or a_repo == repo_name):
            continue
        out.append(
            {
                "id": sid,
                "agent": str(a.get("agent") or ""),
                "title": str(a.get("title") or "").strip(),
            }
        )
    return out


PLAYBOOK_BLOCK_RE = re.compile(r"<playbook\b[^>]*>.*?</playbook>", re.S)


def is_ephemeral_git_prompt(text: str) -> bool:
    """True when a dispatched `urg` prompt carries a one-shot task body after the git-ops playbook."""
    if not text:
        return False
    m_task = TASK_MARKER_RE.search(text)
    if not m_task:
        return False
    body = text[m_task.end() :]
    lines = body.splitlines()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip() and ln.strip() not in ("<USER_REQUEST>", "</USER_REQUEST>")), None)
    if first_idx is None:
        return False
    if parse_role_token(lines[first_idx]) != "git-operator":
        return False
    rest = "\n".join(lines[first_idx + 1 :])
    rest = PLAYBOOK_BLOCK_RE.sub("", rest)
    rest = rest.replace("<USER_REQUEST>", "").replace("</USER_REQUEST>", "").strip()
    return bool(rest)


def declare(
    main_repo: Path,
    own_ids: tuple[str, ...] | list[str],
    role: str,
    worktree: Optional[Path] = None,
    ephemeral: bool = False,
) -> dict[str, Any]:
    """Record a session's declared role.

    When `role == "concierge"`, automatically retires the previous concierge and its resident git
    session (leaving ephemeral task-scoped git-operator helpers untouched).
    """
    keys = session_keys(own_ids)
    if not keys or role not in VALID_ROLES:
        return {"changed": False}

    spath = sessions_path(main_repo)
    orca = (orca_ids() or [""])[0]
    retired: dict[str, str] = {}
    retired_orca_tabs: dict[str, str] = {}
    rename_git_resident = False

    with layout.repo_lock(main_repo):
        sessions = layout.load_dict(spath)
        current = sessions.get(keys[0])
        already_declared = isinstance(current, dict) and bool(current.get("declaredAt"))
        if _role_of(current) == role and already_declared:
            return {"changed": False}

        if role == "concierge":
            my_ids = set(keys) | ({orca} if orca else set())
            for k, v in list(sessions.items()):
                r = _role_of(v)
                if r not in ("concierge", "git-operator"):
                    continue
                if r == "git-operator" and isinstance(v, dict) and v.get("ephemeral"):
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
        is_ephemeral_git = role == "git-operator" and (
            ephemeral
            or any(isinstance(sessions.get(k), dict) and bool(sessions[k].get("ephemeral")) for k in record_keys)
        )
        for k in record_keys:
            prev = sessions.get(k) if isinstance(sessions.get(k), dict) else {}
            entry: dict[str, Any] = {**prev, "role": role, "declaredAt": _now()}
            if is_ephemeral_git:
                entry["ephemeral"] = True
            if orca:
                entry["orca"] = orca
            if worktree is not None and role in ("worker", "designer"):
                entry["worktree"] = str(worktree.resolve())
            sessions[k] = entry

        try:
            layout.save_json(spath, sessions)
        except OSError:
            return {"changed": False}

        if role == "git-operator" and orca and not is_ephemeral_git:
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
                rename_git_resident = True
            elif not existing:
                rename_git_resident = True

    if role == "concierge":
        labels = {"concierge": "旧窓口", "git-operator": "旧 Git 常駐"}
        for tab_id, r in retired_orca_tabs.items():
            _rename_tab(tab_id, f"【終了】閉じてよい（{labels[r]}）", timeout=3)
        if orca:
            _rename_tab(orca, f"★窓口 {main_repo.name}", timeout=3)

    if rename_git_resident and orca:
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

    if parts and role == "concierge":
        concierge_pb = layout.ENGINE_ROOT / "playbooks" / "ops" / "concierge.md"
        if concierge_pb.is_file():
            try:
                txt = concierge_pb.read_text(encoding="utf-8").strip()
                if txt:
                    parts.append(txt)
            except OSError:
                pass

    if parts and role in ("concierge", "task-lead"):
        bp = layout.ENGINE_ROOT / "blueprint.yaml"
        if bp.is_file():
            try:
                txt = bp.read_text(encoding="utf-8").strip()
                if txt:
                    parts.append("## 工程ブループリント（`blueprint.yaml`）\n\n```yaml\n" + txt + "\n```")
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
        f"作業フォルダ：`{wdir}`（`decisions/<主題>.md` は `concierge`/`planner`、`active/<task>/review.md` は `concierge`/`reviewer`、`draft.md` は `concierge`/`task-lead`/`planner`/`architect`、`report.md` は `concierge`/`task-lead`/`planner`/`architect`/`reviewer`/`worker` のみ）\n"
        f"デザイン成果物：隔離 worktree の `.factory/design/` に閉じ込める（`design.html`・`design.md` のみ、`designer` 専用、worktree 削除と同時に掃除）\n"
        f"一時置き場：`{tdir}`（git-operator への依頼文・起動用 spec・試作スクリプト・中間 JSON/HTML はすべてここ）\n"
        f"`.factory/` は工場の状態ファイル専用で、上記と `.factory/{layout.REPO_RULES}`（`concierge` 専用）以外の書類は置かない。"
    )
    parts.append(note)
    return "\n\n---\n\n".join(parts)


def format_takeover_summary(
    main_repo: Path,
    retired: dict[str, str],
    unfinished_tasks: dict[str, Any],
    cfg: Optional[dict[str, Any]] = None,
) -> str:
    """Short factual live-state snapshot injected when a new concierge declares `urc`."""
    lines: list[str] = []
    if retired:
        tabs = ", ".join(f"{sid} ({r})" for sid, r in retired.items())
        lines.append(f"- 引退させた旧セッション（ユーザーへ1行で閉じてよいと伝える）：{tabs}")

    task_wt_paths: set[str] = set()
    if unfinished_tasks:
        items: list[str] = []
        for tid, val in unfinished_tasks.items():
            if isinstance(val, dict):
                st = str(val.get("status") or "")
                title = str(val.get("title") or "").strip()
                br = str(val.get("branch") or "").strip()
                wt = str(val.get("worktreePath") or "").strip()
                if wt:
                    task_wt_paths.add(os.path.realpath(wt))
                meta = [p for p in (st, br, wt) if p]
                label = f"{tid}「{title}」" if title else tid
                items.append(f"{label}（{' / '.join(meta)}）" if meta else label)
            else:
                items.append(f"{tid}={val}")
        lines.append(f"- 未完了タスク（`.factory/tasks.json`）：" + "； ".join(items))
    else:
        lines.append("- 未完了タスク（`.factory/tasks.json`）：なし")

    extra_wts = [(p, br) for p, br in _extra_git_worktrees(main_repo) if os.path.realpath(p) not in task_wt_paths]
    if extra_wts:
        wt_desc = "； ".join(f"{p}（{br}）" for p, br in extra_wts)
        lines.append(f"- 管理外 worktree（`git worktree list`）：{wt_desc}")

    exclude = set(orca_ids()) | set(retired.keys())
    running = _running_orca_sessions(main_repo, exclude)
    if running:
        run_desc = "； ".join(f"{r['title'] or r['id']}（{r['agent']} / {r['id']}）" for r in running)
        lines.append(f"- 稼働中の別セッション（`orca agent list`）：{run_desc}")

    lines.append("- 残タスク・優先順位の正本は GitHub Issue・`decisions/`・ユーザーの指示のみ。")
    return "## 実状態スナップショット（自動取得）\n" + "\n".join(lines)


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
        if not isinstance(v, dict) or _role_of(v) != "git-operator" or v.get("ephemeral"):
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
    ephemeral: bool = False,
) -> dict[str, Any]:
    norm_role = normalize_role(role) or role
    spath = sessions_path(repo)
    live = live_orca_sessions() if (norm_role == "git-operator" and not ephemeral) else None
    rename_target: Optional[str] = None

    with layout.repo_lock(repo):
        sessions = layout.load_dict(spath)
        orca_sid = (
            resolve_git_orca_session_id(sessions, session_id, dispatch_id, live)
            if (norm_role == "git-operator" and not ephemeral)
            else session_id
        )

        entry: dict[str, Any] = {
            "role": norm_role,
            "dispatchId": dispatch_id,
            "sessionId": orca_sid or session_id,
            "paneKey": pane_key,
            "registeredAt": _now(),
        }
        if ephemeral:
            entry["ephemeral"] = True

        if norm_role == "git-operator" and not ephemeral:
            if orca_sid and (live is None or orca_sid in live):
                entry["orcaSessionId"] = orca_sid
            if session_id and orca_sid and session_id != orca_sid:
                entry["terminalId"] = session_id
            # Prune superseded resident git-operator entries so restarts do not accumulate stale rows.
            for k, v in list(sessions.items()):
                if not isinstance(v, dict) or _role_of(v) != "git-operator" or v.get("ephemeral"):
                    continue
                if dispatch_id and v.get("dispatchId") and v.get("dispatchId") != dispatch_id:
                    sessions.pop(k, None)

        for key in (session_id, orca_sid, pane_key):
            if key:
                prev = sessions.get(key)
                sessions[key] = {**(prev if isinstance(prev, dict) else {}), **entry}

        if norm_role == "git-operator" and not ephemeral:
            layout.save_json(git_agent_path(repo), entry)
            rename_target = str(entry.get("orcaSessionId") or session_id or "") or None

        layout.save_json(spath, sessions)

    if rename_target:
        _rename_tab(rename_target, f"Git 常駐 {repo.name}", timeout=20)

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
