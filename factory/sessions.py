"""Session role declarations and automatic concierge takeover.

Hides:
- `.factory/sessions.json` schema and lookup rules
- Role token parsing (`urc` / `urt` / `uri` / `urp` / `ura` / `urd` / `urw` / `urr`, plus legacy `urs`)
- Automatic retirement of the previous concierge on `urc`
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
import time
from pathlib import Path
from typing import Any, Optional

from factory import layout

HANDOVER_TTL_SECONDS = 72 * 3600

ROLE_TO_TOKEN: dict[str, str] = {
    "concierge": "urc",
    "task-lead": "urt",
    "researcher": "uri",
    "planner": "urp",
    "architect": "ura",
    "designer": "urd",
    "worker": "urw",
    "reviewer": "urr",
}
ROLE_TOKENS: dict[str, str] = {
    **{tok: role for role, tok in ROLE_TO_TOKEN.items()},
    # Legacy token aliases so existing sessions/skills keep resolving cleanly
    "urs": "planner",
}
LEGACY_ROLE_ALIASES: dict[str, str] = {
    "side": "planner",
    "advisor": "planner",
    "assistant": "planner",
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


def declare(
    main_repo: Path,
    own_ids: tuple[str, ...] | list[str],
    role: str,
    worktree: Optional[Path] = None,
) -> dict[str, Any]:
    """Record a session's declared role.

    When `role == "concierge"`, automatically retires the previous concierge session.
    """
    keys = session_keys(own_ids)
    if not keys or role not in VALID_ROLES:
        return {"changed": False}

    spath = sessions_path(main_repo)
    orca = (orca_ids() or [""])[0]
    retired: dict[str, str] = {}
    retired_orca_tabs: dict[str, str] = {}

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
                if r != "concierge":
                    continue
                v_orca = v.get("orca") if isinstance(v, dict) else None
                if k in my_ids or (v_orca and v_orca in my_ids):
                    continue
                retired[k] = r
                tab_id = str(v_orca or (v.get("orcaSessionId") if isinstance(v, dict) else "") or k).strip()
                if tab_id:
                    retired_orca_tabs[tab_id] = r
                sessions.pop(k, None)

        for k in keys:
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
        for tab_id in retired_orca_tabs:
            _rename_tab(tab_id, f"Archived {main_repo.name}", timeout=3)
        if orca:
            _rename_tab(orca, f"Concierge {main_repo.name}", timeout=3)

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


def _blueprint_hard_gates() -> list[str]:
    """Read `blueprint.autonomy.hard_gates` from `blueprint.yaml` (SSOT) without external YAML deps."""
    bp = layout.ENGINE_ROOT / "blueprint.yaml"
    if not bp.is_file():
        return []
    try:
        lines = bp.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []

    items: list[str] = []
    in_section = False
    section_indent = -1
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if not in_section:
            if stripped == "hard_gates:":
                in_section = True
                section_indent = indent
            continue
        if indent <= section_indent:
            break
        if stripped.startswith("- "):
            items.append(stripped[2:].strip())
    return items


def _format_autonomy_guide(role: str, cfg: dict[str, Any]) -> str:
    if layout.autonomy_mode(cfg) != "auto":
        return ""
    if role == "concierge":
        role_hint = (
            "新規テーマ初回は完成仕様を固定せず「仮ゴール（Draft v0）」として 1 回合意を取る（`goal_confirm`、着手・`task-lead` 起動はまだ行わない）。"
            "画面・UI を伴う場合は作業フォルダの `decisions/<主題>.html`（仮ゴール・粗い画面／導線・禁止事項・これから調べる未確定事項）をブラウザで開いて方向合わせする（純粋な CLI・API はテキスト可）。"
            "合意後は細分化スライスで進め、工程ごと（調査・細分化・デザイン・統合）に同じ `decisions/<主題>.html` を v1・v2… へ版上げ＋`decisions/<主題>.md` へ記録し、前提崩壊とハードゲート時だけ停止する。"
        )
    elif role == "task-lead":
        role_hint = (
            "`design_confirm`・軽微な設計分岐で `ask` を上げず配下で通し切り、"
            "自律判断要点と `decisions/<主題>.html` への更新差分（確定仕様・UI・実画面 URL・微調整点）を `worker_done` に含めて返す（仮前提崩壊とハードゲートは停止）。"
        )
    elif role == "designer":
        role_hint = (
            "`design_confirm` で待機せず最も素直な全体構成 1 案の選定理由を `design.md` に記録し、"
            "ブラウザー目視確認・自己点検まで完了して報告する。"
        )
    else:
        role_hint = (
            "可逆な小判断はゴールと一次根拠に照らして最も素直な 1 案を自律選択し、選定理由を成果物へ簡潔に残す。"
        )

    lines = [
        "## 自律モード（`factory.json`: `autonomy: auto`）",
        f"- 必須ルール（`{role}`）：{role_hint}",
    ]
    protected = [str(b).strip() for b in (cfg.get("protectedBranches") or []) if str(b).strip()]
    if protected:
        lines.append(f"- 保護ブランチ：{', '.join(f'`{b}`' for b in protected)}（直接 push・自動マージ禁止）")
    hard_gates = _blueprint_hard_gates()
    if hard_gates:
        lines.append("- ハードゲート（`autonomy: auto` でも必ず停止してユーザー承認を得る）：")
        for g in hard_gates:
            lines.append(f"  - {g}")
    return "\n".join(lines)


REPLY_FULL_ROLES: frozenset[str] = frozenset({"concierge", "planner", "task-lead"})
REPLY_COMMON_SECTION_HEADING = "## 事実規律と出力の制約"

CONCIERGE_FULL_STAGES: frozenset[str] = frozenset(
    {
        "research",
        "discuss",
        "breakdown",
        "issue",
        "issue_apply",
        "deliver",
        "architecture",
        "close",
        "external_review",
        "external_message",
    }
)
CONCIERGE_GATE_ONLY_STAGES: frozenset[str] = frozenset({"design", "finish"})
CONCIERGE_OMITTED_STAGES: frozenset[str] = frozenset({"implement", "review", "bugfix"})

TASK_LEAD_STAGES: frozenset[str] = frozenset(
    {"deliver", "research", "architecture", "design", "implement", "review", "bugfix", "finish"}
)
TASK_LEAD_OMITTED_STAGES: frozenset[str] = frozenset(
    {"discuss", "breakdown", "issue", "issue_apply", "close", "external_review", "external_message"}
)


def _split_yaml_mapping_blocks(lines: list[str], indent: int) -> list[tuple[str, list[str]]]:
    """Split contiguous YAML lines into `(key, block_lines)` for keys at exact `indent` spaces."""
    blocks: list[tuple[str, list[str]]] = []
    cur_key: Optional[str] = None
    cur_lines: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            cur_indent = len(raw) - len(raw.lstrip(" "))
            if cur_indent == indent and not stripped.startswith("- ") and ":" in stripped:
                key = stripped.split(":", 1)[0].strip()
                if cur_key is not None:
                    blocks.append((cur_key, cur_lines))
                cur_key = key
                cur_lines = [raw]
                continue
        if cur_key is not None:
            cur_lines.append(raw)
    if cur_key is not None:
        blocks.append((cur_key, cur_lines))
    return blocks


def _filter_gate_blocks(gates_lines: list[str], autonomy: str) -> list[str]:
    """Keep gate entries from a `gates:` block, stripping `auto:` keys when in `standard` mode."""
    if autonomy == "auto":
        return gates_lines
    out = [gates_lines[0]]
    for _gname, glines in _split_yaml_mapping_blocks(gates_lines[1:], indent=8):
        out.append(glines[0])
        for prop_key, plines in _split_yaml_mapping_blocks(glines[1:], indent=10):
            if prop_key == "auto":
                continue
            out.extend(plines)
    return out


def _filter_stage_block(stage_name: str, stage_lines: list[str], role: str, autonomy: str) -> list[str]:
    """Filter a single `stages.<name>` block for `(role, autonomy)`."""
    if role == "task-lead":
        if stage_name in TASK_LEAD_OMITTED_STAGES:
            return []
        keep_keys: Optional[frozenset[str]] = None
    elif role == "concierge":
        if stage_name in CONCIERGE_OMITTED_STAGES:
            return []
        if stage_name in CONCIERGE_GATE_ONLY_STAGES:
            keep_keys = frozenset({"role", "outputs", "gates"})
        else:
            keep_keys = None
    else:
        keep_keys = None

    out = [stage_lines[0]]
    for prop_key, plines in _split_yaml_mapping_blocks(stage_lines[1:], indent=6):
        if keep_keys is not None and prop_key not in keep_keys:
            continue
        if prop_key == "gates":
            out.extend(_filter_gate_blocks(plines, autonomy))
        else:
            out.extend(plines)
    return out


def _filter_autonomy_block(autonomy_lines: list[str], autonomy: str) -> list[str]:
    """Keep only the active autonomy mode (and `hard_gates` in `auto` mode)."""
    out = [autonomy_lines[0]]
    for prop_key, plines in _split_yaml_mapping_blocks(autonomy_lines[1:], indent=4):
        if prop_key == "default":
            if autonomy == "standard":
                out.extend(plines)
        elif prop_key == "modes":
            out.append(plines[0])
            for mode_key, mlines in _split_yaml_mapping_blocks(plines[1:], indent=6):
                if mode_key == autonomy:
                    out.extend(mlines)
        elif prop_key == "hard_gates":
            if autonomy == "auto":
                out.extend(plines)
        else:
            out.extend(plines)
    return out


def render_blueprint_for_role(role: str, autonomy: str = "standard") -> str:
    """Return a role- and autonomy-scoped valid YAML slice of `blueprint.yaml` (SSOT)."""
    bp = layout.ENGINE_ROOT / "blueprint.yaml"
    if not bp.is_file():
        return ""
    try:
        raw_lines = bp.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""

    out: list[str] = []
    bp_start = -1
    for idx, line in enumerate(raw_lines):
        if line.strip() == "blueprint:":
            out.append(line)
            bp_start = idx + 1
            break
        out.append(line)
    if bp_start < 0:
        return "\n".join(raw_lines).strip()

    for sec_key, sec_lines in _split_yaml_mapping_blocks(raw_lines[bp_start:], indent=2):
        if sec_key == "autonomy":
            out.extend(_filter_autonomy_block(sec_lines, autonomy))
        elif sec_key == "start":
            if role == "concierge":
                out.extend(sec_lines)
        elif sec_key == "stages":
            out.append(sec_lines[0])
            for stage_name, stage_lines in _split_yaml_mapping_blocks(sec_lines[1:], indent=4):
                filtered = _filter_stage_block(stage_name, stage_lines, role, autonomy)
                if filtered:
                    out.extend(filtered)
        else:
            out.extend(sec_lines)

    # Collapse consecutive blank lines for clean output
    cleaned: list[str] = []
    for line in out:
        if not line.strip() and cleaned and not cleaned[-1].strip():
            continue
        cleaned.append(line.rstrip())
    return "\n".join(cleaned).strip()


def _extract_reply_guide_for_role(role: str) -> str:
    """Return full `conventions/reply.md` for human/orchestration roles, or only common constraints for internal roles."""
    reply = layout.ENGINE_ROOT / "conventions" / "reply.md"
    if not reply.is_file():
        return ""
    try:
        full_txt = layout.render_engine_text(reply.read_text(encoding="utf-8")).strip()
    except OSError:
        return ""
    if not full_txt:
        return ""
    if role in REPLY_FULL_ROLES:
        return full_txt

    idx = full_txt.find(REPLY_COMMON_SECTION_HEADING)
    if idx < 0:
        return full_txt
    section = full_txt[idx:].strip()
    # Stop before any subsequent `## ` heading if one is ever added later
    rest = section[len(REPLY_COMMON_SECTION_HEADING) :]
    m_next = re.search(r"\n##\s+", rest)
    if m_next:
        section = section[: len(REPLY_COMMON_SECTION_HEADING) + m_next.start()].strip()
    return section


def build_role_guide(
    main_repo: Path,
    role: str,
    cfg: Optional[dict[str, Any]] = None,
    *,
    checks: Optional[tuple[str, ...] | list[str]] = None,
) -> str:
    """Compose shared role guide + scoped blueprint + role-appropriate reply rules + repo rules + folder guidance."""
    effective_cfg = cfg if cfg is not None else layout.load_config(main_repo)
    autonomy = layout.autonomy_mode(effective_cfg)
    parts: list[str] = []
    shared_guide = layout.ENGINE_ROOT / "roles" / f"{role}.md"
    if shared_guide.is_file():
        try:
            txt = layout.render_engine_text(shared_guide.read_text(encoding="utf-8")).strip()
            if txt:
                parts.append(txt)
        except OSError:
            pass

    if not parts:
        return ""

    # Put active autonomy policy at the very front so it stays inside Claude Code's 2KB preview window.
    autonomy_guide = _format_autonomy_guide(role, effective_cfg)
    if autonomy_guide:
        parts.insert(0, autonomy_guide)

    if parts and role == "concierge":
        concierge_pb = layout.ENGINE_ROOT / "playbooks" / "ops" / "concierge.md"
        if concierge_pb.is_file():
            try:
                txt = layout.render_engine_text(concierge_pb.read_text(encoding="utf-8")).strip()
                if txt:
                    parts.append(txt)
            except OSError:
                pass

    if parts and role in ("concierge", "task-lead"):
        bp_txt = render_blueprint_for_role(role, autonomy)
        if bp_txt:
            parts.append("## 工程ブループリント（`blueprint.yaml`）\n\n```yaml\n" + bp_txt + "\n```")

    reply_txt = _extract_reply_guide_for_role(role)
    if parts and reply_txt:
        parts.append(reply_txt)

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

    wdir = layout.docs_dir(main_repo, effective_cfg)
    tdir = layout.tmp_dir(main_repo) or Path("/tmp/factory")
    note_lines = [
        f"リポジトリパス（`--repo` に渡す値。リポ内で実行するときは省略可）：`{main_repo}`",
        f"作業フォルダ：`{wdir}`（{layout.describe_doc_rules()}）",
        "デザイン成果物：隔離 worktree の `.factory/design/` に閉じ込める（`design.html`・`design.md` のみ、`designer` 専用、worktree 削除と同時に掃除）",
        f"一時置き場：`{tdir}`（起動用 spec・試作スクリプト・中間 JSON/HTML はすべてここ）",
        f"`.factory/` は工場の状態ファイル専用で、上記と `.factory/{layout.REPO_RULES}`・`.factory/{layout.HANDOVER_FILE}`（いずれも `concierge` 専用）以外の書類は置かない。",
    ]
    if role == "worker":
        effective_checks = tuple(checks) if checks is not None else tuple(effective_cfg.get("checks") or ())
        if effective_checks:
            joined = " / ".join(f"`{c}`" for c in effective_checks)
            note_lines.append(f"登録済みの自動チェック：{joined}（完了前に実行する。`factory.json` を探しに行く必要はない）")
        else:
            note_lines.append("登録済みの自動チェック：なし（`factory.json` を探しに行く必要も、未設定である旨を完了報告へ書く必要もない）")
    parts.append("\n".join(note_lines))
    return "\n\n---\n\n".join(parts)


def expire_stale_handover(main_repo: Path, now: Optional[float] = None) -> bool:
    """Remove `.factory/handover.md` if its mtime is older than `HANDOVER_TTL_SECONDS`."""
    hpath = layout.handover_path(main_repo)
    try:
        st = hpath.stat()
    except OSError:
        return False
    cur = time.time() if now is None else now
    if (cur - st.st_mtime) > HANDOVER_TTL_SECONDS:
        try:
            hpath.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    return False


def load_or_expire_handover(main_repo: Path, now: Optional[float] = None) -> tuple[Optional[str], Optional[float]]:
    """Return `(content, age_seconds)` if `.factory/handover.md` is fresh (<= 72h), else delete if expired."""
    hpath = layout.handover_path(main_repo)
    try:
        st = hpath.stat()
    except OSError:
        return None, None
    cur = time.time() if now is None else now
    age = max(0.0, cur - st.st_mtime)
    if age > HANDOVER_TTL_SECONDS:
        try:
            hpath.unlink(missing_ok=True)
        except OSError:
            pass
        return None, None
    try:
        txt = hpath.read_text(encoding="utf-8").strip()
    except OSError:
        return None, None
    if not txt:
        return None, None
    return txt, age


def _format_handover_age(age_seconds: float) -> str:
    hours = int(age_seconds // 3600)
    return "1時間未満前" if hours < 1 else f"約{hours}時間前"


def format_takeover_summary(
    main_repo: Path,
    retired: dict[str, str],
    unfinished_tasks: dict[str, Any],
    cfg: Optional[dict[str, Any]] = None,
) -> str:
    """Short factual live-state snapshot injected when a new concierge declares `urc`."""
    effective_cfg = cfg if cfg is not None else layout.load_config(main_repo)
    lines: list[str] = []
    if layout.autonomy_mode(effective_cfg) == "auto":
        lines.append("- 自律モード（`factory.json`）：`autonomy: auto`（初回ゴール合意後はソフトゲート自動通過、ハードゲートは常に停止）")
    if not (effective_cfg.get("checks") or []):
        lines.append(f"- 自動チェック（`factory.json`）：未設定（テスト基盤が整ったら `{layout.GIT_BIN} config set --add-check <cmd>` で登録する）")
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
    out = "## 実状態スナップショット（自動取得）\n" + "\n".join(lines)

    handover_text, age = load_or_expire_handover(main_repo)
    if handover_text and age is not None:
        age_label = _format_handover_age(age)
        out += (
            f"\n\n## 前窓口の一時引き継ぎメモ（`.factory/{layout.HANDOVER_FILE}`・{age_label}に更新・72時間で自動削除）\n"
            "- あくまで直近の整理を再調査せずに把握するための参考メモであり、実行予定や優先リストではない。\n"
            "- この中から選んで着手する前提も、優先的に取り組む義務もない。何を進めるかは常にユーザーのその場の指示を最優先し、ここにない依頼や割り込みをそのまま進めること。\n"
            "- ここに載っている項目を途中でやめる・廃棄することも普通にあり得る。残っている項目を未消化の宿題扱いせず、ユーザーから求められていないのに蒸し返したり、押し付けたり、ここへ話題を固定したりしないこと。\n"
            "- 正本は GitHub Issue・`decisions/`・ユーザーの指示であり、食い違いがあれば一次情報を優先すること。\n\n"
            + handover_text
        )
    return out
