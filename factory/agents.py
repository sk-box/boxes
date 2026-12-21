"""Vendor-specific hook protocols, wiring, and Codex trust registration.

Hides:
- Antigravity vs Claude Code / Codex hook input and output JSON schemas
- Hook event names and timeouts for each vendor
- Wiring file formats (`.agents/hooks.json`, `.claude/settings.local.json`, `.codex/hooks.json`)
- Codex app-server JSON-RPC trust registration
- Reading initial prompts from Antigravity transcripts
- Per-agent scratch directories
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from factory import layout

# event -> (timeout seconds, fires once per tool call)
# Note: PostToolUse is intentionally omitted (checks are unified in Stop & finish).
FACTORY_HOOK_EVENTS: dict[str, tuple[int, bool]] = {
    "SessionStart": (10, False),
    "PreToolUse": (15, True),
    "PreInvocation": (10, False),
    "UserPromptSubmit": (10, False),
    "Stop": (120, False),
}
AGY_HOOK_EVENTS = [e for e in FACTORY_HOOK_EVENTS if e != "UserPromptSubmit"]
CLAUDE_HOOK_EVENTS = [e for e in FACTORY_HOOK_EVENTS if e != "PreInvocation"]

# Claude-only behavior plugins switched off inside factory repos so every agent behaves consistently.
CLAUDE_PLUGINS_OFF = ("ponytail@ponytail", "i-have-adhd@i-have-adhd")

PATH_ARG_KEYS = ("Path", "path", "TargetFile", "file_path", "filePath", "AbsolutePath")


@dataclass(frozen=True)
class Event:
    vendor: str  # "antigravity" | "claude" (Codex uses Claude's hook protocol)
    kind: str  # "SessionStart" | "PreToolUse" | "PreInvocation" | "UserPromptSubmit" | "Stop" | ""
    cwd: str = ""
    workspace_paths: tuple[str, ...] = ()
    own_session_ids: tuple[str, ...] = ()
    tool_name: str = ""
    tool_args: dict[str, Any] = field(default_factory=dict)
    prompt: str = ""
    transcript_path: str = ""
    artifact_dir: str = ""
    stop_attempt: int = 0
    stop_hook_active: bool = False
    last_assistant_message: str = ""
    termination_reason: str = ""
    continuation_active: bool = False

    @property
    def probe_path(self) -> str:
        for p in (self.cwd, *self.workspace_paths):
            if p:
                return p
        return ""

    @property
    def target_paths(self) -> list[str]:
        return [
            str(self.tool_args[k]).strip()
            for k in PATH_ARG_KEYS
            if isinstance(self.tool_args.get(k), str) and self.tool_args[k].strip()
        ]

    @property
    def shell_command(self) -> str:
        cmd = self.tool_args.get("CommandLine") or self.tool_args.get("command") or ""
        return cmd if isinstance(cmd, str) else ""


@dataclass(frozen=True)
class Verdict:
    allow: bool
    reason: str = ""
    code: str = ""


@dataclass(frozen=True)
class StopDecision:
    continue_work: bool
    reason: str = ""


@dataclass(frozen=True)
class Inject:
    messages: tuple[str, ...] = ()


def parse_event(raw: dict[str, Any], event_override: Optional[str] = None) -> Event:
    """Parse Antigravity or Claude/Codex hook payload into a neutral Event."""
    is_claude = "tool_name" in raw or "hook_event_name" in raw
    vendor = "claude" if is_claude else "antigravity"

    kind = event_override or str(raw.get("hookEventName") or raw.get("hook_event_name") or "")
    cwd = str(raw.get("cwd") or "")
    ws_raw = raw.get("workspacePaths") or []
    workspace_paths = tuple(str(p) for p in ws_raw if p)

    own_ids = tuple(
        i
        for i in (str(raw.get("conversationId") or "").strip(), str(raw.get("session_id") or "").strip())
        if i
    )

    if "toolCall" in raw and isinstance(raw["toolCall"], dict):
        tool_name = str(raw["toolCall"].get("name") or "").lower()
        tool_args = raw["toolCall"].get("args") or {}
    elif "tool_name" in raw:
        tool_name = str(raw.get("tool_name") or "").lower()
        tool_args = raw.get("tool_input") or {}
    else:
        tool_name = ""
        tool_args = {}

    if not isinstance(tool_args, dict):
        tool_args = {}

    prompt = str(raw.get("prompt") or "")
    transcript_path = str(raw.get("transcriptPath") or raw.get("transcript_path") or "")
    artifact_dir = str(raw.get("artifactDirectoryPath") or "")
    stop_hook_active = bool(raw.get("stop_hook_active"))
    last_assistant_message = str(raw.get("last_assistant_message") or raw.get("lastAssistantMessage") or "")
    termination_reason = str(raw.get("terminationReason") or raw.get("termination_reason") or "")
    continuation_active = bool(raw.get("continuationActive") or raw.get("continuation_active"))
    try:
        stop_attempt = int(raw.get("executionNum") or 0)
    except (TypeError, ValueError):
        stop_attempt = 0

    return Event(
        vendor=vendor,
        kind=kind,
        cwd=cwd,
        workspace_paths=workspace_paths,
        own_session_ids=own_ids,
        tool_name=tool_name,
        tool_args=tool_args,
        prompt=prompt,
        transcript_path=transcript_path,
        artifact_dir=artifact_dir,
        stop_attempt=stop_attempt,
        stop_hook_active=stop_hook_active,
        last_assistant_message=last_assistant_message,
        termination_reason=termination_reason,
        continuation_active=continuation_active,
    )


def render_passthrough(event: Event) -> dict[str, Any]:
    if event.vendor == "claude":
        return {}
    if event.kind == "PreToolUse":
        return {"decision": "allow"}
    if event.kind == "Stop":
        return {"decision": ""}
    return {}


def render_response(event: Event, result: Verdict | StopDecision | Inject | None) -> dict[str, Any]:
    """Translate a neutral hook decision into the calling vendor's expected JSON shape."""
    if result is None:
        return render_passthrough(event)

    if isinstance(result, Verdict):
        if event.vendor == "claude":
            if not result.allow:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": result.reason or "Blocked by software-factory hook",
                    }
                }
            return {}
        return {"decision": "allow"} if result.allow else {"decision": "deny", "reason": result.reason}

    if isinstance(result, StopDecision):
        if event.vendor == "claude":
            return {"decision": "block", "reason": result.reason or "Checks failed"} if result.continue_work else {}
        return {"decision": "continue", "reason": result.reason} if result.continue_work else {"decision": ""}

    if isinstance(result, Inject):
        msgs = [m for m in result.messages if m]
        if not msgs:
            return {}
        if event.vendor == "claude":
            return {
                "hookSpecificOutput": {
                    "hookEventName": event.kind,
                    "additionalContext": "\n\n---\n\n".join(msgs),
                }
            }
        return {"injectSteps": [{"systemMessage": {"systemMessage": m}} for m in msgs]}

    return {}


def first_prompts(event: Event) -> str:
    """Prompt text to scan for a role token: Claude/Codex pass it; Antigravity keeps it in the transcript."""
    if event.prompt:
        return event.prompt
    tp = event.transcript_path
    full = tp.replace("transcript.jsonl", "transcript_full.jsonl") if tp else ""
    for path in (full, tp):
        if path and os.path.isfile(path):
            out: list[str] = []
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if '"USER_INPUT"' in line:
                            try:
                                out.append(str(json.loads(line).get("content") or ""))
                            except json.JSONDecodeError:
                                pass
            except OSError:
                pass
            return "\n".join(out)
    return ""


def _extract_transcript_assistant_text(obj: Any) -> Optional[str]:
    """Extract assistant response text from a single JSONL transcript record (AG / Claude / Codex)."""
    if not isinstance(obj, dict):
        return None

    # Antigravity: PLANNER_RESPONSE carries `content`
    if obj.get("type") == "PLANNER_RESPONSE":
        content = obj.get("content")
        if isinstance(content, str) and content.strip():
            return content
        return None

    # Claude Code: assistant record with `message.content`
    msg = obj.get("message")
    if isinstance(msg, dict) and (obj.get("type") == "assistant" or msg.get("role") == "assistant"):
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            chunks = [
                str(b.get("text") or "")
                for b in content
                if isinstance(b, dict) and b.get("type") in ("text", "output_text") and b.get("text")
            ]
            joined = "\n".join(chunks).strip()
            if joined:
                return joined
        return None

    # Codex: response_item assistant message or event_msg agent_message
    payload = obj.get("payload")
    if isinstance(payload, dict):
        if obj.get("type") == "response_item" and payload.get("role") == "assistant":
            content = payload.get("content")
            if isinstance(content, str) and content.strip():
                return content
            if isinstance(content, list):
                chunks = [
                    str(b.get("text") or "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") in ("output_text", "text") and b.get("text")
                ]
                joined = "\n".join(chunks).strip()
                if joined:
                    return joined
        elif obj.get("type") == "event_msg" and payload.get("type") == "agent_message":
            message = payload.get("message")
            if isinstance(message, str) and message.strip():
                return message

    return None


def _is_transcript_user_turn(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("type") == "USER_INPUT":
        return True
    if obj.get("type") == "user":
        msg = obj.get("message")
        # Ignore Claude tool_result user records; only stop at a real user turn boundary
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in msg["content"]):
                return False
        return True
    payload = obj.get("payload")
    if isinstance(payload, dict):
        if obj.get("type") == "response_item" and payload.get("role") == "user":
            return True
        if obj.get("type") == "event_msg" and payload.get("type") == "user_message":
            return True
    return False


def last_assistant_text(event: Event) -> str:
    """Return the current turn's final assistant text from Stop payload or transcript tail."""
    if event.last_assistant_message.strip():
        return event.last_assistant_message

    tp = event.transcript_path
    if not tp:
        return ""
    full = tp.replace("transcript.jsonl", "transcript_full.jsonl") if "transcript.jsonl" in tp else ""
    tail_bytes = 1_048_576
    for path in (full, tp):
        if not path or not os.path.isfile(path):
            continue
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as f:
                if size > tail_bytes:
                    f.seek(size - tail_bytes)
                    f.readline()
                chunk = f.read().decode("utf-8", errors="ignore")
        except OSError:
            continue

        for ln in reversed(chunk.splitlines()):
            ln = ln.strip()
            if not ln or not ln.startswith("{"):
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if _is_transcript_user_turn(obj):
                return ""
            text = _extract_transcript_assistant_text(obj)
            if text:
                return text
        return ""
    return ""


def agent_scratch_dirs(event: Event, main_repo: Optional[Path] = None) -> list[str]:
    """Each agent's own scratch area, its own Orca chat-scratch (non-visual files), and `/tmp/factory/<repo>`."""
    dirs: list[str] = []
    if event.artifact_dir:
        dirs.append(os.path.realpath(event.artifact_dir))
    env_chat_scratch = os.environ.get("ORCA_CHAT_SCRATCH_DIR", "").strip()
    if env_chat_scratch:
        dirs.append(os.path.realpath(os.path.expanduser(env_chat_scratch)))
    chat_scratch_root = os.path.realpath(os.path.expanduser("~/Library/Application Support/orca/chat-scratch"))
    for ws in event.workspace_paths:
        ws_real = os.path.realpath(os.path.expanduser(ws))
        if ws_real != chat_scratch_root and layout.is_within(ws_real, chat_scratch_root):
            dirs.append(ws_real)
    if hasattr(os, "getuid"):
        dirs.append(os.path.realpath(f"/tmp/claude-{os.getuid()}"))
    tdir = layout.tmp_dir(main_repo)
    if tdir:
        dirs.append(str(tdir))
    return list(dict.fromkeys(dirs))


def _hook_cmd(event_name: str) -> dict[str, Any]:
    return {"type": "command", "command": f"{layout.HOOK_BIN} {event_name}", "timeout": FACTORY_HOOK_EVENTS[event_name][0]}


def wire_hooks(target_dir: Path) -> None:
    """Wire the factory hook for Antigravity, Claude Code, and Codex in `target_dir`."""
    agy_path = target_dir / ".agents" / "hooks.json"
    agy = layout.load_dict(agy_path)
    agy["software-factory"] = {
        e: ([{"matcher": "*", "hooks": [_hook_cmd(e)]}] if per_tool else [_hook_cmd(e)])
        for e, (_, per_tool) in FACTORY_HOOK_EVENTS.items()
        if e in AGY_HOOK_EVENTS
    }
    layout.save_json(agy_path, agy)

    claude_path = target_dir / ".claude" / "settings.local.json"
    claude = layout.load_dict(claude_path)
    if not isinstance(claude.get("hooks"), dict):
        claude["hooks"] = {}
    claude["hooks"].pop("PostToolUse", None)
    claude["hooks"].update(
        {
            e: [{"matcher": "*", "hooks": [_hook_cmd(e)]}] if FACTORY_HOOK_EVENTS[e][1] else [{"hooks": [_hook_cmd(e)]}]
            for e in CLAUDE_HOOK_EVENTS
        }
    )
    if not isinstance(claude.get("enabledPlugins"), dict):
        claude["enabledPlugins"] = {}
    claude["enabledPlugins"].update({p: False for p in CLAUDE_PLUGINS_OFF})
    layout.save_json(claude_path, claude)

    codex_path = target_dir / ".codex" / "hooks.json"
    codex = {k: v for k, v in layout.load_dict(codex_path).items() if k in ("description", "hooks")}
    if not isinstance(codex.get("hooks"), dict):
        codex["hooks"] = {}
    codex["hooks"].pop("PostToolUse", None)
    codex["hooks"].update({e: [{"hooks": [_hook_cmd(e)]}] for e in CLAUDE_HOOK_EVENTS})
    layout.save_json(codex_path, codex)


def _codex_rpc(calls: list[tuple[str, dict[str, Any]]], timeout: float = 40.0) -> list[dict[str, Any]]:
    proc = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    lines: list[str] = []
    threading.Thread(target=lambda: lines.extend(proc.stdout), daemon=True).start()  # type: ignore[arg-type]

    def send(msg: dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]

    def wait(rid: int) -> dict[str, Any]:
        end, seen = time.time() + timeout, 0
        while time.time() < end:
            for line in lines[seen:]:
                seen += 1
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == rid:
                    return msg
            time.sleep(0.1)
        raise TimeoutError(f"codex app-server did not answer request {rid}")

    try:
        send({"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "software-factory", "title": "software-factory", "version": "1"}}})
        wait(0)
        send({"method": "initialized"})
        out = []
        for i, (method, params) in enumerate(calls, start=1):
            send({"id": i, "method": method, "params": params})
            out.append(wait(i))
        return out
    finally:
        proc.terminate()


def trust_codex_hooks(repo: Path) -> str:
    """Best-effort registration so Codex trusts this repo and the factory hooks in it."""
    if os.environ.get("FACTORY_CODEX_TRUST") == "0" or not shutil.which("codex"):
        return "skipped"
    try:
        _codex_rpc([("config/batchWrite", {"edits": [{"keyPath": "projects", "value": {str(repo): {"trust_level": "trusted"}}, "mergeStrategy": "upsert"}], "reloadUserConfig": True})])
        listed = _codex_rpc([("hooks/list", {"cwds": [str(repo)]})])[0]
        ours = [
            h
            for entry in listed.get("result", {}).get("data", [])
            for h in entry.get("hooks", [])
            if str(h.get("command", "")).startswith(str(layout.HOOK_BIN)) and h.get("sourcePath") == str(repo / ".codex" / "hooks.json")
        ]
        pending = {h["key"]: {"trusted_hash": h["currentHash"]} for h in ours if h.get("trustStatus") != "trusted"}
        if pending:
            _codex_rpc([("config/batchWrite", {"edits": [{"keyPath": "hooks.state", "value": pending, "mergeStrategy": "upsert"}], "reloadUserConfig": True})])
        return f"trusted {len(ours)} hooks" if ours else "no factory hooks found by codex"
    except Exception as exc:
        return f"failed: {exc}"
