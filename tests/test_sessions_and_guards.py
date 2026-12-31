#!/usr/bin/env python3
"""Executable specifications for session declarations, concierge takeover, stop gate, and context guard."""

from __future__ import annotations

import json
import os
import re
import sys
import time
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

from factory import launch, layout, sessions, tasks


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
        self.assertIn("# 伝え方", planner_ctx)
        self.assertIn("## 4 つの基本原則", planner_ctx)

        designer_ctx = declare_role(wt, "urd", "tab-designer")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("# デザイナー（designer）", designer_ctx)
        self.assertIn("## 事実規律と出力の制約", designer_ctx)
        self.assertNotIn("## アクション別の最小記法", designer_ctx)

        researcher_ctx = declare_role(self.repo, "uri", "tab-researcher")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("# リサーチャー（researcher）", researcher_ctx)
        self.assertIn("## 事実規律と出力の制約", researcher_ctx)
        self.assertNotIn("## アクション別の最小記法", researcher_ctx)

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
    """Declaring `urc` retires prior concierge sessions and injects live factual state and blueprint."""

    def test_urc_declaration_retires_prior_concierge_and_injects_live_snapshot(self) -> None:
        declare_role(self.repo, "urc", "old-concierge")
        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-OPEN", title="pending")

        res = declare_role(self.repo, "urc", "new-tab")
        ctx_text = res["hookSpecificOutput"]["additionalContext"]

        self.assertIn("実状態スナップショット（自動取得）", ctx_text)
        self.assertIn("T-OPEN「pending」", ctx_text)
        self.assertIn(t["branch"], ctx_text)
        self.assertIn(t["worktreePath"], ctx_text)
        self.assertIn("old-concierge", ctx_text)
        self.assertNotIn("handoff.md", ctx_text)
        self.assertIn("# 窓口運用・セッション起動（`ops/concierge.md`）", ctx_text)
        self.assertIn("## 工程ブループリント（`blueprint.yaml`）", ctx_text)

        stored = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual({k: v["role"] for k, v in stored.items()}, {"new-tab": "concierge"})

    def test_urc_takeover_renames_active_and_archived_concierge_tabs_with_english_labels(self) -> None:
        renames: list[tuple[str, str]] = []
        orig_rename = sessions._rename_tab

        def fake_rename(session_id: str, name: str, timeout: int = 3) -> None:
            renames.append((session_id, name))

        sessions._rename_tab = fake_rename  # type: ignore[assignment]
        try:
            declare_role(self.repo, "urc", "old-concierge", env_extra={"ORCA_AGENT_SESSION_ID": "orca-old"})
            declare_role(self.repo, "urc", "new-concierge", env_extra={"ORCA_AGENT_SESSION_ID": "orca-new"})
        finally:
            sessions._rename_tab = orig_rename  # type: ignore[assignment]

        self.assertEqual(
            renames,
            [
                ("orca-old", f"Concierge {self.repo.name}"),
                ("orca-old", f"Archived {self.repo.name}"),
                ("orca-new", f"Concierge {self.repo.name}"),
            ],
        )

    def test_urc_injects_fresh_handover_as_non_binding_reference_and_expires_stale_handover(self) -> None:
        hpath = self.repo / ".factory" / "handover.md"
        hpath.parent.mkdir(parents=True, exist_ok=True)
        hpath.write_text("# 残タスク整理\n- #748 口コミUPDATE\n", encoding="utf-8")

        fresh = declare_role(self.repo, "urc", "fresh-concierge")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("前窓口の一時引き継ぎメモ", fresh)
        self.assertIn("#748 口コミUPDATE", fresh)
        self.assertIn("実行予定や優先リストではない", fresh)
        self.assertIn("この中から選んで着手する前提も、優先的に取り組む義務もない", fresh)
        self.assertIn("途中でやめる・廃棄することも普通にあり得る", fresh)
        self.assertTrue(hpath.is_file())

        # Fresh handover stays intact on ordinary concierge followups
        declare_role(self.repo, "別の雑談", "fresh-concierge")
        self.assertTrue(hpath.is_file())

        # Expired (> 72h) handover is deleted automatically on concierge prompt
        old_mtime = time.time() - sessions.HANDOVER_TTL_SECONDS - 60
        os.utime(hpath, (old_mtime, old_mtime))
        declare_role(self.repo, "別の確認", "fresh-concierge")
        self.assertFalse(hpath.exists())

        # Expired (> 72h) handover is also deleted and omitted on fresh `urc` takeover
        hpath.write_text("# 古いメモ\n- #100 昔の話\n", encoding="utf-8")
        os.utime(hpath, (old_mtime, old_mtime))
        after_expire = declare_role(self.repo, "urc", "next-concierge")["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("前窓口の一時引き継ぎメモ", after_expire)
        self.assertNotIn("#100 昔の話", after_expire)
        self.assertFalse(hpath.exists())

    def test_urt_declaration_injects_task_lead_guide_and_urc_preserves_task_lead(self) -> None:
        declare_role(self.repo, "urc", "old-concierge")
        lead_ctx = declare_role(self.repo, "urt", "lead-1")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("# タスクリード（task-lead）", lead_ctx)
        self.assertIn("## 工程ブループリント（`blueprint.yaml`）", lead_ctx)
        self.assertIn("# 伝え方", lead_ctx)

        # Retired `urg` token is no longer recognized as a factory role
        self.assertIsNone(sessions.parse_role_token("urg"))
        self.assertIsNone(sessions.parse_role_token("uro"))
        self.assertNotIn("git-operator", sessions.VALID_ROLES)

        # Taking over with `urc` retires old concierge while preserving running task-lead sessions
        declare_role(self.repo, "urc", "new-concierge")
        after_urc = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(
            {k: v["role"] for k, v in after_urc.items()},
            {"new-concierge": "concierge", "lead-1": "task-lead"},
        )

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
        self.assertLess(guide.index("# 窓口（concierge）"), guide.index("# 伝え方"))
        self.assertLess(guide.index("# 伝え方"), guide.index("TEAM GUIDE"))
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

        stages_part = bp_text.split("\n  stages:\n", 1)[1]
        actual_stages = set(re.findall(r"^    ([a-z_]+):\s*$", stages_part, re.M))
        concierge_classified = (
            sessions.CONCIERGE_FULL_STAGES | sessions.CONCIERGE_GATE_ONLY_STAGES | sessions.CONCIERGE_OMITTED_STAGES
        )
        self.assertEqual(actual_stages, concierge_classified)
        self.assertEqual(actual_stages, sessions.TASK_LEAD_STAGES | sessions.TASK_LEAD_OMITTED_STAGES)
        self.assertFalse(sessions.TASK_LEAD_STAGES & sessions.TASK_LEAD_OMITTED_STAGES)

    def test_reply_guide_is_full_only_for_human_and_lead_roles_and_minimal_for_internal_roles(self) -> None:
        cfg = {"autonomy": "standard", "protectedBranches": ["main"]}
        for role in ("concierge", "planner", "task-lead"):
            with self.subTest(full_reply_role=role):
                guide = sessions.build_role_guide(self.repo, role, cfg=cfg)
                self.assertIn("## 4 つの基本原則", guide)
                self.assertIn("## アクション別の最小記法", guide)
                self.assertIn("`delivery_confirm`", guide)
                self.assertIn("## 事実規律と出力の制約", guide)

        for role in ("worker", "reviewer", "researcher", "architect", "designer"):
            with self.subTest(minimal_reply_role=role):
                guide = sessions.build_role_guide(self.repo, role, cfg=cfg)
                self.assertIn("## 事実規律と出力の制約", guide)
                self.assertIn("すべての Markdown で太字", guide)
                self.assertIn("`chat-scratch`", guide)
                self.assertNotIn("## 4 つの基本原則", guide)
                self.assertNotIn("## アクション別の最小記法", guide)
                self.assertNotIn("承認対象:", guide)
                self.assertLess(len(guide), 3500)

    def test_blueprint_injection_filters_stages_and_autonomy_mode_by_role(self) -> None:
        std_concierge = sessions.render_blueprint_for_role("concierge", "standard")
        std_lead = sessions.render_blueprint_for_role("task-lead", "standard")
        auto_concierge = sessions.render_blueprint_for_role("concierge", "auto")
        auto_lead = sessions.render_blueprint_for_role("task-lead", "auto")

        # Standard mode never injects `auto` mode prose or `auto:` gate overrides
        for label, yml in (("concierge/standard", std_concierge), ("task-lead/standard", std_lead)):
            with self.subTest(standard_no_auto=label):
                self.assertIn("standard:", yml)
                self.assertNotIn("Draft v0", yml)
                self.assertNotRegex(yml, r"(?m)^          auto:")
                self.assertNotRegex(yml, r"(?m)^      auto:")

        # Concierge sees start + concierge stages + gate-only design/finish, without task-lead internal stages
        self.assertIn("  start:", std_concierge)
        for stage in ("research", "discuss", "breakdown", "issue", "issue_apply", "deliver", "close", "external_review", "external_message"):
            self.assertRegex(std_concierge, rf"(?m)^    {stage}:$")
        for omitted in ("implement", "review", "bugfix"):
            self.assertNotRegex(std_concierge, rf"(?m)^    {omitted}:$")
        self.assertIn("design_confirm:", std_concierge)
        self.assertIn("delivery_confirm:", std_concierge)
        self.assertNotIn("factory-git start", std_concierge)
        self.assertNotIn("factory-git finish", std_concierge)

        # Task-lead sees only delivery-internal stages, without start or concierge-only stages
        self.assertNotIn("  start:", std_lead)
        for stage in ("deliver", "research", "architecture", "design", "implement", "review", "bugfix", "finish"):
            self.assertRegex(std_lead, rf"(?m)^    {stage}:$")
        for omitted in ("discuss", "breakdown", "issue", "issue_apply", "close", "external_review", "external_message"):
            self.assertNotRegex(std_lead, rf"(?m)^    {omitted}:$")

        # Auto mode injects active auto rules and gate overrides while omitting standard-only mode text
        self.assertIn("Draft v0", auto_concierge)
        self.assertIn("hard_gates:", auto_concierge)
        self.assertRegex(auto_concierge, r"(?m)^          auto:")
        self.assertNotRegex(auto_concierge, r"(?m)^      standard:")
        self.assertIn("Draft v0", auto_lead)
        self.assertRegex(auto_lead, r"(?m)^          auto:")
        self.assertNotRegex(auto_lead, r"(?m)^      standard:")

        # Ops playbooks no longer inject auto-only walls in standard mode
        concierge_guide_std = sessions.build_role_guide(self.repo, "concierge", cfg={"autonomy": "standard"})
        self.assertNotIn("Draft v0", concierge_guide_std)
        self.assertLess(len(concierge_guide_std), 20000)
        lead_guide_std = sessions.build_role_guide(self.repo, "task-lead", cfg={"autonomy": "standard"})
        self.assertNotIn("Draft v0", lead_guide_std)
        self.assertLess(len(lead_guide_std), 16000)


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

    def test_non_worker_stop_never_blocks_for_reply_style(self) -> None:
        declare_role(self.repo, "urc", "concierge-style")
        declare_role(self.repo, "urp", "planner-style")
        declare_role(self.repo, "uri", "researcher-style")

        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["replyStyleChecker"] = [sys.executable, "-c", "import sys; sys.exit(1)"]
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        for sid in ("concierge-style", "planner-style", "researcher-style"):
            with self.subTest(vendor="claude", session=sid):
                res = dispatch_hook(
                    "Stop",
                    {
                        "cwd": str(self.repo),
                        "session_id": sid,
                        "hook_event_name": "Stop",
                        "last_assistant_message": "### まとめ\n**完了**しました。いかがですか？",
                    },
                )
                self.assertEqual(res, {})

        ag_res = dispatch_hook(
            "Stop",
            {
                "cwd": str(self.repo),
                "conversationId": "planner-style",
                "executionNum": 0,
                "terminationReason": "NO_TOOL_CALL",
            },
        )
        self.assertEqual(ag_res["decision"], "")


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
        declare_role(self.repo, "urt", "lead-tab")
        declare_role(self.repo, "urs", "planner-tab")
        declare_role(wt, "urw", "worker-tab")

        large_tp = self.base / "large.jsonl"
        large_tp.write_text(("x" * 2000 + "\n") * 320, encoding="utf-8")

        for sid, cwd in (("lead-tab", self.repo), ("planner-tab", self.repo), ("worker-tab", wt)):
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


class RoleGuideTemplateExpansionTests(_IsolatedFactoryRepoTestCase):
    """Role guides and playbooks expand `{{FACTORY_ROOT}}` to this checkout's path at runtime."""

    def test_build_role_guide_expands_factory_root_for_every_role(self) -> None:
        engine_root = str(layout.ENGINE_ROOT)
        for role in ("concierge", "task-lead", "researcher", "planner", "architect", "designer", "worker", "reviewer"):
            guide = sessions.build_role_guide(self.repo, role)
            self.assertTrue(guide, f"missing role guide for {role}")
            self.assertNotIn(layout.FACTORY_ROOT_TOKEN, guide)
            raw_role = (layout.ENGINE_ROOT / "roles" / f"{role}.md").read_text(encoding="utf-8")
            if layout.FACTORY_ROOT_TOKEN in raw_role or role == "concierge":
                self.assertIn(engine_root, guide)

        concierge_guide = sessions.build_role_guide(self.repo, "concierge")
        self.assertIn(f"{engine_root}/bin/factory-git", concierge_guide)
        self.assertIn(f"{engine_root}/blueprint.yaml", concierge_guide)

    def test_roles_and_playbooks_contain_no_hardcoded_user_home_paths(self) -> None:
        for base_dir in (layout.ENGINE_ROOT / "roles", layout.ENGINE_ROOT / "playbooks"):
            for md in base_dir.rglob("*.md"):
                text = md.read_text(encoding="utf-8")
                self.assertNotIn("/Users/", text, f"hardcoded home path in {md}")


class AutonomyModeAndGuardParityTests(_IsolatedFactoryRepoTestCase):
    """`autonomy: "auto"` injects mode & SSOT hard gates without weakening any deterministic Hook guard."""

    def test_autonomy_defaults_to_standard_and_invalid_values_fail_closed(self) -> None:
        self.assertEqual(layout.autonomy_mode({}), "standard")
        self.assertEqual(layout.autonomy_mode({"autonomy": "standard"}), "standard")
        self.assertEqual(layout.autonomy_mode({"autonomy": "auto"}), "auto")
        self.assertEqual(layout.autonomy_mode({"autonomy": "AUTO"}), "auto")
        self.assertEqual(layout.autonomy_mode({"autonomy": "full"}), "standard")
        self.assertEqual(layout.autonomy_mode({"autonomy": True}), "standard")

        for bad_val in (None, "standard", "full"):
            cfg = layout.load_config(self.repo)
            if bad_val is None:
                cfg.pop("autonomy", None)
            else:
                cfg["autonomy"] = bad_val
            layout.save_json(layout.config_path(self.repo), cfg)

            for role in ("concierge", "task-lead", "designer"):
                guide = sessions.build_role_guide(self.repo, role)
                self.assertNotIn("## 自律モード（`factory.json`: `autonomy: auto`）", guide)

    def test_autonomy_auto_injects_mode_and_ssot_hard_gates_across_roles(self) -> None:
        cfg = layout.load_config(self.repo)
        cfg["autonomy"] = "auto"
        cfg["protectedBranches"] = ["main"]
        layout.save_json(layout.config_path(self.repo), cfg)

        hard_gates = sessions._blueprint_hard_gates()
        self.assertGreaterEqual(len(hard_gates), 6)

        concierge_ctx = declare_role(self.repo, "urc", "auto-concierge")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("autonomy: auto", concierge_ctx)
        self.assertIn("実状態スナップショット（自動取得）", concierge_ctx)
        self.assertIn("保護ブランチ：`main`", concierge_ctx)
        self.assertIn("`goal_confirm`", concierge_ctx)
        # Must stay within Claude Code's 2KB additionalContext preview window so it is never hidden behind <persisted-output>.
        preview_2kb = concierge_ctx.encode("utf-8")[:2048].decode("utf-8", errors="ignore")
        self.assertIn("## 自律モード（`factory.json`: `autonomy: auto`）", preview_2kb)
        self.assertIn("Draft v0", preview_2kb)
        self.assertIn("decisions/<主題>.html", preview_2kb)
        for gate in hard_gates:
            self.assertIn(gate, preview_2kb)

        lead_ctx = declare_role(self.repo, "urt", "auto-lead")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("autonomy: auto", lead_ctx)
        self.assertIn("`design_confirm`", lead_ctx)

        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-AUT", title="Auto Design")
        wt = Path(t["worktreePath"])
        designer_ctx = declare_role(wt, "urd", "auto-designer")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("autonomy: auto", designer_ctx)
        self.assertIn("`design_confirm` で待機せず", designer_ctx)
        self.assertIn("課金・従量課金 API", designer_ctx)

        worker_ctx = declare_role(wt, "urw", "auto-worker")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("autonomy: auto", worker_ctx)
        self.assertIn("ハードゲート", worker_ctx)

    def test_autonomy_auto_never_weakens_safety_protected_branches_or_rbac_hooks(self) -> None:
        cfg = layout.load_config(self.repo)
        cfg["autonomy"] = "auto"
        cfg["protectedBranches"] = ["main"]
        layout.save_json(layout.config_path(self.repo), cfg)

        with clean_factory_env():
            t = tasks.start_task(self.repo, task_id="T-SAFE", title="Guard Parity")
        wt = Path(t["worktreePath"])
        (wt / "feature.py").write_text("X = 1\n", encoding="utf-8")
        with clean_factory_env():
            tasks.finish_task(self.repo, task_id="T-SAFE")

        declare_role(self.repo, "urc", "auto-c")
        declare_role(self.repo, "urt", "auto-t")
        declare_role(wt, "urw", "auto-w")
        declare_role(wt, "urd", "auto-d")
        declare_role(wt, "urr", "auto-r")

        def pre_tool(cwd: Path, sid: str, tool_name: str, tool_input: dict[str, str]) -> dict[str, object]:
            return dispatch_hook(
                "PreToolUse",
                {
                    "cwd": str(cwd),
                    "session_id": sid,
                    "hook_event_name": "PreToolUse",
                    "tool_name": tool_name,
                    "tool_input": tool_input,
                },
            )

        denied_cases = [
            # SAFETY & protectedBranches
            (self.repo, "auto-c", "Bash", {"command": "rm -rf /"}),
            (self.repo, "auto-c", "Bash", {"command": f"git -C {self.repo} reset --hard HEAD"}),
            (self.repo, "auto-c", "Bash", {"command": "git push origin main"}),
            (self.repo, "auto-t", "Bash", {"command": "git push --force origin feat"}),
            # Concierge RBAC
            (self.repo, "auto-c", "Write", {"file_path": str(self.repo / "app.py")}),
            (
                self.repo,
                "auto-c",
                "Bash",
                {"command": f'{layout.GIT_BIN} launch --repo "{self.repo}" --role worker --task T-SAFE --spec "x"'},
            ),
            # Task-lead RBAC
            (self.repo, "auto-t", "Write", {"file_path": str(self.repo / "app.py")}),
            (
                self.repo,
                "auto-t",
                "Bash",
                {"command": f'{layout.GIT_BIN} close --repo "{self.repo}" --task T-SAFE --outcome merged-local'},
            ),
            (self.repo, "auto-t", "Bash", {"command": "gh pr merge 1 --squash"}),
            # Worker / Designer / Reviewer RBAC
            (wt, "auto-w", "Bash", {"command": "git push origin HEAD"}),
            (wt, "auto-w", "Bash", {"command": f'git -C "{self.repo}" commit -m direct'}),
            (wt, "auto-w", "Write", {"file_path": str(self.repo / "app.py")}),
            (wt, "auto-d", "Write", {"file_path": str(wt / "app.py")}),
            (wt, "auto-r", "Edit", {"file_path": str(wt / "app.py")}),
        ]
        for cwd, sid, tool_name, tool_input in denied_cases:
            with self.subTest(sid=sid, tool_name=tool_name, tool_input=tool_input):
                res = pre_tool(cwd, sid, tool_name, tool_input)
                self.assertEqual(res.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", res)

        # Protected branch merge via `factory-git close --outcome merged-local` stays blocked under autonomy: auto
        with self.assertRaises(SystemExit) as protected_merge:
            tasks.close_task(self.repo, task_id="T-SAFE", outcome="merged-local", into="main")
        self.assertIn("protected branch", str(protected_merge.exception))

    def test_worker_role_guide_injects_effective_checks_and_omits_unconditional_small_cls(self) -> None:
        # 1. Empty checks -> worker told explicitly not to search for factory.json or report empty checks
        tasks.update_config(self.repo, clear_checks=True)
        with clean_factory_env():
            t_empty = tasks.start_task(self.repo, task_id="T-CHK0", title="Empty Checks")
        wt_empty = Path(t_empty["worktreePath"])
        ctx_empty = declare_role(wt_empty, "urw", "w-empty")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("登録済みの自動チェック：なし", ctx_empty)
        self.assertNotIn("small-cls.md", ctx_empty)

        # 2. Repo-level factory.json checks -> injected directly into worker role guide
        tasks.update_config(self.repo, add_checks=["python3 -m unittest -q"])
        with clean_factory_env():
            t_repo = tasks.start_task(self.repo, task_id="T-CHK1", title="Repo Checks")
        wt_repo = Path(t_repo["worktreePath"])
        ctx_repo = declare_role(wt_repo, "urw", "w-repo")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("登録済みの自動チェック：`python3 -m unittest -q`", ctx_repo)

        # 3. Task-specific checks override -> injected directly into worker role guide
        with clean_factory_env():
            t_custom = tasks.start_task(self.repo, task_id="T-CHK2", title="Task Checks", checks=["pytest -q tests/fast.py"])
        wt_custom = Path(t_custom["worktreePath"])
        ctx_custom = declare_role(wt_custom, "urw", "w-custom")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("登録済みの自動チェック：`pytest -q tests/fast.py`", ctx_custom)

        # 4. blueprint.yaml implement stage documents optional playbook omission for localized changes
        bp_text = (ROOT / "blueprint.yaml").read_text(encoding="utf-8")
        self.assertIn("[--playbook dev/frontend|dev/backend|dev/bugfix]", bp_text)
        self.assertIn("--playbook を省略して最小 spec のみで起動してよい", bp_text)


if __name__ == "__main__":
    unittest.main()
