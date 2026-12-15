#!/usr/bin/env python3
"""Executable specifications for session declarations, concierge takeover, stop gate, and context guard."""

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
    ROOT,
    clean_factory_env,
    cleanup_factory_tmp,
    declare_role,
    dispatch_hook,
    init_factory_repo,
    make_temp_repo_root,
)

from factory import launch, sessions, tasks


class _IsolatedFactoryRepoTestCase(unittest.TestCase):
    """Provides a fresh factory repository per test method for stateful session and guard tests."""

    def setUp(self) -> None:
        self._tmp, self.base, repo_path = make_temp_repo_root()
        self.repo = init_factory_repo(repo_path)

    def tearDown(self) -> None:
        cleanup_factory_tmp(self.repo)
        self._tmp.cleanup()


class SessionDeclarationTests(_IsolatedFactoryRepoTestCase):
    """A session's role comes strictly from its own initial declaration token, never from env or child inheritance."""

    def test_undeclared_session_passes_through_and_ignores_legacy_factory_role_env(self) -> None:
        start_res = dispatch_hook(
            "SessionStart",
            {"cwd": str(self.repo), "hook_event_name": "SessionStart", "session_id": "plain", "source": "startup"},
        )
        write_res = dispatch_hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "hook_event_name": "PreToolUse",
                "session_id": "plain",
                "tool_name": "Write",
                "tool_input": {"file_path": str(self.repo / "app.py")},
            },
            env_extra={"FACTORY_ROLE": "concierge"},
        )

        self.assertEqual(start_res, {})
        self.assertEqual(write_res, {})

    def test_urc_declaration_registers_concierge_enforces_policy_and_keeps_followups_quiet(self) -> None:
        decl = declare_role(self.repo, "urc", "tab-1")
        self.assertIn("窓口（concierge）", decl["hookSpecificOutput"]["additionalContext"])

        write_res = dispatch_hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "hook_event_name": "PreToolUse",
                "session_id": "tab-1",
                "tool_name": "Write",
                "tool_input": {"file_path": str(self.repo / "app.py")},
            },
        )
        self.assertEqual(write_res["hookSpecificOutput"]["permissionDecision"], "deny")

        start_res = dispatch_hook(
            "SessionStart",
            {"cwd": str(self.repo), "hook_event_name": "SessionStart", "session_id": "tab-1", "source": "startup"},
        )
        self.assertIn("窓口（concierge）", start_res["hookSpecificOutput"]["additionalContext"])

        followup = declare_role(self.repo, "続きお願い", "tab-1")
        self.assertEqual(followup, {})

    def test_dispatched_task_preamble_and_designer_token_inject_role_and_reply_guides(self) -> None:
        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-DECL", title="Decl")
        wt = Path(t["worktreePath"])

        spec_prompt = "You are a dispatched worker.\n=== TASK ===\nurs\n主題：ナレッジの定義"
        planner_ctx = declare_role(self.repo, spec_prompt, "tab-planner")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("プランナー（planner）", planner_ctx)
        self.assertIn("# 伝え方（全役割共通）", planner_ctx)

        designer_ctx = declare_role(wt, "urd", "tab-designer")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("# デザイナー（designer）", designer_ctx)
        self.assertIn("# 伝え方（全役割共通）", designer_ctx)

    def test_mid_sentence_token_does_not_declare_role_and_antigravity_parses_user_request_transcript(self) -> None:
        self.assertEqual(declare_role(self.repo, "please check the urc value in ours", "tab-plain"), {})

        transcript = self.base / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nurc\n</USER_REQUEST>"}) + "\n",
            encoding="utf-8",
        )
        agy_res = dispatch_hook(
            "PreInvocation",
            {"cwd": str(self.repo), "conversationId": "agy-1", "transcriptPath": str(transcript)},
        )
        self.assertIn("窓口（concierge）", agy_res["injectSteps"][1]["systemMessage"]["systemMessage"])

    def test_embedded_tokens_in_body_and_later_prompts_never_hijack_or_overwrite_role(self) -> None:
        declare_role(self.repo, "urc", "concierge-tab")
        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-TOK", title="Token Safety")
            rev_info = launch.launch_session(
                self.repo,
                role="reviewer",
                task_id="T-TOK",
                spec_text="レビュー\n\n## 実装spec\nurw\n- urc\n確認",
                dry_run=True,
            )
        wt = Path(t["worktreePath"])

        declare_role(wt, rev_info["spec"], "rev-clean")
        edit_res = dispatch_hook(
            "PreToolUse",
            {
                "cwd": str(wt),
                "session_id": "rev-clean",
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(wt / "app.py")},
            },
        )
        self.assertEqual(edit_res["hookSpecificOutput"]["permissionDecision"], "deny")

        # Already-declared concierge pasting `urw` on a later turn stays `concierge`
        declare_role(self.repo, "urw\nこれをワーカーに渡して", "concierge-tab")
        stored = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["concierge-tab"]["role"], "concierge")
        self.assertEqual(stored["rev-clean"]["role"], "reviewer")

    def test_child_agent_cli_spawned_by_product_code_does_not_inherit_parent_worker_role(self) -> None:
        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-CHILD", title="Child LLM")
        wt = Path(t["worktreePath"])
        worker_env = {"ORCA_AGENT_SESSION_ID": "orca-tab-of-the-worker"}

        decl = declare_role(wt, "urw", "worker-own", env_extra=worker_env)
        self.assertIn("ワーカー（worker）", decl["hookSpecificOutput"]["additionalContext"])
        (wt / "test_app.py").write_text("raise SystemExit(1)\n", encoding="utf-8")

        parent_stop = dispatch_hook(
            "Stop",
            {"cwd": str(wt), "hook_event_name": "Stop", "session_id": "worker-own"},
            env_extra=worker_env,
        )
        self.assertEqual(parent_stop["decision"], "block")

        child_events = [
            ("SessionStart", {"source": "startup"}),
            ("UserPromptSubmit", {"prompt": "次の記録から事実を JSON で返して"}),
            ("Stop", {}),
            ("PreToolUse", {"tool_name": "Write", "tool_input": {"file_path": str(self.repo / "app.py")}}),
        ]
        for event_name, extra in child_events:
            with self.subTest(event=event_name):
                res = dispatch_hook(
                    event_name,
                    {"cwd": str(wt), "hook_event_name": event_name, "session_id": "llm-call-from-a-test", **extra},
                    env_extra=worker_env,
                )
                self.assertEqual(res, {})


class ConciergeTakeoverAndBlueprintTests(_IsolatedFactoryRepoTestCase):
    """Declaring `urc` retires prior concierge/git sessions and injects live factual state and blueprint."""

    def test_urc_declaration_retires_prior_concierge_and_git_operator_and_injects_live_snapshot(self) -> None:
        declare_role(self.repo, "urc", "old-concierge")
        with clean_factory_env():
            sessions.register_session(self.repo, role="git-operator", session_id="old-git", dispatch_id="ctx_1")
            t = tasks.start_task(self.repo, task_id="T-OPEN", title="pending")

        res = declare_role(self.repo, "urc", "new-tab")
        ctx_text = res["hookSpecificOutput"]["additionalContext"]

        self.assertIn("実状態スナップショット（自動取得）", ctx_text)
        self.assertIn("T-OPEN「pending」", ctx_text)
        self.assertIn(t["branch"], ctx_text)
        self.assertIn(t["worktreePath"], ctx_text)
        self.assertIn("old-concierge", ctx_text)
        self.assertIn("old-git", ctx_text)
        self.assertNotIn("handoff.md", ctx_text)
        self.assertIn("# 窓口運用・セッション起動（`ops/concierge.md`）", ctx_text)
        self.assertIn("## 工程ブループリント（`blueprint.yaml`）", ctx_text)

        stored = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual({k: v["role"] for k, v in stored.items()}, {"new-tab": "concierge"})
        with clean_factory_env():
            self.assertIsNone(sessions.git_agent_info(self.repo)["gitAgent"])

    def test_urt_declaration_injects_task_lead_guide_and_urc_preserves_task_lead_and_ephemeral_git(self) -> None:
        declare_role(self.repo, "urc", "old-concierge")
        lead_ctx = declare_role(self.repo, "urt", "lead-1")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("# タスクリード（task-lead）", lead_ctx)
        self.assertIn("## 工程ブループリント（`blueprint.yaml`）", lead_ctx)
        self.assertIn("# 伝え方（全役割共通）", lead_ctx)

        with clean_factory_env():
            sessions.register_session(self.repo, role="git-operator", session_id="res-git-1", dispatch_id="ctx_res_1")
            sessions.register_session(self.repo, role="git-operator", session_id="res-git-2", dispatch_id="ctx_res_2")
            sessions.register_session(
                self.repo, role="git-operator", session_id="eph-git-1", dispatch_id="ctx_eph_1", ephemeral=True
            )

        # Registering a new resident git-operator prunes the superseded resident row
        before_urc = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertNotIn("res-git-1", before_urc)
        self.assertIn("res-git-2", before_urc)
        self.assertIn("eph-git-1", before_urc)

        # Taking over with `urc` retires old concierge and resident git-operator, but preserves task-lead and ephemeral git-operator
        declare_role(self.repo, "urc", "new-concierge")
        after_urc = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(
            {k: v["role"] for k, v in after_urc.items()},
            {"new-concierge": "concierge", "lead-1": "task-lead", "eph-git-1": "git-operator"},
        )

    def test_dispatched_oneshot_git_operator_marks_ephemeral_on_first_turn_before_registration(self) -> None:
        oneshot_prompt = (
            "You are a dispatched worker.\n=== TASK ===\n"
            'urg\n<playbook name="ops/git-ops">\n# Git / GitHub\n</playbook>\n\n'
            "worktree を作成して結果を返す"
        )
        resident_prompt = (
            "You are a dispatched worker.\n=== TASK ===\n"
            'urg\n<playbook name="ops/git-ops">\n# Git / GitHub\n</playbook>\n'
        )
        self.assertTrue(sessions.is_ephemeral_git_prompt(oneshot_prompt))
        self.assertFalse(sessions.is_ephemeral_git_prompt(resident_prompt))

        declare_role(
            self.repo,
            oneshot_prompt,
            "oneshot-own",
            env_extra={"ORCA_AGENT_SESSION_ID": "orca-oneshot-tab"},
        )
        stored = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertTrue(stored["oneshot-own"]["ephemeral"])
        self.assertTrue(stored["orca-oneshot-tab"]["ephemeral"])
        self.assertFalse((self.repo / ".factory" / "git-agent.json").exists())

    def test_urc_declaration_removes_stale_git_agent_file_even_when_sessions_json_is_empty(self) -> None:
        ga_path = self.repo / ".factory" / "git-agent.json"
        ga_path.parent.mkdir(parents=True, exist_ok=True)
        ga_path.write_text(json.dumps({"role": "git-operator", "dispatchId": "stale-1"}) + "\n", encoding="utf-8")
        (self.repo / ".factory" / "sessions.json").write_text("{}\n", encoding="utf-8")

        declare_role(self.repo, "urc", "fresh-concierge")

        self.assertFalse(ga_path.exists())

    def test_session_start_composes_role_reply_and_project_rule_with_custom_work_dir(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["workDir"] = "notes/work"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        (self.repo / ".factory").mkdir(parents=True, exist_ok=True)
        (self.repo / ".factory" / "project-rule.md").write_text("TEAM GUIDE", encoding="utf-8")
        declare_role(self.repo, "urc", "concierge-tab")

        res = dispatch_hook("SessionStart", {"cwd": str(self.repo), "session_id": "concierge-tab"})
        guide = res["injectSteps"][0]["systemMessage"]["systemMessage"]

        self.assertIn("TEAM GUIDE", guide)
        self.assertLess(guide.index("# 窓口（concierge）"), guide.index("# 伝え方（全役割共通）"))
        self.assertLess(guide.index("# 伝え方（全役割共通）"), guide.index("TEAM GUIDE"))
        self.assertIn(os.path.realpath(self.repo / "notes" / "work"), guide)
        self.assertIn(f"/tmp/factory/{self.repo.name}", guide)

    def test_blueprint_yaml_stage_role_playbook_and_transition_references_are_consistent(self) -> None:
        bp_text = (ROOT / "blueprint.yaml").read_text(encoding="utf-8")
        stage_names = set(re.findall(r"^    ([a-z_]+):\s*$", bp_text, re.M))
        expected_stages = {"discuss", "breakdown", "issue", "design", "implement", "review", "bugfix", "finish", "close"}
        self.assertTrue(expected_stages <= stage_names)

        for role_ref in re.findall(r"^      role:\s*([a-z-]+)\s*$", bp_text, re.M):
            with self.subTest(role=role_ref):
                self.assertIn(role_ref, sessions.VALID_ROLES)

        avail_pbs = set(launch.available_playbooks().keys())
        for pb_ref in re.findall(r"^      playbook:\s*([a-z/-]+)\s*$", bp_text, re.M):
            with self.subTest(playbook=pb_ref):
                self.assertIn(pb_ref, avail_pbs)
        for pb_ref in re.findall(r"^        - ([a-z]+/[a-z-]+)\s*$", bp_text, re.M):
            with self.subTest(playbook_item=pb_ref):
                self.assertIn(pb_ref, avail_pbs)

        for target_stage in re.findall(r"(?:^      to:\s*|^        - stage:\s*)([a-z_]+)\s*$", bp_text, re.M):
            with self.subTest(transition=target_stage):
                self.assertIn(target_stage, stage_names | {"end"})


class ResidentGitSessionResolutionTests(_IsolatedFactoryRepoTestCase):
    """Resident `git-operator` resolves its true `orcaSessionId` regardless of declaration vs registration order."""

    def test_preregistered_git_operator_is_recognized_via_orca_session_id_before_urg_declaration(self) -> None:
        declare_role(self.repo, "urc", "concierge-tab")
        with clean_factory_env():
            sessions.register_session(self.repo, role="git-operator", session_id="orca-git-sess-1", dispatch_id="ctx_git_1")

        concierge_res = dispatch_hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "session_id": "concierge-tab",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "gh issue create --title test"}},
            },
        )
        git_res = dispatch_hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "session_id": "git-own-id",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "gh issue create --title test"}},
            },
            env_extra={"ORCA_AGENT_SESSION_ID": "orca-git-sess-1"},
        )

        self.assertEqual(concierge_res["decision"], "deny")
        self.assertEqual(git_res["decision"], "allow")

    def test_urg_declared_before_registration_resolves_unclaimed_orca_session_id(self) -> None:
        declare_role(self.repo, "urg", "claude-git-1", env_extra={"ORCA_AGENT_SESSION_ID": "orca-git-real-1"})
        sess = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))

        resolved = sessions.resolve_git_orca_session_id(sess, "structworker-uuid-1", "ctx_1", {"orca-git-real-1"})
        self.assertEqual(resolved, "orca-git-real-1")

        sess["orca-git-real-1"]["dispatchId"] = "ctx_1"
        claimed_by_other = sessions.resolve_git_orca_session_id(sess, "structworker-uuid-2", "ctx_2", {"orca-git-real-1"})
        self.assertIsNone(claimed_by_other)

    def test_urg_declared_after_registration_backfills_orca_session_id_and_preserves_terminal_id(self) -> None:
        ga_path = self.repo / ".factory" / "git-agent.json"
        ga_path.parent.mkdir(parents=True, exist_ok=True)
        ga_path.write_text(
            json.dumps({"role": "git", "dispatchId": "ctx_2", "sessionId": "structworker-uuid-2"}),
            encoding="utf-8",
        )

        declare_role(self.repo, "urg", "claude-git-2", env_extra={"ORCA_AGENT_SESSION_ID": "orca-git-real-2"})

        ga = json.loads(ga_path.read_text(encoding="utf-8"))
        self.assertEqual(ga["dispatchId"], "ctx_2")
        self.assertEqual(ga["sessionId"], "orca-git-real-2")
        self.assertEqual(ga["orcaSessionId"], "orca-git-real-2")
        self.assertEqual(ga["terminalId"], "structworker-uuid-2")

    def test_antigravity_preregistered_git_session_declares_on_first_pre_invocation_and_backfills(self) -> None:
        ga_path = self.repo / ".factory" / "git-agent.json"
        ga_path.parent.mkdir(parents=True, exist_ok=True)
        ga_path.write_text(
            json.dumps({"role": "git-operator", "dispatchId": "disp-ag-1", "sessionId": "structworker_1"}),
            encoding="utf-8",
        )
        transcript = self.base / "git_t.jsonl"
        transcript.write_text(json.dumps({"type": "USER_INPUT", "content": "urg\n待機"}) + "\n", encoding="utf-8")

        res = dispatch_hook(
            "PreInvocation",
            {"cwd": str(self.repo), "conversationId": "agy-git-1", "transcriptPath": str(transcript)},
            env_extra={"ORCA_AGENT_SESSION_ID": "orca-git-live"},
        )

        self.assertTrue(res.get("injectSteps"))
        ga = json.loads(ga_path.read_text(encoding="utf-8"))
        self.assertEqual(ga["orcaSessionId"], "orca-git-live")


class StopGateTests(_IsolatedFactoryRepoTestCase):
    """Worker Stop Gate verifies lightweight checks and defers heavy `preMergeChecks` to `finish`."""

    def test_worker_stop_gate_blocks_when_checks_fail_and_allows_when_checks_pass(self) -> None:
        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-STOP", title="Stop Gate")
        wt = Path(t["worktreePath"])
        declare_role(wt, "urw", "worker-tab")

        (wt / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        fail_res = dispatch_hook("Stop", {"cwd": str(wt), "session_id": "worker-tab", "executionNum": 0})
        self.assertEqual(fail_res["decision"], "continue")

        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        pass_res = dispatch_hook("Stop", {"cwd": str(wt), "session_id": "worker-tab", "executionNum": 0})
        self.assertEqual(pass_res["decision"], "")

    def test_worker_stop_gate_ignores_pre_merge_checks(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["preMergeChecks"] = ["python3 -c 'import pathlib, sys; sys.exit(0 if pathlib.Path(\"ready.flag\").exists() else 1)'"]
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-PM", title="PreMerge")
        wt = Path(t["worktreePath"])
        declare_role(wt, "urw", "worker-tab")
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n# updated\n", encoding="utf-8")

        stop_res = dispatch_hook("Stop", {"cwd": str(wt), "session_id": "worker-tab", "executionNum": 0})
        self.assertEqual(stop_res["decision"], "")


class ContextGuardTests(_IsolatedFactoryRepoTestCase):
    """Context Guard monitors concierge context size by actual tokens (falling back to bytes) with cooldown."""

    def setUp(self) -> None:
        super().setUp()
        declare_role(self.repo, "urc", "concierge-tab")

    def _inject_messages(self, agy_response: dict) -> list[str]:
        return [s["systemMessage"]["systemMessage"] for s in agy_response.get("injectSteps", [])]

    def test_byte_fallback_warns_above_threshold_with_cooldown_across_antigravity_and_claude(self) -> None:
        tp = self.base / "bytes.jsonl"
        tp.write_text(("x" * 1000 + "\n") * 220, encoding="utf-8")
        small = dispatch_hook("PreInvocation", {"cwd": str(self.repo), "session_id": "concierge-tab", "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in m for m in self._inject_messages(small)))

        tp.write_text(("x" * 2000 + "\n") * 320, encoding="utf-8")
        warn = dispatch_hook("PreInvocation", {"cwd": str(self.repo), "session_id": "concierge-tab", "transcriptPath": str(tp)})
        self.assertTrue(any("CONTEXT-GUARD" in m for m in self._inject_messages(warn)))

        cooldown = dispatch_hook("PreInvocation", {"cwd": str(self.repo), "session_id": "concierge-tab", "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in m for m in self._inject_messages(cooldown)))

        tp_cc = self.base / "cc-bytes.jsonl"
        tp_cc.write_text(("x" * 2000 + "\n") * 320, encoding="utf-8")
        cc_warn = dispatch_hook(
            "UserPromptSubmit",
            {
                "cwd": str(self.repo),
                "session_id": "concierge-tab",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "status?",
                "transcript_path": str(tp_cc),
            },
        )
        self.assertIn("CONTEXT-GUARD", cc_warn["hookSpecificOutput"]["additionalContext"])

    def test_antigravity_token_measurement_tracks_warn_cooldown_compaction_and_handoff(self) -> None:
        tp = self.base / "ag-tokens.jsonl"
        pad = json.dumps({"type": "GENERIC", "content": "z" * 10000}) + "\n"

        # > 1.2MB on disk, but only 82k real tokens -> quiet
        tp.write_text(
            pad * 120 + json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 2000, "cache_read_tokens": 80000}) + "\n",
            encoding="utf-8",
        )
        r_low = dispatch_hook("PreInvocation", {"cwd": str(self.repo), "session_id": "concierge-tab", "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in m for m in self._inject_messages(r_low)))

        # Crossing 250k -> warn once
        with tp.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 3000, "cache_read_tokens": 260000}) + "\n")
        r_warn = dispatch_hook("PreInvocation", {"cwd": str(self.repo), "session_id": "concierge-tab", "transcriptPath": str(tp)})
        self.assertTrue(any("263,000 tokens" in m and "Context growing" in m for m in self._inject_messages(r_warn)))

        # Cooldown suppresses repeat warn at 270k
        with tp.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 3000, "cache_read_tokens": 267000}) + "\n")
        r_cd = dispatch_hook("PreInvocation", {"cwd": str(self.repo), "session_id": "concierge-tab", "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in m for m in self._inject_messages(r_cd)))

        # After compaction, disk size grows further but tokens drop to 45k -> quiet
        with tp.open("a", encoding="utf-8") as f:
            f.write(pad * 20 + json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 2000, "cache_read_tokens": 43000}) + "\n")
        r_compact = dispatch_hook("PreInvocation", {"cwd": str(self.repo), "session_id": "concierge-tab", "transcriptPath": str(tp)})
        self.assertFalse(any("CONTEXT-GUARD" in m for m in self._inject_messages(r_compact)))

        # Crossing 400k -> handoff recommending `/urc` instead of `/compact`
        with tp.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 405000}) + "\n")
        r_handoff = dispatch_hook("PreInvocation", {"cwd": str(self.repo), "session_id": "concierge-tab", "transcriptPath": str(tp)})
        msgs = self._inject_messages(r_handoff)
        self.assertTrue(any("410,000 tokens" in m and "Context threshold exceeded" in m for m in msgs))
        self.assertTrue(any("Switch to a fresh concierge tab with `/urc` instead of `/compact`" in m for m in msgs))
        self.assertFalse(any("Run `/compact`" in m for m in msgs))

    def test_claude_usage_and_codex_token_count_transcripts_are_parsed(self) -> None:
        tp_claude = self.base / "cc-tokens.jsonl"
        tp_claude.write_text(
            json.dumps({"message": {"usage": {"input_tokens": 1000, "cache_read_input_tokens": 255000, "cache_creation_input_tokens": 4000}}}) + "\n"
            + json.dumps({"message": {"usage": {"input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}) + "\n",
            encoding="utf-8",
        )
        r_claude = dispatch_hook(
            "UserPromptSubmit",
            {
                "cwd": str(self.repo),
                "session_id": "concierge-tab",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "ok",
                "transcript_path": str(tp_claude),
            },
        )
        self.assertIn("260,000 tokens", r_claude["hookSpecificOutput"]["additionalContext"])

        tp_codex = self.base / "cx-tokens.jsonl"
        tp_codex.write_text(
            json.dumps({"payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 420000, "cached_input_tokens": 410000}}}}) + "\n",
            encoding="utf-8",
        )
        r_codex = dispatch_hook(
            "UserPromptSubmit",
            {
                "cwd": str(self.repo),
                "session_id": "concierge-tab",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "ok",
                "transcript_path": str(tp_codex),
            },
        )
        self.assertIn("420,000 tokens", r_codex["hookSpecificOutput"]["additionalContext"])

    def test_non_concierge_roles_never_receive_context_guard(self) -> None:
        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-CG", title="No Guard")
        wt = Path(t["worktreePath"])
        declare_role(self.repo, "urg", "git-tab")
        declare_role(self.repo, "urs", "planner-tab")
        declare_role(wt, "urw", "worker-tab")

        large_tp = self.base / "large.jsonl"
        large_tp.write_text(("x" * 2000 + "\n") * 320, encoding="utf-8")

        for sid, cwd in (("git-tab", self.repo), ("planner-tab", self.repo), ("worker-tab", wt)):
            with self.subTest(session=sid):
                res_cc = dispatch_hook(
                    "UserPromptSubmit",
                    {
                        "cwd": str(cwd),
                        "session_id": sid,
                        "hook_event_name": "UserPromptSubmit",
                        "prompt": "next",
                        "transcript_path": str(large_tp),
                    },
                )
                res_agy = dispatch_hook(
                    "PreInvocation",
                    {"cwd": str(cwd), "session_id": sid, "transcriptPath": str(large_tp)},
                )
                self.assertEqual(res_cc, {})
                self.assertEqual(res_agy, {})


if __name__ == "__main__":
    unittest.main()
