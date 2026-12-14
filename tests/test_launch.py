#!/usr/bin/env python3
"""Session launcher, quota/vendor selection, and override tests."""

from __future__ import annotations

import json
import os
import stat
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    FactoryTestCase,
    _declare,
    _fgit,
    _hook,
)

from factory import launch


class TestLaunch(FactoryTestCase):
    def test_launch_handles_tokens_discussion_context_and_opposite_vendor_reviewer(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-L1", "--title", "Add search"]).stdout)

        # Create a mock `orca` CLI on PATH to test end-to-end launch execution
        mock_bin = self.base / "mock_bin"
        mock_bin.mkdir()
        mock_orca = mock_bin / "orca"
        mock_orca.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'ok', 'weekly': {'usedPercent': 10}}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif '--json' not in sys.argv:\n"
            "    print('Started worker (plain text without --json)')\n"
            "else:\n"
            "    print(json.dumps({'ok': True, 'argv': sys.argv[1:]}))\n",
            encoding="utf-8",
        )
        mock_orca.chmod(mock_orca.stat().st_mode | stat.S_IXUSR)
        mock_env = {"PATH": f"{mock_bin}:{os.environ['PATH']}", "FACTORY_ORCA_LIVE": "1"}

        # 1. Worker launch prepends `urw`, passes `--json`, and records workerAgent=claude in tasks.json
        w_out = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--spec", "Implement search"], env_extra=mock_env).stdout
        )
        self.assertEqual(w_out["token"], "urw")
        self.assertEqual(w_out["profile"]["agent"], "claude")
        self.assertTrue(Path(w_out["specFile"]).read_text(encoding="utf-8").startswith("urw\n"))
        self.assertIn("--json", w_out["orca"]["argv"])
        self.assertIn(f"path:{t['worktreePath']}", w_out["orca"]["argv"])

        # 2. Review launch uses `--role reviewer` (`urr`, default `dev/review`) and automatically picks opposite vendor (codex)
        r_out = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "reviewer", "--task", "T-L1", "--spec", "Review search"], env_extra=mock_env).stdout
        )
        self.assertEqual(r_out["token"], "urr")
        self.assertEqual(r_out["playbooks"], ["dev/review"])
        self.assertEqual(r_out["profile"]["agent"], "codex")
        self.assertEqual(r_out["title"], "レビュー：Add search")
        r_spec = Path(r_out["specFile"]).read_text(encoding="utf-8")
        self.assertTrue(r_spec.startswith('urr\n<playbook name="dev/review">\n# 独立レビュー'))
        self.assertIn("</playbook>\n\nReview search", r_spec)

        # External PR review works with `--role reviewer` even without `--task`,
        # and a spec heading like `# 独立レビュー依頼：...` must NOT suppress playbook injection by substring match
        ext_rev = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "reviewer", "--title", "PR#697", "--spec", "# 独立レビュー依頼：PR#697\n外部PR確認", "--dry-run"]).stdout
        )
        self.assertEqual(ext_rev["token"], "urr")
        self.assertEqual(ext_rev["playbooks"], ["dev/review"])
        self.assertEqual(ext_rev["title"], "レビュー：PR#697")
        self.assertEqual(ext_rev["worktree"], "current")
        self.assertTrue(ext_rev["spec"].startswith('urr\n<playbook name="dev/review">\n# 独立レビュー'))
        self.assertIn("</playbook>\n\n# 独立レビュー依頼：PR#697", ext_rev["spec"])

        # 3. Discussion seat requires --discussion-context (>= 10 chars) and injects `playbooks/planning/discussion.md` + `## ここまでの経緯` + `--keep-open`
        bad_disc = _fgit(["launch", "--repo", str(self.repo), "--role", "planner", "--playbook", "discussion", "--title", "DB設計", "--spec", "テーブル分離", "--dry-run"], check=False)
        self.assertNotEqual(bad_disc.returncode, 0)
        self.assertIn("--discussion-context", bad_disc.stderr)

        good_disc = json.loads(
            _fgit(
                [
                    "launch",
                    "--repo",
                    str(self.repo),
                    "--role",
                    "planner",
                    "--playbook",
                    "discussion",
                    "--title",
                    "DB設計",
                    "--discussion-context",
                    "窓口で2往復議論。本題はsourceテーブル分離の是非。",
                    "--spec",
                    "## 決まっていないこと\nテーブル分離",
                    "--dry-run",
                ]
            ).stdout
        )
        self.assertEqual(good_disc["token"], "urp")
        self.assertEqual(good_disc["playbooks"], ["planning/discussion"])
        self.assertTrue(good_disc["keepOpen"])
        self.assertEqual(good_disc["title"], "議論：DB設計")
        self.assertTrue(good_disc["spec"].startswith('urp\n<playbook name="planning/discussion">\n# 議論の席'))
        self.assertIn("## ここまでの経緯", good_disc["spec"])
        self.assertIn("--keep-open", good_disc["command"])

        # 4. Resident git-operator launch uses `urg`, attaches `ops/git-ops` playbook, and `--keep-open`
        g_out = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "git-operator", "--dry-run"]).stdout)
        self.assertEqual(g_out["token"], "urg")
        self.assertEqual(g_out["playbooks"], ["ops/git-ops"])
        self.assertTrue(g_out["keepOpen"])
        self.assertTrue(g_out["spec"].startswith('urg\n<playbook name="ops/git-ops">\n# Git / GitHub オペレーション'))

        # 5. Category-qualified and short playbook names both work (worker FE/BE/bugfix + architect architecture)
        fe_out = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--playbook", "dev/frontend", "--spec", "UI実装", "--dry-run"]).stdout)
        self.assertEqual(fe_out["playbooks"], ["dev/frontend"])
        self.assertTrue(fe_out["spec"].startswith('urw\n<playbook name="dev/frontend">\n# フロントエンド実装'))
        bf_out = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--playbook", "bugfix", "--spec", "不具合修正", "--dry-run"]).stdout)
        self.assertEqual(bf_out["playbooks"], ["dev/bugfix"])
        self.assertTrue(bf_out["spec"].startswith('urw\n<playbook name="dev/bugfix">\n# バグ修正'))
        arch_out = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "architect", "--playbook", "architecture", "--spec", "設計", "--dry-run"]).stdout)
        self.assertEqual(arch_out["token"], "ura")
        self.assertEqual(arch_out["playbooks"], ["dev/architecture"])
        self.assertTrue(arch_out["spec"].startswith('ura\n<playbook name="dev/architecture">\n# 技術設計'))

        # 6. Unknown playbook fails clearly
        bad_pb = _fgit(["launch", "--repo", str(self.repo), "--role", "worker", "--task", "T-L1", "--playbook", "nonexistent", "--spec", "x", "--dry-run"], check=False)
        self.assertNotEqual(bad_pb.returncode, 0)
        self.assertIn("Unknown playbook", bad_pb.stderr)

    def test_quota_defaults_to_claude_and_picks_opposite_vendor_reviewer(self) -> None:
        q1 = launch.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 20}}, "codex": {"status": "ok", "weekly": {"usedPercent": 5}}})
        self.assertEqual(q1["recommended"]["agent"], "claude")
        self.assertEqual(q1["recommended"]["model"], "claude-opus-5-5")
        self.assertEqual(q1["reviewer"]["agent"], "codex")
        self.assertIn("--agent codex", q1["reviewerFlags"])
        self.assertFalse(q1["askUser"])

        q2 = launch.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 90}}, "codex": {"status": "ok", "weekly": {"usedPercent": 15}}})
        self.assertEqual(q2["recommended"]["agent"], "codex")
        self.assertEqual(q2["recommended"]["model"], "gpt-6-astra")
        self.assertEqual(q2["reviewer"]["agent"], "codex")
        self.assertFalse(q2["askUser"])

        q2b = launch.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 20}}, "codex": {"status": "ok", "weekly": {"usedPercent": 90}}})
        self.assertEqual(q2b["recommended"]["agent"], "claude")
        self.assertEqual(q2b["reviewer"]["agent"], "claude")

        q3 = launch.pick_worker_profile({"claude": {"status": "ok", "weekly": {"usedPercent": 90}}, "codex": {"status": "ok", "weekly": {"usedPercent": 88}}})
        self.assertTrue(q3["askUser"])

    def test_resident_git_launch_registers_and_antigravity_prereg_declares(self) -> None:
        mock_bin = self.base / "mock_bin_git"
        mock_bin.mkdir()
        mock_orca = mock_bin / "orca"
        mock_orca.write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            "if sys.argv[1:3] == ['agent', 'list']:\n"
            "    print(json.dumps({'result': {'agents': [{'orcaSessionId': 'orca-git-live'}]}}))\n"
            "elif sys.argv[1:3] == ['account', 'list']:\n"
            "    print(json.dumps({'result': {'rateLimits': {'claude': {'status': 'error'}, 'codex': {'status': 'ok', 'weekly': {'usedPercent': 10}}}}}))\n"
            "elif '--json' not in sys.argv:\n"
            "    print('Started git worker (plain text without --json)')\n"
            "else:\n"
            "    print(json.dumps({'result': {'dispatchId': 'disp-auto-1', 'sessionId': 'structworker_1'}}))\n",
            encoding="utf-8",
        )
        mock_orca.chmod(mock_orca.stat().st_mode | stat.S_IXUSR)
        menv = {"PATH": f"{mock_bin}:{os.environ['PATH']}", "FACTORY_ORCA_LIVE": "1"}

        # Unavailable provider (claude=error) is NOT selected as reviewer
        q = json.loads(_fgit(["quota"], env_extra=menv).stdout)
        self.assertEqual(q["recommended"]["agent"], "codex")
        self.assertEqual(q["reviewer"]["agent"], "codex")

        # `launch --role git-operator` automatically registers git-agent.json and git-agent does NOT prematurely report closed
        gl = json.loads(_fgit(["launch", "--repo", str(self.repo), "--role", "git-operator"], env_extra=menv).stdout)
        self.assertEqual(gl["registered"]["dispatchId"], "disp-auto-1")
        ga_before = json.loads(_fgit(["git-agent", "--repo", str(self.repo)], env_extra=menv).stdout)
        self.assertIsNotNone(ga_before["gitAgent"])

        # Pre-registered Antigravity git session runs `declare()` on first PreInvocation and backfills orcaSessionId
        tp = self.base / "git_t.jsonl"
        tp.write_text(json.dumps({"type": "USER_INPUT", "content": "urg\n待機"}) + "\n", encoding="utf-8")
        pi = _hook("PreInvocation", {"cwd": str(self.repo), "conversationId": "agy-git-1", "transcriptPath": str(tp)}, {**menv, "ORCA_AGENT_SESSION_ID": "orca-git-live"})
        self.assertTrue(pi.get("injectSteps"))
        ga_after = json.loads((self.repo / ".factory" / "git-agent.json").read_text(encoding="utf-8"))
        self.assertEqual(ga_after["orcaSessionId"], "orca-git-live")

        # Stale git-agent.json is always removed when a new concierge declares `urc` even if sessions.json was cleared
        (self.repo / ".factory" / "sessions.json").write_text("{}\n", encoding="utf-8")
        _declare(self.repo, "urc", "fresh-concierge")
        self.assertFalse((self.repo / ".factory" / "git-agent.json").exists())

    def test_launch_supports_model_effort_and_worktree_overrides(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-OPT", "--title", "opts"]).stdout)

        # 1. Explicit --model and --effort override defaults
        o1 = json.loads(
            _fgit([
                "launch", "--repo", str(self.repo), "--role", "architect",
                "--agent", "claude", "--model", "claude-sonnet-4-6", "--effort", "medium",
                "--spec", "Investigate", "--dry-run",
            ]).stdout
        )
        self.assertEqual(o1["profile"], {"agent": "claude", "model": "claude-sonnet-4-6", "effort": "medium"})
        self.assertIn("--model", o1["command"])
        self.assertIn("claude-sonnet-4-6", o1["command"])
        self.assertIn("--effort", o1["command"])
        self.assertIn("medium", o1["command"])
        self.assertIn("--json", o1["command"])

        # 2. Non-default agent (e.g. antigravity) without --model omits both --model and --effort
        o2 = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "architect", "--agent", "antigravity", "--spec", "Investigate", "--dry-run"]).stdout
        )
        self.assertEqual(o2["profile"], {"agent": "antigravity"})
        self.assertNotIn("--model", o2["command"])
        self.assertNotIn("--effort", o2["command"])

        # 3. --effort without --model on a non-default agent fails clearly instead of producing an invalid orca command
        bad_eff = _fgit(
            ["launch", "--repo", str(self.repo), "--role", "architect", "--agent", "antigravity", "--effort", "high", "--spec", "Investigate", "--dry-run"],
            check=False,
        )
        self.assertNotEqual(bad_eff.returncode, 0)
        self.assertIn("--model", bad_eff.stderr)

        # 4. --agent antigravity with both --model and --effort passes both
        o3 = json.loads(
            _fgit([
                "launch", "--repo", str(self.repo), "--role", "architect",
                "--agent", "antigravity", "--model", "gemini-4-neon", "--effort", "high",
                "--spec", "Investigate", "--dry-run",
            ]).stdout
        )
        self.assertEqual(o3["profile"], {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})
        self.assertIn("--model", o3["command"])
        self.assertIn("--effort", o3["command"])

        # 5. --role architect/planner with --task resolves that task's worktree; explicit --worktree overrides it
        o4 = json.loads(
            _fgit(["launch", "--repo", str(self.repo), "--role", "architect", "--task", "T-OPT", "--spec", "Inspect task wt", "--dry-run"]).stdout
        )
        self.assertEqual(o4["worktree"], f"path:{t['worktreePath']}")

        o5 = json.loads(
            _fgit([
                "launch", "--repo", str(self.repo), "--role", "planner", "--playbook", "discussion",
                "--task", "T-OPT", "--worktree", "id:custom-wt-1",
                "--discussion-context", "十分な長さの議論の事前経緯です。",
                "--spec", "論点", "--dry-run",
            ]).stdout
        )
        self.assertEqual(o5["worktree"], "id:custom-wt-1")


if __name__ == "__main__":
    unittest.main()
