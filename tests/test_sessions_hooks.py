#!/usr/bin/env python3
"""Session declaration, takeover, stop gate, context guard, and hook integration tests."""

from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    CONCIERGE,
    GIT_AGENT,
    ROOT,
    SIDE,
    WORKER,
    FactoryTestCase,
    _declare,
    _fgit,
    _hook,
)

from factory import agents, launch, sessions


class TestSessionsAndHooks(FactoryTestCase):
    def test_stop_gate_and_context_guard(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-2", "--title", "Gates"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)

        # Stop gate rejects failing test using checks from tasks.json / factory.json (no role.json needed)
        (wt / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.assertEqual(_hook("Stop", {"cwd": str(wt), "session_id": WORKER, "executionNum": 0})["decision"], "continue")
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        self.assertEqual(_hook("Stop", {"cwd": str(wt), "session_id": WORKER, "executionNum": 0})["decision"], "")

        # Context guard stays quiet below 600KB, fires above threshold, and suppresses repeat spam
        tp = self.base / "t.jsonl"
        tp.write_text(("x" * 1000 + "\n") * 220, encoding="utf-8")
        pre_small = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in pre_small.get("injectSteps", [])))

        tp.write_text(("x" * 2000 + "\n") * 320, encoding="utf-8")
        pre_warn = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp)})
        self.assertTrue(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in pre_warn.get("injectSteps", [])))
        pre_cooldown = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in pre_cooldown.get("injectSteps", [])))

        # Claude / Codex `UserPromptSubmit` also runs CONTEXT-GUARD for concierge when `transcript_path` grows large
        tp_cc = self.base / "cc.jsonl"
        tp_cc.write_text(("x" * 2000 + "\n") * 320, encoding="utf-8")
        cc_warn = _hook("UserPromptSubmit", {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "prompt": "status?", "transcript_path": str(tp_cc)})
        self.assertIn("CONTEXT-GUARD", cc_warn["hookSpecificOutput"]["additionalContext"])

        # Token-based measurement (AG): even if append-only transcript exceeds 1MB, low real tokens stay quiet;
        # crossing 250k warns once, dropping after `/compact` stays quiet despite growing file, crossing 400k triggers handoff.
        tp_ag = self.base / "ag-tokens.jsonl"
        pad = json.dumps({"type": "GENERIC", "content": "z" * 10000}) + "\n"
        ag_low = json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 2000, "cache_read_tokens": 80000}) + "\n"
        tp_ag.write_text(pad * 120 + ag_low, encoding="utf-8")  # > 1.2MB on disk, but only 82k real tokens
        r_low = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in r_low.get("injectSteps", [])))

        with tp_ag.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 3000, "cache_read_tokens": 260000}) + "\n")
        r_tok_warn = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        warn_msgs = [s["systemMessage"]["systemMessage"] for s in r_tok_warn.get("injectSteps", [])]
        self.assertTrue(any("263,000 tokens" in m and "Context growing" in m for m in warn_msgs))

        # Cooldown suppresses repeat warn at 270k
        with tp_ag.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 3000, "cache_read_tokens": 267000}) + "\n")
        r_tok_cd = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in r_tok_cd.get("injectSteps", [])))

        # After `/compact`, file is even larger on disk, but real tokens dropped to 45k -> quiet
        with tp_ag.open("a", encoding="utf-8") as f:
            f.write(pad * 20 + json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 2000, "cache_read_tokens": 43000}) + "\n")
        r_compacted = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        self.assertFalse(any("CONTEXT-GUARD" in s["systemMessage"]["systemMessage"] for s in r_compacted.get("injectSteps", [])))

        # Crossing 400k triggers handoff level
        with tp_ag.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 405000}) + "\n")
        r_handoff = _hook("PreInvocation", {"cwd": str(self.repo), "transcriptPath": str(tp_ag)})
        ho_msgs = [s["systemMessage"]["systemMessage"] for s in r_handoff.get("injectSteps", [])]
        self.assertTrue(any("410,000 tokens" in m and "Context threshold exceeded" in m for m in ho_msgs))
        self.assertTrue(any("Switch to a fresh concierge tab with `/urc` instead of `/compact`" in m for m in ho_msgs))
        self.assertFalse(any("Run `/compact`" in m for m in ho_msgs))

        # Claude Code (`message.usage` with trailing zero-token line) and Codex (`token_count`) token parsing
        tp_cc_tok = self.base / "cc-tokens.jsonl"
        tp_cc_tok.write_text(
            json.dumps({"message": {"usage": {"input_tokens": 1000, "cache_read_input_tokens": 255000, "cache_creation_input_tokens": 4000}}}) + "\n"
            + json.dumps({"message": {"usage": {"input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}) + "\n",
            encoding="utf-8",
        )
        r_cc_tok = _hook("UserPromptSubmit", {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "prompt": "ok", "transcript_path": str(tp_cc_tok)})
        self.assertIn("260,000 tokens", r_cc_tok["hookSpecificOutput"]["additionalContext"])

        tp_cx_tok = self.base / "cx-tokens.jsonl"
        tp_cx_tok.write_text(
            json.dumps({"payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 420000, "cached_input_tokens": 410000}}}}) + "\n",
            encoding="utf-8",
        )
        r_cx_tok = _hook("UserPromptSubmit", {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "prompt": "ok", "transcript_path": str(tp_cx_tok)})
        self.assertIn("420,000 tokens", r_cx_tok["hookSpecificOutput"]["additionalContext"])

        # Resident `git`, `worker`, and `side` sessions do NOT get CONTEXT-GUARD / `/compact` / `handoff.md` instructions
        _declare(self.repo, "urg", GIT_AGENT)
        _declare(self.repo, "urs", SIDE)
        for sid, cwd in ((GIT_AGENT, self.repo), (SIDE, self.repo), (WORKER, wt)):
            res_cc = _hook("UserPromptSubmit", {"cwd": str(cwd), "session_id": sid, "hook_event_name": "UserPromptSubmit", "prompt": "next", "transcript_path": str(tp_cc)})
            self.assertEqual(res_cc, {}, sid)
            res_agy = _hook("PreInvocation", {"cwd": str(cwd), "session_id": sid, "transcriptPath": str(tp_cc)})
            self.assertEqual(res_agy, {}, sid)

    def test_same_factory_for_every_agent_and_no_post_tool_use(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-9", "--title", "parity"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        for place in (self.repo, wt):
            agy = json.loads((place / ".agents" / "hooks.json").read_text(encoding="utf-8"))["software-factory"]
            claude_cfg = json.loads((place / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            codex = json.loads((place / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("PostToolUse", agy)
            self.assertNotIn("PostToolUse", claude_cfg["hooks"])
            self.assertNotIn("PostToolUse", codex["hooks"])
            self.assertEqual(set(agy) - {"PreInvocation"}, set(claude_cfg["hooks"]) - {"UserPromptSubmit"}, place)
            self.assertEqual(set(codex), {"hooks"})
            self.assertEqual(set(codex["hooks"]), set(claude_cfg["hooks"]), place)
            self.assertEqual(claude_cfg["enabledPlugins"], {"ponytail@ponytail": False, "i-have-adhd@i-have-adhd": False})

        # Re-wiring preserves unrelated local Claude settings
        cc_file = wt / ".claude" / "settings.local.json"
        cc_file.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}}), encoding="utf-8")
        agents.wire_hooks(wt)
        rewritten = json.loads(cc_file.read_text(encoding="utf-8"))
        self.assertEqual(rewritten["permissions"], {"allow": ["Bash(ls:*)"]})
        self.assertEqual(set(rewritten["hooks"]), {"SessionStart", "UserPromptSubmit", "PreToolUse", "Stop"})

        outside = str(self.repo / "app.py")
        agy_deny = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "write_file", "args": {"Path": outside}}})
        claude_deny = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": outside}})
        self.assertEqual(agy_deny["decision"], "deny")
        self.assertEqual(claude_deny["hookSpecificOutput"]["permissionDecision"], "deny")

        patch = lambda path: {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": f"*** Begin Patch\n*** Update File: {path}\n@@\n+x\n*** End Patch"}}
        self.assertEqual(_hook("PreToolUse", patch(outside))["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(_hook("PreToolUse", patch("app.py")), {})

        scratch = os.path.realpath(f"/tmp/claude-{os.getuid()}") + "/proj/session/scratchpad/note.md"
        for cmd_payload in (
            {"tool_name": "Write", "tool_input": {"file_path": scratch}},
            {"tool_name": "Bash", "tool_input": {"command": "cat <<'EOF' > /dev/fd/1\nhi\nEOF"}},
            {"tool_name": "Bash", "tool_input": {"command": "git check-ignore -v app.py"}},
        ):
            res = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", **cmd_payload})
            self.assertEqual(res, {}, cmd_payload)

    def test_a_session_is_what_it_declares_and_ignores_factory_role_env(self) -> None:
        edit = lambda sid, env=None: _hook("PreToolUse", {"cwd": str(self.repo), "hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Write", "tool_input": {"file_path": str(self.repo / "app.py")}}, env)
        start = lambda sid: _hook("SessionStart", {"cwd": str(self.repo), "hook_event_name": "SessionStart", "session_id": sid, "source": "startup"})

        # Undeclared session passes through even if legacy FACTORY_ROLE env var is set (C3)
        self.assertEqual(start("plain"), {})
        self.assertEqual(edit("plain", {"FACTORY_ROLE": "concierge"}), {})

        said = _declare(self.repo, "urc", "tab-1")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("窓口（concierge）", said)
        self.assertEqual(edit("tab-1")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("窓口（concierge）", start("tab-1")["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(_declare(self.repo, "続きお願い", "tab-1"), {})

        spec = "You are a dispatched worker.\n=== TASK ===\nurs\n主題：ナレッジの定義"
        side_ctx = _declare(self.repo, spec, "tab-2")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("プランナー（planner）", side_ctx)
        self.assertIn("# 伝え方（全役割共通）", side_ctx)
        self.assertEqual(_declare(self.repo, "please check the urc value in ours", "tab-3"), {})

        tp = self.base / "transcript.jsonl"
        tp.write_text(json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nurc\n</USER_REQUEST>"}) + "\n", encoding="utf-8")
        agy = _hook("PreInvocation", {"cwd": str(self.repo), "conversationId": "agy-1", "transcriptPath": str(tp)})
        self.assertIn("窓口（concierge）", agy["injectSteps"][1]["systemMessage"]["systemMessage"])

    def test_automatic_takeover_on_urc_declaration(self) -> None:
        # Prepare a resident git-operator session and an open task
        _fgit(["register-session", "--repo", str(self.repo), "--role", "git-operator", "--session-id", "old-git", "--dispatch-id", "ctx_1"])
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-OPEN", "--title", "pending"]).stdout)

        # Declaring `urc` in a new tab automatically retires previous concierge + resident git and injects live factual state (no free-text handoff.md)
        res = _declare(self.repo, "urc", "new-tab")
        ctx_text = res["hookSpecificOutput"]["additionalContext"]
        self.assertIn("実状態スナップショット（自動取得）", ctx_text)
        self.assertIn("T-OPEN「pending」", ctx_text)
        self.assertIn(t["branch"], ctx_text)
        self.assertIn(t["worktreePath"], ctx_text)
        self.assertIn(CONCIERGE, ctx_text)
        self.assertIn("old-git", ctx_text)
        self.assertNotIn("handoff.md", ctx_text)
        self.assertIn("# 窓口運用・セッション起動（`ops/concierge.md`）", ctx_text)
        self.assertIn("## 工程ブループリント（`blueprint.yaml`）", ctx_text)

        # Verify blueprint.yaml stage/role/playbook references stay consistent
        bp_text = (ROOT / "blueprint.yaml").read_text(encoding="utf-8")
        stage_names = set(re.findall(r"^    ([a-z_]+):\s*$", bp_text, re.M))
        self.assertTrue({"discuss", "breakdown", "issue", "design", "implement", "review", "bugfix", "finish", "close"} <= stage_names)
        for role_ref in re.findall(r"^      role:\s*([a-z-]+)\s*$", bp_text, re.M):
            self.assertIn(role_ref, sessions.VALID_ROLES, f"unknown role in blueprint.yaml: {role_ref}")
        avail_pbs = set(launch.available_playbooks().keys())
        for pb_ref in re.findall(r"^      playbook:\s*([a-z/-]+)\s*$", bp_text, re.M):
            self.assertIn(pb_ref, avail_pbs, f"unknown playbook in blueprint.yaml: {pb_ref}")
        for pb_ref in re.findall(r"^        - ([a-z]+/[a-z-]+)\s*$", bp_text, re.M):
            self.assertIn(pb_ref, avail_pbs, f"unknown playbook list item in blueprint.yaml: {pb_ref}")
        for st_ref in re.findall(r"(?:^      to:\s*|^        - stage:\s*)([a-z_]+)\s*$", bp_text, re.M):
            self.assertIn(st_ref, stage_names | {"end"}, f"unknown target stage in blueprint.yaml: {st_ref}")

        stored = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual({k: v["role"] for k, v in stored.items()}, {"new-tab": "concierge"})
        self.assertIsNone(json.loads(_fgit(["git-agent", "--repo", str(self.repo)]).stdout)["gitAgent"])

    def test_agent_clis_started_by_product_code_are_not_factory_sessions(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-7", "--title", "llm"]).stdout)
        wt = Path(t["worktreePath"])
        worker_env = {"ORCA_AGENT_SESSION_ID": "orca-tab-of-the-worker"}
        said = _hook("UserPromptSubmit", {"cwd": str(wt), "hook_event_name": "UserPromptSubmit", "session_id": "worker-own", "prompt": "urw"}, worker_env)
        self.assertIn("ワーカー（worker）", said["hookSpecificOutput"]["additionalContext"])
        (wt / "test_app.py").write_text("raise SystemExit(1)\n", encoding="utf-8")

        self.assertEqual(_hook("Stop", {"cwd": str(wt), "hook_event_name": "Stop", "session_id": "worker-own"}, worker_env)["decision"], "block")
        child = lambda event, **extra: _hook(event, {"cwd": str(wt), "hook_event_name": event, "session_id": "llm-call-from-a-test", **extra}, worker_env)
        self.assertEqual(child("SessionStart", source="startup"), {})
        self.assertEqual(child("UserPromptSubmit", prompt="次の記録から事実を JSON で返して"), {})
        self.assertEqual(child("Stop"), {})
        self.assertEqual(child("PreToolUse", tool_name="Write", tool_input={"file_path": str(self.repo / "app.py")}), {})

    def test_git_agent_resolves_true_orca_session_id_in_either_order(self) -> None:
        # Order 1: `urg` declares first, then concierge registers with a structworker handle
        _hook(
            "UserPromptSubmit",
            {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "session_id": "claude-git-1", "prompt": "urg"},
            {"ORCA_AGENT_SESSION_ID": "orca-git-real-1"},
        )
        sess = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(sessions.resolve_git_orca_session_id(sess, "structworker-uuid-1", "ctx_1", {"orca-git-real-1"}), "orca-git-real-1")
        sess["orca-git-real-1"]["dispatchId"] = "ctx_1"
        self.assertIsNone(sessions.resolve_git_orca_session_id(sess, "structworker-uuid-2", "ctx_2", {"orca-git-real-1"}))

        # Order 2: concierge registers first, then `urg` declares and backfills `orcaSessionId`
        ga_path = self.repo / ".factory" / "git-agent.json"
        ga_path.write_text(json.dumps({"role": "git", "dispatchId": "ctx_2", "sessionId": "structworker-uuid-2"}), encoding="utf-8")
        _hook(
            "UserPromptSubmit",
            {"cwd": str(self.repo), "hook_event_name": "UserPromptSubmit", "session_id": "claude-git-2", "prompt": "urg"},
            {"ORCA_AGENT_SESSION_ID": "orca-git-real-2"},
        )
        ga = json.loads(ga_path.read_text(encoding="utf-8"))
        self.assertEqual(ga["dispatchId"], "ctx_2")
        self.assertEqual(ga["sessionId"], "orca-git-real-2")
        self.assertEqual(ga["orcaSessionId"], "orca-git-real-2")
        self.assertEqual(ga["terminalId"], "structworker-uuid-2")

    def test_role_token_header_only_and_no_mid_session_overwrite(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-TOK", "--title", "tok"]).stdout)
        wt = Path(t["worktreePath"])

        # Discussion spec starting with mismatched token must be rejected BEFORE context injection
        bad_disc = _fgit(
            [
                "launch", "--repo", str(self.repo), "--role", "planner", "--playbook", "discussion", "--title", "設計",
                "--discussion-context", "十分な長さの事前経緯テキストです。",
                "--spec", "urw\n設計の論点", "--dry-run",
            ],
            check=False,
        )
        self.assertNotEqual(bad_disc.returncode, 0)

        # Review spec embedding worker spec (`urw`) or `- urc` bullet stays `reviewer` (read-only) and never retires concierge
        rev_spec = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "reviewer", "--task", "T-TOK", "--spec", "レビュー\n\n## 実装spec\nurw\n- urc\n確認", "--dry-run"]).stdout
        )["spec"]
        _declare(wt, rev_spec, "rev-clean")
        edit_res = _hook("PreToolUse", {"cwd": str(wt), "session_id": "rev-clean", "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": str(wt / "app.py")}})
        self.assertEqual(edit_res["hookSpecificOutput"]["permissionDecision"], "deny")

        # Already-declared concierge is NOT reclassified by pasting `urw` on a later prompt
        _declare(self.repo, "urw\nこれをワーカーに渡して", CONCIERGE)
        sess = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(sess[CONCIERGE]["role"], "concierge")
        self.assertEqual(sess["rev-clean"]["role"], "reviewer")


if __name__ == "__main__":
    unittest.main()
