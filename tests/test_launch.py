#!/usr/bin/env python3
"""Executable specifications for quota/vendor selection and `factory-git launch`."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    clean_factory_env,
    cleanup_factory_tmp,
    create_mock_orca,
    init_factory_repo,
    make_temp_repo_root,
    run_factory_git,
)

from factory import launch, layout, tasks


class QuotaProfileSelectionTests(unittest.TestCase):
    """Tiered 3-vendor selection (`deep` / `light`): Claude -> Codex (>= 85%) -> Antigravity (both constrained), keeping opposite-vendor reviewers."""

    def test_defaults_to_claude_worker_and_opposite_vendor_codex_reviewer_in_deep_tier(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 20}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 5}},
            }
        )

        self.assertEqual(result["tier"], "deep")
        self.assertEqual(result["recommended"], {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"})
        self.assertEqual(result["reviewer"], {"agent": "codex", "model": "gpt-6.3-astra", "effort": "high"})
        self.assertIn("--agent codex --model gpt-6.3-astra --effort high", result["reviewerFlags"])
        self.assertFalse(result["askUser"])

    def test_light_tier_uses_mid_models_with_medium_effort_across_all_three_vendors(self) -> None:
        claude_res = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 20}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 10}},
            },
            tier="light",
        )
        codex_res = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 90}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 15}},
            },
            tier="light",
        )
        agy_res = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 90}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 88}},
            },
            tier="light",
        )

        self.assertEqual(claude_res["tier"], "light")
        self.assertEqual(claude_res["recommended"], {"agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium"})
        self.assertEqual(codex_res["recommended"], {"agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"})
        self.assertEqual(agy_res["recommended"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "medium"})
        self.assertFalse(agy_res["askUser"])

    def test_switches_worker_to_codex_and_reviewer_to_antigravity_when_claude_reaches_threshold(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 90}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 15}},
            }
        )

        self.assertEqual(result["recommended"], {"agent": "codex", "model": "gpt-6.3-astra", "effort": "high"})
        self.assertEqual(result["reviewer"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})
        self.assertFalse(result["askUser"])

    def test_switches_reviewer_to_antigravity_when_codex_reaches_threshold(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 20}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 90}},
            }
        )

        self.assertEqual(result["recommended"], {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"})
        self.assertEqual(result["reviewer"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})
        self.assertFalse(result["askUser"])

    def test_falls_back_to_antigravity_when_both_claude_and_codex_reach_threshold_or_error(self) -> None:
        near_limit = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 90}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 88}},
            }
        )
        both_error = launch.pick_worker_profile(
            {
                "claude": {"status": "error"},
                "codex": {"status": "error"},
            }
        )

        self.assertEqual(near_limit["recommended"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})
        self.assertEqual(near_limit["reviewer"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})
        self.assertFalse(near_limit["askUser"])
        self.assertEqual(both_error["recommended"]["agent"], "antigravity")
        self.assertEqual(both_error["reviewer"]["agent"], "antigravity")

    def test_unavailable_vendor_is_not_selected_as_worker_or_reviewer(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "error"},
                "codex": {"status": "ok", "weekly": {"usedPercent": 10}},
            }
        )

        self.assertEqual(result["recommended"]["agent"], "codex")
        self.assertEqual(result["reviewer"]["agent"], "antigravity")

    def test_extra_usage_is_never_treated_as_healthy_and_falls_back_to_other_vendors(self) -> None:
        with_codex_extra = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "session": {"usedPercent": 100}, "weekly": {"usedPercent": 26}, "extraUsage": None},
                "codex": {
                    "status": "ok",
                    "session": {"usedPercent": 100},
                    "weekly": {"usedPercent": 87},
                    "extraUsage": {"enabled": True, "balance": 1000, "unlimited": False},
                },
            }
        )
        self.assertEqual(with_codex_extra["recommended"]["agent"], "antigravity")
        self.assertEqual(with_codex_extra["reviewer"]["agent"], "antigravity")
        self.assertFalse(with_codex_extra["askUser"])
        self.assertTrue(with_codex_extra["usage"]["codexExtraUsage"])

        opposite_with_codex_extra = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "session": {"usedPercent": 20}},
                "codex": {
                    "status": "ok",
                    "session": {"usedPercent": 100},
                    "extraUsage": {"enabled": True, "balance": 500, "unlimited": False},
                },
                "antigravity": {"status": "ok", "weekly": {"usedPercent": 13}},
            }
        )
        self.assertEqual(opposite_with_codex_extra["recommended"]["agent"], "claude")
        self.assertEqual(opposite_with_codex_extra["reviewer"]["agent"], "antigravity")
        self.assertFalse(opposite_with_codex_extra["askUser"])

        all_exhausted_avoids_extra_vendor = launch.pick_worker_profile(
            {
                "claude": {"status": "error"},
                "codex": {
                    "status": "ok",
                    "session": {"usedPercent": 100},
                    "extraUsage": {"enabled": True, "balance": 500, "unlimited": False},
                },
                "antigravity": {"status": "ok", "session": {"usedPercent": 100}, "extraUsage": None},
            },
            prefer_opposite_of="codex",
        )
        self.assertTrue(all_exhausted_avoids_extra_vendor["askUser"])
        self.assertEqual(all_exhausted_avoids_extra_vendor["recommended"]["agent"], "antigravity")
        self.assertEqual(all_exhausted_avoids_extra_vendor["reviewer"]["agent"], "antigravity")

    def test_opposite_vendor_for_antigravity_worker_picks_first_healthy_vendor_and_unknown_tier_fails(self) -> None:
        from_agy = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 20}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 10}},
            },
            prefer_opposite_of="antigravity",
        )
        self.assertEqual(from_agy["reviewer"]["agent"], "claude")

        from_agy_claude_busy = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 92}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 10}},
            },
            prefer_opposite_of="antigravity",
        )
        self.assertEqual(from_agy_claude_busy["reviewer"]["agent"], "codex")

        with self.assertRaises(SystemExit) as bad_tier:
            launch.pick_worker_profile({}, tier="ultra")
        self.assertIn("Unknown model tier", str(bad_tier.exception))

    def test_respects_antigravity_quota_when_reported_and_asks_user_if_all_three_are_constrained(self) -> None:
        agy_ok = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 90}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 88}},
                "antigravity": {"status": "ok", "session": {"usedPercent": 9}, "weekly": {"usedPercent": 51}},
            }
        )
        self.assertEqual(agy_ok["recommended"]["agent"], "antigravity")
        self.assertEqual(agy_ok["usage"]["antigravityUsedPercent"], 51)
        self.assertFalse(agy_ok["askUser"])

        all_busy = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 90}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 88}},
                "antigravity": {"status": "ok", "weekly": {"usedPercent": 95}},
            }
        )
        self.assertTrue(all_busy["askUser"])
        self.assertEqual(all_busy["usage"]["antigravityUsedPercent"], 95)

        codex_and_agy_busy = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 20}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 90}},
                "antigravity": {"status": "ok", "weekly": {"usedPercent": 95}},
            }
        )
        self.assertEqual(codex_and_agy_busy["recommended"]["agent"], "claude")
        self.assertEqual(codex_and_agy_busy["reviewer"]["agent"], "claude")
        self.assertFalse(codex_and_agy_busy["askUser"])


class LaunchSpecAndOptionsTests(unittest.TestCase):
    """`launch` assembles role tokens, playbooks, titles, worktrees, and model/effort overrides deterministically."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp, cls.base, repo_path = make_temp_repo_root()
        cls.repo = init_factory_repo(repo_path)
        with clean_factory_env():
            cls.task = tasks.start_task(cls.repo, task_id="T-L1", title="Add search")

    @classmethod
    def tearDownClass(cls) -> None:
        cleanup_factory_tmp(cls.repo)
        cls._tmp.cleanup()

    def test_external_pr_review_works_without_task_and_similar_heading_does_not_suppress_playbook(self) -> None:
        with clean_factory_env():
            ext_rev = launch.launch_session(
                self.repo,
                role="reviewer",
                title="PR#697",
                spec_text="# 独立レビュー依頼：PR#697\n外部PR確認",
                dry_run=True,
            )

        self.assertEqual(ext_rev["token"], "urr")
        self.assertEqual(ext_rev["playbooks"], ["dev/review"])
        self.assertEqual(ext_rev["title"], "Review PR#697")
        self.assertEqual(ext_rev["worktree"], "current")
        self.assertTrue(ext_rev["spec"].startswith('urr\n<playbook name="dev/review">\n# 独立レビュー'))
        self.assertIn("</playbook>\n\n# 独立レビュー依頼：PR#697", ext_rev["spec"])

    def test_discussion_seat_requires_context_rejects_mismatched_token_and_keeps_tab_open(self) -> None:
        with clean_factory_env():
            with self.assertRaises(SystemExit) as missing_ctx:
                launch.launch_session(
                    self.repo,
                    role="planner",
                    playbooks=["discussion"],
                    title="DB設計",
                    spec_text="テーブル分離",
                    dry_run=True,
                )
        self.assertIn("--discussion-context", str(missing_ctx.exception))

        with clean_factory_env():
            with self.assertRaises(SystemExit):
                launch.launch_session(
                    self.repo,
                    role="planner",
                    playbooks=["discussion"],
                    title="設計",
                    discussion_context="十分な長さの事前経緯テキストです。",
                    spec_text="urw\n設計の論点",
                    dry_run=True,
                )

        with clean_factory_env():
            good_disc = launch.launch_session(
                self.repo,
                role="planner",
                playbooks=["discussion"],
                title="DB設計",
                discussion_context="窓口で2往復議論。本題はsourceテーブル分離の是非。",
                spec_text="## 決まっていないこと\nテーブル分離",
                dry_run=True,
            )

        self.assertEqual(good_disc["token"], "urp")
        self.assertEqual(good_disc["playbooks"], ["planning/discussion"])
        self.assertTrue(good_disc["keepOpen"])
        self.assertEqual(good_disc["title"], "Discuss DB設計")
        self.assertTrue(good_disc["spec"].startswith('urp\n<playbook name="planning/discussion">\n# 議論の席'))
        self.assertIn("## ここまでの経緯", good_disc["spec"])
        self.assertIn("--keep-open", good_disc["command"])

    def test_issue_playbook_prefixes_title_once_and_embeds_guide_once(self) -> None:
        with clean_factory_env():
            out = launch.launch_session(
                self.repo,
                role="planner",
                playbooks=["issue"],
                title="検索改善",
                spec_text="背景：検索が遅い",
                dry_run=True,
            )
            dedup = launch.launch_session(
                self.repo,
                role="planner",
                playbooks=["issue"],
                title="Issue 既存タイトル",
                spec_text="# Issue の建て方・書き方\n本文",
                dry_run=True,
            )

        self.assertEqual(out["token"], "urp")
        self.assertEqual(out["playbooks"], ["planning/issue"])
        self.assertEqual(out["title"], "Issue 検索改善")
        self.assertFalse(out["keepOpen"])
        self.assertTrue(out["spec"].startswith('urp\n<playbook name="planning/issue">\n# Issue の建て方・書き方'))
        self.assertIn("分ける実益があるときだけ分割する", out["spec"])
        self.assertIn("背景：検索が遅い", out["spec"])

        self.assertEqual(dedup["title"], "Issue 既存タイトル")
        self.assertEqual(dedup["spec"].count("# Issue の建て方・書き方"), 1)

    def test_external_message_playbook_sets_reply_title_and_keep_open(self) -> None:
        with clean_factory_env():
            out = launch.launch_session(
                self.repo,
                role="planner",
                playbooks=["external-message"],
                title="請求メニュー提案への返信",
                spec_text="一次資料：research.md\n出力先：active/billing/draft.md",
                dry_run=True,
            )
            prefixed = launch.launch_session(
                self.repo,
                role="planner",
                playbooks=["planning/external-message"],
                title="Reply 既存件名",
                spec_text="一次資料：research.md",
                dry_run=True,
            )

        self.assertEqual(out["token"], "urp")
        self.assertEqual(out["playbooks"], ["planning/external-message"])
        self.assertEqual(out["title"], "Reply 請求メニュー提案への返信")
        self.assertTrue(out["keepOpen"])
        self.assertIn("--keep-open", out["command"])
        self.assertTrue(out["spec"].startswith('urp\n<playbook name="planning/external-message">\n# 対外返信・フィードバック作成'))
        self.assertIn("推進シミュレーションから入る", out["spec"])
        self.assertEqual(prefixed["title"], "Reply 既存件名")

    def test_ui_review_pack_playbook_launches_under_researcher_with_task(self) -> None:
        with clean_factory_env():
            out = launch.launch_session(
                self.repo,
                role="researcher",
                playbooks=["ui-review-pack"],
                task_id="T-L1",
                title="画面確認パッケージ",
                spec_text="対象画面：/reviews\n出力先：/tmp/factory/app/T-L1-review/index.html",
                dry_run=True,
            )

        self.assertEqual(out["token"], "uri")
        self.assertEqual(out["playbooks"], ["dev/ui-review-pack"])
        self.assertEqual(out["title"], "Research 画面確認パッケージ")
        self.assertFalse(out["keepOpen"])
        self.assertTrue(out["spec"].startswith('uri\n<playbook name="dev/ui-review-pack">\n# 画面確認レビューパッケージ作成'))
        self.assertIn("sections", out["spec"])
        self.assertIn("checkPoint", out["spec"])

    def test_designer_launch_requires_task_and_prefixes_title_once(self) -> None:
        with clean_factory_env():
            with self.assertRaises(SystemExit) as no_task:
                launch.launch_session(self.repo, role="designer", spec_text="ゴール", dry_run=True)
        self.assertIn("--task", str(no_task.exception))

        with clean_factory_env():
            out = launch.launch_session(
                self.repo,
                role="designer",
                task_id="T-L1",
                spec_text="一次資料：共有図",
                dry_run=True,
            )
            prefixed = launch.launch_session(
                self.repo,
                role="designer",
                task_id="T-L1",
                title="Design 既存",
                spec_text="本文",
                dry_run=True,
            )

        self.assertEqual(out["token"], "urd")
        self.assertEqual(out["playbooks"], ["design/ui-design"])
        self.assertEqual(out["title"], "Design Add search")
        self.assertTrue(out["keepOpen"])
        self.assertTrue(out["spec"].startswith('urd\n<playbook name="design/ui-design">\n# UI デザイン'))
        self.assertIn("一次資料：共有図", out["spec"])
        self.assertEqual(prefixed["title"], "Design 既存")

    def test_category_and_short_playbooks_resolve_and_unknown_role_or_playbook_fails(self) -> None:
        with clean_factory_env():
            fe_out = launch.launch_session(
                self.repo, role="worker", task_id="T-L1", playbooks=["dev/frontend"], spec_text="UI実装", dry_run=True
            )
            bf_out = launch.launch_session(
                self.repo, role="worker", task_id="T-L1", playbooks=["bugfix"], spec_text="不具合修正", dry_run=True
            )
            arch_out = launch.launch_session(
                self.repo, role="architect", playbooks=["architecture"], spec_text="設計", dry_run=True
            )

        self.assertEqual(fe_out["playbooks"], ["dev/frontend"])
        self.assertTrue(fe_out["spec"].startswith('urw\n<playbook name="dev/frontend">\n# フロントエンド実装'))

        self.assertEqual(bf_out["playbooks"], ["dev/bugfix"])
        self.assertTrue(bf_out["spec"].startswith('urw\n<playbook name="dev/bugfix">\n# バグ修正'))

        self.assertEqual(arch_out["token"], "ura")
        self.assertEqual(arch_out["playbooks"], ["dev/architecture"])
        self.assertTrue(arch_out["spec"].startswith('ura\n<playbook name="dev/architecture">\n# 技術設計'))

        with clean_factory_env():
            with self.assertRaises(SystemExit) as bad_pb:
                launch.launch_session(
                    self.repo, role="worker", task_id="T-L1", playbooks=["nonexistent"], spec_text="x", dry_run=True
                )
            with self.assertRaises(SystemExit) as removed_role:
                launch.launch_session(self.repo, role="git-operator", spec_text="x", dry_run=True)
        self.assertIn("Unknown playbook", str(bad_pb.exception))
        self.assertIn("Unsupported launch role", str(removed_role.exception))

    def test_task_lead_and_specialist_launch_titles_and_options(self) -> None:
        with clean_factory_env():
            lead = launch.launch_session(
                self.repo,
                role="task-lead",
                task_id="T-L1",
                title="検索改善",
                spec_text="Issue #10 を設計からPR作成まで進める",
                dry_run=True,
            )

        self.assertEqual(lead["token"], "urt")
        self.assertEqual(lead["playbooks"], ["ops/task-lead"])
        self.assertEqual(lead["title"], "Lead 検索改善")
        self.assertEqual(lead["worktree"], "current")
        self.assertFalse(lead["keepOpen"])
        self.assertEqual(lead["tier"], "light")
        self.assertEqual(lead["profile"], {"agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium"})
        self.assertTrue(lead["spec"].startswith('urt\n<playbook name="ops/task-lead">\n# タスク実行監督'))

        with clean_factory_env():
            w = launch.launch_session(self.repo, role="worker", task_id="T-L1", spec_text="実装", dry_run=True)
            r = launch.launch_session(self.repo, role="researcher", title="外部API仕様", spec_text="問い：仕様確認", dry_run=True)
            r_prefixed = launch.launch_session(self.repo, role="researcher", title="Research 既存", spec_text="問い", dry_run=True)
            a = launch.launch_session(self.repo, role="architect", title="DB設計", spec_text="設計", dry_run=True)
            p = launch.launch_session(self.repo, role="planner", title="切り分け", spec_text="整理", dry_run=True)
        self.assertEqual(w["title"], "Worker Add search")
        self.assertEqual(r["token"], "uri")
        self.assertEqual(r["playbooks"], ["research/investigate"])
        self.assertEqual(r["title"], "Research 外部API仕様")
        self.assertTrue(r["spec"].startswith('uri\n<playbook name="research/investigate">\n# 下調べ・一次情報調査'))
        self.assertEqual(r_prefixed["title"], "Research 既存")
        self.assertEqual(a["title"], "Architect DB設計")
        self.assertEqual(p["title"], "Plan 切り分け")

    def test_model_effort_and_worktree_overrides(self) -> None:
        with clean_factory_env():
            explicit = launch.launch_session(
                self.repo,
                role="architect",
                agent="claude",
                model="claude-fable-5-2",
                effort="high",
                spec_text="Investigate",
                dry_run=True,
            )
            agy_deep = launch.launch_session(
                self.repo,
                role="architect",
                agent="antigravity",
                spec_text="Investigate",
                dry_run=True,
            )
            unknown_no_model = launch.launch_session(
                self.repo,
                role="architect",
                agent="opencode",
                spec_text="Investigate",
                dry_run=True,
            )
            unknown_with_both = launch.launch_session(
                self.repo,
                role="architect",
                agent="opencode",
                model="custom-model-1",
                effort="high",
                spec_text="Investigate",
                dry_run=True,
            )
            task_wt = launch.launch_session(
                self.repo,
                role="architect",
                task_id="T-L1",
                spec_text="Inspect task wt",
                dry_run=True,
            )
            override_wt = launch.launch_session(
                self.repo,
                role="planner",
                playbooks=["discussion"],
                task_id="T-L1",
                worktree="id:custom-wt-1",
                discussion_context="十分な長さの議論の事前経緯です。",
                spec_text="論点",
                dry_run=True,
            )

        self.assertEqual(explicit["profile"], {"agent": "claude", "model": "claude-fable-5-2", "effort": "high"})
        self.assertIn("--model", explicit["command"])
        self.assertIn("claude-fable-5-2", explicit["command"])
        self.assertIn("--effort", explicit["command"])
        self.assertIn("high", explicit["command"])
        self.assertIn("--json", explicit["command"])

        self.assertEqual(agy_deep["profile"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})
        self.assertIn("--model", agy_deep["command"])
        self.assertIn("--effort", agy_deep["command"])

        self.assertEqual(unknown_no_model["profile"], {"agent": "opencode"})
        self.assertNotIn("--model", unknown_no_model["command"])
        self.assertNotIn("--effort", unknown_no_model["command"])

        self.assertEqual(
            unknown_with_both["profile"],
            {"agent": "opencode", "model": "custom-model-1", "effort": "high"},
        )
        self.assertIn("--model", unknown_with_both["command"])
        self.assertIn("--effort", unknown_with_both["command"])

        self.assertEqual(task_wt["worktree"], f"path:{self.task['worktreePath']}")
        self.assertEqual(override_wt["worktree"], "id:custom-wt-1")

        with clean_factory_env():
            with self.assertRaises(SystemExit) as bad_effort:
                launch.launch_session(
                    self.repo,
                    role="architect",
                    agent="opencode",
                    effort="high",
                    spec_text="Investigate",
                    dry_run=True,
                )
        self.assertIn("--model", str(bad_effort.exception))

    def test_role_tier_assignment_maps_task_lead_to_light_and_judgment_roles_to_deep(self) -> None:
        with clean_factory_env():
            lead_default = launch.launch_session(self.repo, role="task-lead", spec_text="進行", dry_run=True)
            lead_codex = launch.launch_session(self.repo, role="task-lead", agent="codex", spec_text="進行", dry_run=True)
            lead_agy = launch.launch_session(self.repo, role="task-lead", agent="antigravity", spec_text="進行", dry_run=True)
            lead_override = launch.launch_session(self.repo, role="task-lead", effort="high", spec_text="進行", dry_run=True)
            lead_unknown = launch.launch_session(self.repo, role="task-lead", agent="opencode", spec_text="進行", dry_run=True)
            deep_launches = [
                ("researcher", launch.launch_session(self.repo, role="researcher", spec_text="調査", dry_run=True)),
                ("planner", launch.launch_session(self.repo, role="planner", spec_text="起票", dry_run=True)),
                ("architect", launch.launch_session(self.repo, role="architect", spec_text="設計", dry_run=True)),
                ("designer", launch.launch_session(self.repo, role="designer", task_id="T-L1", spec_text="画面", dry_run=True)),
                ("worker", launch.launch_session(self.repo, role="worker", task_id="T-L1", spec_text="実装", dry_run=True)),
                ("reviewer", launch.launch_session(self.repo, role="reviewer", task_id="T-L1", spec_text="確認", dry_run=True)),
            ]

        self.assertEqual(lead_default["tier"], "light")
        self.assertEqual(lead_default["profile"], {"agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium"})
        self.assertEqual(lead_codex["profile"], {"agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"})
        self.assertEqual(lead_agy["profile"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "medium"})
        self.assertEqual(lead_override["profile"]["effort"], "high")
        self.assertEqual(lead_unknown["profile"], {"agent": "opencode"})
        self.assertNotIn("--effort", lead_unknown["command"])

        for role_name, out in deep_launches:
            with self.subTest(role=role_name):
                self.assertEqual(out["tier"], "deep")
                self.assertEqual(out["profile"]["effort"], "high")


class LaunchCliIntegrationTests(unittest.TestCase):
    """End-to-end `factory-git launch`, `followup`, and `quota` CLI behavior against a mock `orca` binary."""

    def setUp(self) -> None:
        self._tmp, self.base, repo_path = make_temp_repo_root()
        self.repo = init_factory_repo(repo_path)

    def tearDown(self) -> None:
        cleanup_factory_tmp(self.repo)
        self._tmp.cleanup()

    def test_worker_launch_records_vendor_and_reviewer_launch_picks_opposite_vendor(self) -> None:
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-L1", "--title", "Add search"]).stdout)
        mock_env = create_mock_orca(
            self.base / "mock_bin",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'ok', 'weekly': {'usedPercent': 10}}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif '--json' not in sys.argv:\n"
            "    print('Started worker (plain text without --json)')\n"
            "else:\n"
            "    print(json.dumps({'ok': True, 'argv': sys.argv[1:]}))\n",
        )

        w_out = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--spec", "Implement search"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(w_out["token"], "urw")
        self.assertEqual(w_out["profile"]["agent"], "claude")
        self.assertTrue(Path(w_out["specFile"]).read_text(encoding="utf-8").startswith("urw\n"))
        self.assertIn("--json", w_out["orca"]["argv"])
        self.assertIn(f"path:{t['worktreePath']}", w_out["orca"]["argv"])

        r_out = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "reviewer", "--task", "T-L1", "--spec", "Review search"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(r_out["token"], "urr")
        self.assertEqual(r_out["playbooks"], ["dev/review"])
        self.assertEqual(r_out["profile"]["agent"], "codex")
        self.assertEqual(r_out["title"], "Review Add search")
        r_spec = Path(r_out["specFile"]).read_text(encoding="utf-8")
        self.assertTrue(r_spec.startswith('urr\n<playbook name="dev/review">\n# 独立レビュー'))
        self.assertIn("</playbook>\n\nReview search", r_spec)

    def test_quota_cli_skips_errored_vendor_and_supports_light_tier(self) -> None:
        mock_env = create_mock_orca(
            self.base / "mock_bin_quota",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'error'}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True}))\n",
        )

        quota_out = json.loads(run_factory_git(["quota"], env_extra=mock_env).stdout)
        self.assertEqual(quota_out["tier"], "deep")
        self.assertEqual(quota_out["recommended"], {"agent": "codex", "model": "gpt-6.3-astra", "effort": "high"})
        self.assertEqual(quota_out["reviewer"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})

        quota_light_out = json.loads(run_factory_git(["quota", "--tier", "light"], env_extra=mock_env).stdout)
        self.assertEqual(quota_light_out["tier"], "light")
        self.assertEqual(quota_light_out["recommended"], {"agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"})

        removed_role = run_factory_git(
            ["launch", "--repo", str(self.repo), "--role", "git-operator", "--spec", "x"],
            env_extra=mock_env,
            check=False,
        )
        self.assertNotEqual(removed_role.returncode, 0)

    def test_auto_launch_refuses_to_spend_extra_usage_unless_explicitly_overridden(self) -> None:
        mock_env = create_mock_orca(
            self.base / "mock_bin_extra_guard",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {\n"
            "        'claude': {'status': 'error'},\n"
            "        'codex': {'status': 'ok', 'session': {'usedPercent': 100}, 'extraUsage': {'enabled': True, 'balance': 500, 'unlimited': False}},\n"
            "        'antigravity': {'status': 'error'},\n"
            "    }}}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True}))\n",
        )

        blocked = run_factory_git(
            ["launch", "--repo", str(self.repo), "--role", "researcher", "--spec", "調査", "--dry-run"],
            env_extra=mock_env,
            check=False,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("extraUsage", blocked.stderr)

        overridden = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "researcher", "--agent", "codex", "--spec", "調査", "--dry-run"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(overridden["profile"]["agent"], "codex")

    def test_worker_and_reviewer_followup_reuses_and_advances_dispatch_and_fresh_launch_releases_previous(self) -> None:
        run_factory_git(["start", "--repo", str(self.repo), "--task", "T-FU", "--title", "Polish release notes"])
        log_file = self.base / "orca_calls.jsonl"
        mock_env = create_mock_orca(
            self.base / "mock_bin_fu",
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"log = pathlib.Path({str(log_file)!r})\n"
            "seq = sum(1 for _ in log.open()) + 1 if log.exists() else 1\n"
            "argv = sys.argv[1:]\n"
            "with log.open('a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(argv) + '\\n')\n"
            "if argv[:2] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'ok', 'weekly': {'usedPercent': 10}}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif argv[:2] == ['orchestration', 'worker-start']:\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': f'disp_start_{seq}'}}))\n"
            "elif argv[:2] == ['orchestration', 'send']:\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': f'disp_fu_{seq}'}}))\n"
            "elif argv[:2] == ['orchestration', 'worker-release']:\n"
            "    print(json.dumps({'ok': True, 'result': {'processAction': 'already_released'}}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True, 'argv': argv}))\n",
        )

        # 1) Initial fresh worker and reviewer launches record per-role dispatch IDs
        w1 = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-FU", "--spec", "Initial impl"],
                env_extra=mock_env,
            ).stdout
        )
        r1 = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "reviewer", "--task", "T-FU", "--spec", "Initial review"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(tasks.get_task_dispatch(self.repo, "T-FU", "worker"), w1["dispatchId"])
        self.assertEqual(tasks.get_task_dispatch(self.repo, "T-FU", "reviewer"), r1["dispatchId"])

        # 2) First worker follow-up sends to w1 without re-injecting playbooks and advances stored dispatch ID
        fu1 = json.loads(
            run_factory_git(
                ["followup", "--repo", str(self.repo), "--role", "worker", "--task", "T-FU", "--spec", "Shrink heading font"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(fu1["targetDispatchId"], w1["dispatchId"])
        self.assertNotEqual(fu1["dispatchId"], w1["dispatchId"])
        self.assertEqual(tasks.get_task_dispatch(self.repo, "T-FU", "worker"), fu1["dispatchId"])
        fu1_body = Path(fu1["specFile"]).read_text(encoding="utf-8")
        self.assertEqual(fu1_body, "urw\nShrink heading font\n")
        self.assertNotIn("<playbook", fu1_body)

        # 3) Second consecutive worker follow-up automatically chains onto fu1's returned dispatch ID
        fu2 = json.loads(
            run_factory_git(
                ["followup", "--repo", str(self.repo), "--role", "worker", "--task", "T-FU", "--spec", "urw\nTrim subtitle"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(fu2["targetDispatchId"], fu1["dispatchId"])
        self.assertEqual(Path(fu2["specFile"]).read_text(encoding="utf-8"), "urw\nTrim subtitle\n")

        # 4) Reviewer follow-up sends to r1 with urr token and no playbook duplication
        rfu = json.loads(
            run_factory_git(
                ["followup", "--repo", str(self.repo), "--role", "reviewer", "--task", "T-FU", "--spec", "Verify P1 fix"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(rfu["targetDispatchId"], r1["dispatchId"])
        self.assertEqual(Path(rfu["specFile"]).read_text(encoding="utf-8"), "urr\nVerify P1 fix\n")

        # 5) Fresh worker launch releases the latest worker dispatch first and overwrites the stored ID
        w2 = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-FU", "--spec", "Redesign from scratch"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(w2["releasedPreviousDispatch"]["dispatchId"], fu2["dispatchId"])
        self.assertTrue(w2["releasedPreviousDispatch"]["released"])
        self.assertEqual(tasks.get_task_dispatch(self.repo, "T-FU", "worker"), w2["dispatchId"])
        # Reviewer dispatch remains untouched by worker replacement
        self.assertEqual(tasks.get_task_dispatch(self.repo, "T-FU", "reviewer"), rfu["dispatchId"])

        calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
        release_calls = [c for c in calls if c[:2] == ["orchestration", "worker-release"]]
        self.assertEqual(len(release_calls), 1)
        self.assertIn(fu2["dispatchId"], release_calls[0])

    def test_followup_rejects_missing_dispatch_wrong_token_send_failure_and_closed_task(self) -> None:
        run_factory_git(["start", "--repo", str(self.repo), "--task", "T-ERR", "--title", "Error cases"])

        # Missing previous dispatch
        no_disp = run_factory_git(
            ["followup", "--repo", str(self.repo), "--role", "worker", "--task", "T-ERR", "--spec", "Fix typo"],
            check=False,
        )
        self.assertNotEqual(no_disp.returncode, 0)
        self.assertIn("launch", no_disp.stderr)

        tasks.record_task_dispatch(self.repo, "T-ERR", "worker", "disp_existing")

        # Mismatched role token in spec
        bad_tok = run_factory_git(
            ["followup", "--repo", str(self.repo), "--role", "worker", "--task", "T-ERR", "--spec", "urr\nWrong role", "--dry-run"],
            check=False,
        )
        self.assertNotEqual(bad_tok.returncode, 0)
        self.assertIn("expected `worker`", bad_tok.stderr)

        # Failed `orca orchestration send` points caller to fresh `launch`
        fail_env = create_mock_orca(
            self.base / "mock_bin_fail",
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.stderr.write('dispatch_inactive\\n')\n"
            "sys.exit(1)\n",
        )
        send_fail = run_factory_git(
            ["followup", "--repo", str(self.repo), "--role", "worker", "--task", "T-ERR", "--spec", "Fix typo"],
            env_extra=fail_env,
            check=False,
        )
        self.assertNotEqual(send_fail.returncode, 0)
        self.assertIn("dispatch_inactive", send_fail.stderr)
        self.assertIn("launch", send_fail.stderr)

        # Closed task rejects follow-up
        run_factory_git(["close", "--repo", str(self.repo), "--task", "T-ERR", "--outcome", "discarded", "--force"])
        closed = run_factory_git(
            ["followup", "--repo", str(self.repo), "--role", "worker", "--task", "T-ERR", "--spec", "Too late", "--dry-run"],
            check=False,
        )
        self.assertNotEqual(closed.returncode, 0)
        self.assertIn("already `discarded`", closed.stderr)

    def test_task_lead_launch_with_task_records_dispatch_and_supports_followup(self) -> None:
        run_factory_git(["start", "--repo", str(self.repo), "--task", "T-LEAD", "--title", "Lead task"])
        mock_env = create_mock_orca(
            self.base / "mock_bin_lead_fu",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "argv = sys.argv[1:]\n"
            "if argv[:2] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'ok', 'weekly': {'usedPercent': 10}}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif argv[:2] == ['orchestration', 'worker-start']:\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': 'disp_lead_1'}}))\n"
            "elif argv[:2] == ['orchestration', 'send']:\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': 'disp_lead_2'}}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True}))\n",
        )

        lead = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "task-lead", "--task", "T-LEAD", "--spec", "アイコンを差し替えてレビューまで"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(tasks.get_task_dispatch(self.repo, "T-LEAD", "task-lead"), lead["dispatchId"])

        fu = json.loads(
            run_factory_git(
                ["followup", "--repo", str(self.repo), "--role", "task-lead", "--task", "T-LEAD", "--spec", "やっぱり色も変えて"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(fu["targetDispatchId"], "disp_lead_1")
        self.assertEqual(fu["dispatchId"], "disp_lead_2")
        self.assertEqual(Path(fu["specFile"]).read_text(encoding="utf-8"), "urt\nやっぱり色も変えて\n")

    def test_launch_spec_expands_factory_root_in_injected_playbooks(self) -> None:
        engine_root = str(layout.ENGINE_ROOT)
        for pb in ("ops/task-lead", "dev/review", "planning/issue", "planning/task-breakdown"):
            spec = launch._prepare_spec("urt", "Task body", [pb], None)
            self.assertNotIn(layout.FACTORY_ROOT_TOKEN, spec)
            self.assertIn(engine_root, spec)

        lead_spec = launch._prepare_spec("urt", "Task body", ["ops/task-lead"], None)
        self.assertIn(f"{engine_root}/bin/factory-git", lead_spec)

    def test_designer_launch_disables_default_keep_open_in_autonomy_auto_unless_requested(self) -> None:
        run_factory_git(["start", "--repo", str(self.repo), "--task", "T-DES", "--title", "Auto UI"])
        cfg = layout.load_config(self.repo)
        cfg["autonomy"] = "auto"
        layout.save_json(layout.config_path(self.repo), cfg)

        with clean_factory_env():
            auto_default = launch.launch_session(
                self.repo,
                role="designer",
                task_id="T-DES",
                spec_text="画面設計",
                dry_run=True,
            )
            auto_keep = launch.launch_session(
                self.repo,
                role="designer",
                task_id="T-DES",
                spec_text="画面設計",
                keep_open=True,
                dry_run=True,
            )

        self.assertFalse(auto_default["keepOpen"])
        self.assertNotIn("--keep-open", auto_default["command"])
        self.assertTrue(auto_keep["keepOpen"])
        self.assertIn("--keep-open", auto_keep["command"])

    def test_architect_defaults_to_dev_architecture_playbook_and_sandbox_launch_does_not_overwrite_dispatch(self) -> None:
        with clean_factory_env():
            arch = launch.launch_session(
                self.repo,
                role="architect",
                spec_text="設計検討",
                dry_run=True,
            )
        self.assertEqual(arch["playbooks"], ["dev/architecture"])

        run_factory_git(["start", "--repo", str(self.repo), "--task", "T-SB", "--title", "Sandbox review"])
        tasks.record_task_dispatch(self.repo, "T-SB", "reviewer", "disp_main_rev")
        run_factory_git(["sandbox", "create", "--repo", str(self.repo), "--task", "T-SB", "--name", "sandbox-probe"])
        sandboxes = tasks.load_sandboxes(self.repo)
        self.assertNotIn("sandbox-sandbox-", Path(sandboxes["sandbox-probe"]["worktreePath"]).name)

        mock_env = create_mock_orca(
            self.base / "mock_bin_sb",
            "#!/usr/bin/env python3\n"
            "import json\n"
            "print(json.dumps({'ok': True, 'result': {'dispatchId': 'disp_sb_rev'}}))\n",
        )
        sb_launch = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "reviewer", "--task", "T-SB", "--sandbox", "sandbox-probe", "--spec", "Verify"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertEqual(sb_launch["dispatchId"], "disp_sb_rev")
        # Sandbox reviewer dispatch must not overwrite the main task's follow-up dispatch
        self.assertEqual(tasks.get_task_dispatch(self.repo, "T-SB", "reviewer"), "disp_main_rev")


if __name__ == "__main__":
    unittest.main()
