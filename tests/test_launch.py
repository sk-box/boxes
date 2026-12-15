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

from factory import launch, tasks


class QuotaProfileSelectionTests(unittest.TestCase):
    """Worker defaults to Claude Opus 5.5 high, switches at >= 85%, and picks an opposite-vendor reviewer when healthy."""

    def test_defaults_to_claude_worker_and_opposite_vendor_codex_reviewer(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 20}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 5}},
            }
        )

        self.assertEqual(result["recommended"]["agent"], "claude")
        self.assertEqual(result["recommended"]["model"], "claude-opus-5-5")
        self.assertEqual(result["reviewer"]["agent"], "codex")
        self.assertIn("--agent codex", result["reviewerFlags"])
        self.assertFalse(result["askUser"])

    def test_switches_worker_and_reviewer_to_codex_when_claude_reaches_threshold(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 90}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 15}},
            }
        )

        self.assertEqual(result["recommended"]["agent"], "codex")
        self.assertEqual(result["recommended"]["model"], "gpt-6-astra")
        self.assertEqual(result["reviewer"]["agent"], "codex")
        self.assertFalse(result["askUser"])

    def test_falls_back_reviewer_to_claude_when_codex_reaches_threshold(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 20}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 90}},
            }
        )

        self.assertEqual(result["recommended"]["agent"], "claude")
        self.assertEqual(result["reviewer"]["agent"], "claude")
        self.assertFalse(result["askUser"])

    def test_asks_user_when_both_vendors_reach_threshold(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "weekly": {"usedPercent": 90}},
                "codex": {"status": "ok", "weekly": {"usedPercent": 88}},
            }
        )

        self.assertTrue(result["askUser"])

    def test_unavailable_vendor_is_not_selected_as_worker_or_reviewer(self) -> None:
        result = launch.pick_worker_profile(
            {
                "claude": {"status": "error"},
                "codex": {"status": "ok", "weekly": {"usedPercent": 10}},
            }
        )

        self.assertEqual(result["recommended"]["agent"], "codex")
        self.assertEqual(result["reviewer"]["agent"], "codex")

    def test_exhausted_claude_switches_to_codex_with_extra_usage_or_remaining_quota(self) -> None:
        with_extra = launch.pick_worker_profile(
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
        self.assertEqual(with_extra["recommended"]["agent"], "codex")
        self.assertEqual(with_extra["reviewer"]["agent"], "codex")
        self.assertFalse(with_extra["askUser"])

        no_extra_but_alive = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "session": {"usedPercent": 100}, "extraUsage": None},
                "codex": {"status": "ok", "session": {"usedPercent": 90}, "extraUsage": None},
            }
        )
        self.assertEqual(no_extra_but_alive["recommended"]["agent"], "codex")
        self.assertEqual(no_extra_but_alive["reviewer"]["agent"], "codex")
        self.assertTrue(no_extra_but_alive["askUser"])

        opposite_with_extra = launch.pick_worker_profile(
            {
                "claude": {"status": "ok", "session": {"usedPercent": 20}},
                "codex": {
                    "status": "ok",
                    "session": {"usedPercent": 100},
                    "extraUsage": {"enabled": True, "balance": 500, "unlimited": False},
                },
            }
        )
        self.assertEqual(opposite_with_extra["recommended"]["agent"], "claude")
        self.assertEqual(opposite_with_extra["reviewer"]["agent"], "codex")
        self.assertFalse(opposite_with_extra["askUser"])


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
        self.assertEqual(ext_rev["title"], "レビュー：PR#697")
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
        self.assertEqual(good_disc["title"], "議論：DB設計")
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
                title="Issue：既存タイトル",
                spec_text="# Issue の建て方・書き方\n本文",
                dry_run=True,
            )

        self.assertEqual(out["token"], "urp")
        self.assertEqual(out["playbooks"], ["planning/issue"])
        self.assertEqual(out["title"], "Issue：検索改善")
        self.assertFalse(out["keepOpen"])
        self.assertTrue(out["spec"].startswith('urp\n<playbook name="planning/issue">\n# Issue の建て方・書き方'))
        self.assertIn("分ける実益があるときだけ分割する", out["spec"])
        self.assertIn("背景：検索が遅い", out["spec"])

        self.assertEqual(dedup["title"], "Issue：既存タイトル")
        self.assertEqual(dedup["spec"].count("# Issue の建て方・書き方"), 1)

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
                title="デザイン：既存",
                spec_text="本文",
                dry_run=True,
            )

        self.assertEqual(out["token"], "urd")
        self.assertEqual(out["playbooks"], ["design/ui-design"])
        self.assertEqual(out["title"], "デザイン：Add search")
        self.assertTrue(out["keepOpen"])
        self.assertTrue(out["spec"].startswith('urd\n<playbook name="design/ui-design">\n# UI デザイン'))
        self.assertIn("一次資料：共有図", out["spec"])
        self.assertEqual(prefixed["title"], "デザイン：既存")

    def test_git_operator_category_and_short_playbooks_resolve_and_unknown_playbook_fails(self) -> None:
        with clean_factory_env():
            git_out = launch.launch_session(self.repo, role="git-operator", dry_run=True)
            fe_out = launch.launch_session(
                self.repo, role="worker", task_id="T-L1", playbooks=["dev/frontend"], spec_text="UI実装", dry_run=True
            )
            bf_out = launch.launch_session(
                self.repo, role="worker", task_id="T-L1", playbooks=["bugfix"], spec_text="不具合修正", dry_run=True
            )
            arch_out = launch.launch_session(
                self.repo, role="architect", playbooks=["architecture"], spec_text="設計", dry_run=True
            )

        self.assertEqual(git_out["token"], "urg")
        self.assertEqual(git_out["playbooks"], ["ops/git-ops"])
        self.assertTrue(git_out["keepOpen"])
        self.assertTrue(git_out["spec"].startswith('urg\n<playbook name="ops/git-ops">\n# Git / GitHub オペレーション'))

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
        self.assertIn("Unknown playbook", str(bad_pb.exception))

    def test_task_lead_and_one_shot_git_operator_launch_options(self) -> None:
        with clean_factory_env():
            lead = launch.launch_session(
                self.repo,
                role="task-lead",
                task_id="T-L1",
                title="検索改善",
                spec_text="Issue #10 を設計からPR作成まで進める",
                dry_run=True,
            )
            ephemeral_git = launch.launch_session(
                self.repo,
                role="git-operator",
                task_id="T-L1",
                title="finish と PR 作成",
                spec_text="factory-git finish と PR 作成を実行して結果を返す",
                dry_run=True,
            )

        self.assertEqual(lead["token"], "urt")
        self.assertEqual(lead["playbooks"], ["ops/task-lead"])
        self.assertEqual(lead["title"], "タスクリード：検索改善")
        self.assertEqual(lead["worktree"], "current")
        self.assertFalse(lead["keepOpen"])
        self.assertEqual(lead["profile"]["effort"], "high")
        self.assertTrue(lead["spec"].startswith('urt\n<playbook name="ops/task-lead">\n# タスク実行監督'))

        self.assertEqual(ephemeral_git["token"], "urg")
        self.assertEqual(ephemeral_git["playbooks"], ["ops/git-ops"])
        self.assertEqual(ephemeral_git["title"], "Git：finish と PR 作成")
        self.assertEqual(ephemeral_git["worktree"], "current")
        self.assertTrue(ephemeral_git["ephemeral"])
        self.assertFalse(ephemeral_git["keepOpen"])
        self.assertNotIn("--keep-open", ephemeral_git["command"])
        self.assertEqual(ephemeral_git["profile"]["effort"], "medium")

        with clean_factory_env():
            w = launch.launch_session(self.repo, role="worker", task_id="T-L1", spec_text="実装", dry_run=True)
            a = launch.launch_session(self.repo, role="architect", title="DB設計", spec_text="調査", dry_run=True)
            p = launch.launch_session(self.repo, role="planner", title="切り分け", spec_text="整理", dry_run=True)
        self.assertEqual(w["title"], "実装：Add search")
        self.assertEqual(a["title"], "設計：DB設計")
        self.assertEqual(p["title"], "計画：切り分け")

    def test_model_effort_and_worktree_overrides(self) -> None:
        with clean_factory_env():
            explicit = launch.launch_session(
                self.repo,
                role="architect",
                agent="claude",
                model="claude-sonnet-4-6",
                effort="medium",
                spec_text="Investigate",
                dry_run=True,
            )
            non_default_no_model = launch.launch_session(
                self.repo,
                role="architect",
                agent="antigravity",
                spec_text="Investigate",
                dry_run=True,
            )
            non_default_with_both = launch.launch_session(
                self.repo,
                role="architect",
                agent="antigravity",
                model="gemini-4-neon",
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

        self.assertEqual(explicit["profile"], {"agent": "claude", "model": "claude-sonnet-4-6", "effort": "medium"})
        self.assertIn("--model", explicit["command"])
        self.assertIn("claude-sonnet-4-6", explicit["command"])
        self.assertIn("--effort", explicit["command"])
        self.assertIn("medium", explicit["command"])
        self.assertIn("--json", explicit["command"])

        self.assertEqual(non_default_no_model["profile"], {"agent": "antigravity"})
        self.assertNotIn("--model", non_default_no_model["command"])
        self.assertNotIn("--effort", non_default_no_model["command"])

        self.assertEqual(
            non_default_with_both["profile"],
            {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
        )
        self.assertIn("--model", non_default_with_both["command"])
        self.assertIn("--effort", non_default_with_both["command"])

        self.assertEqual(task_wt["worktree"], f"path:{self.task['worktreePath']}")
        self.assertEqual(override_wt["worktree"], "id:custom-wt-1")

        with clean_factory_env():
            with self.assertRaises(SystemExit) as bad_effort:
                launch.launch_session(
                    self.repo,
                    role="architect",
                    agent="antigravity",
                    effort="high",
                    spec_text="Investigate",
                    dry_run=True,
                )
        self.assertIn("--model", str(bad_effort.exception))

    def test_git_operator_defaults_to_medium_effort_while_judgment_roles_stay_high(self) -> None:
        with clean_factory_env():
            git_default = launch.launch_session(self.repo, role="git-operator", dry_run=True)
            git_codex = launch.launch_session(self.repo, role="git-operator", agent="codex", dry_run=True)
            git_override = launch.launch_session(self.repo, role="git-operator", effort="high", dry_run=True)
            git_no_model = launch.launch_session(self.repo, role="git-operator", agent="antigravity", dry_run=True)
            judgment_launches = [
                ("planner", launch.launch_session(self.repo, role="planner", spec_text="起票", dry_run=True)),
                ("architect", launch.launch_session(self.repo, role="architect", spec_text="設計", dry_run=True)),
                ("designer", launch.launch_session(self.repo, role="designer", task_id="T-L1", spec_text="画面", dry_run=True)),
                ("worker", launch.launch_session(self.repo, role="worker", task_id="T-L1", spec_text="実装", dry_run=True)),
                ("reviewer", launch.launch_session(self.repo, role="reviewer", task_id="T-L1", spec_text="確認", dry_run=True)),
            ]

        self.assertEqual(git_default["profile"]["effort"], "medium")
        self.assertEqual(git_codex["profile"]["effort"], "medium")
        self.assertEqual(git_override["profile"]["effort"], "high")
        self.assertEqual(git_no_model["profile"], {"agent": "antigravity"})
        self.assertNotIn("--effort", git_no_model["command"])

        for role_name, out in judgment_launches:
            with self.subTest(role=role_name):
                self.assertEqual(out["profile"]["effort"], "high")


class LaunchCliIntegrationTests(unittest.TestCase):
    """End-to-end `factory-git launch`, `quota`, and `git-agent` CLI behavior against a mock `orca` binary."""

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
        self.assertEqual(r_out["title"], "レビュー：Add search")
        r_spec = Path(r_out["specFile"]).read_text(encoding="utf-8")
        self.assertTrue(r_spec.startswith('urr\n<playbook name="dev/review">\n# 独立レビュー'))
        self.assertIn("</playbook>\n\nReview search", r_spec)

    def test_resident_git_operator_launch_auto_registers_and_quota_cli_skips_errored_vendor(self) -> None:
        mock_env = create_mock_orca(
            self.base / "mock_bin_git",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['agent', 'list']:\n"
            "    print(json.dumps({'result': {'agents': [{'orcaSessionId': 'orca-git-live'}]}}))\n"
            "elif sys.argv[1:3] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'error'}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif '--json' not in sys.argv:\n"
            "    print('Started git worker (plain text without --json)')\n"
            "else:\n"
            "    print(json.dumps({'result': {'dispatchId': 'disp-auto-1', 'sessionId': 'structworker_1'}}))\n",
        )

        quota_out = json.loads(run_factory_git(["quota"], env_extra=mock_env).stdout)
        self.assertEqual(quota_out["recommended"]["agent"], "codex")
        self.assertEqual(quota_out["reviewer"]["agent"], "codex")

        launch_out = json.loads(
            run_factory_git(["launch", "--repo", str(self.repo), "--role", "git-operator"], env_extra=mock_env).stdout
        )
        self.assertEqual(launch_out["registered"]["dispatchId"], "disp-auto-1")

        git_agent_out = json.loads(
            run_factory_git(["git-agent", "--repo", str(self.repo)], env_extra=mock_env).stdout
        )
        self.assertIsNotNone(git_agent_out["gitAgent"])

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

    def test_one_shot_git_operator_does_not_overwrite_resident_git_agent_json(self) -> None:
        mock_env = create_mock_orca(
            self.base / "mock_bin_ephemeral_git",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "argv = sys.argv[1:]\n"
            "if argv[:2] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'ok', 'weekly': {'usedPercent': 10}}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif argv[:2] == ['orchestration', 'worker-start']:\n"
            "    is_resident = '--keep-open' in argv\n"
            "    did = 'ctx_resident' if is_resident else 'ctx_oneshot'\n"
            "    sid = 'sess_resident' if is_resident else 'sess_oneshot'\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': did, 'orcaSessionId': sid}}))\n"
            "elif argv[:2] == ['agent', 'list']:\n"
            "    print(json.dumps({'result': {'agents': [{'orcaSessionId': 'sess_resident'}, {'orcaSessionId': 'sess_oneshot'}]}}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True}))\n",
        )

        run_factory_git(["launch", "--repo", str(self.repo), "--role", "git-operator"], env_extra=mock_env)
        oneshot = json.loads(
            run_factory_git(
                ["launch", "--repo", str(self.repo), "--role", "git-operator", "--title", "start worktree", "--spec", "worktree作成"],
                env_extra=mock_env,
            ).stdout
        )
        self.assertTrue(oneshot["ephemeral"])
        self.assertTrue(oneshot["registered"]["ephemeral"])

        ga = json.loads((self.repo / ".factory" / "git-agent.json").read_text(encoding="utf-8"))
        self.assertEqual(ga["dispatchId"], "ctx_resident")
        stored_sessions = json.loads((self.repo / ".factory" / "sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(stored_sessions["sess_oneshot"]["role"], "git-operator")
        self.assertTrue(stored_sessions["sess_oneshot"]["ephemeral"])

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


if __name__ == "__main__":
    unittest.main()
