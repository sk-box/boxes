"""Tests for `factory.review_pack` and `factory-git review-pack` CLI & Hook RBAC."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from factory import review_pack
from factory.policy import PolicyContext
from factory.policy.shell import check_shell

ROOT = Path(__file__).resolve().parent.parent


class ReviewPackGeneratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.pack_dir = Path(self._tmp.name) / "T-779-review"
        self.pack_dir.mkdir(parents=True)
        (self.pack_dir / "01-empty.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.pack_dir / "02-mobile-375.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.pack_dir / "flow.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
        (self.pack_dir / "flow.webm").write_bytes(b"\x1a\x45\xdf\xa3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_builds_viewer_from_manifest_with_video_and_xss_escaping(self) -> None:
        manifest = {
            "title": "UI <確認> パック",
            "summary": "要点 </script> 確認",
            "prUrl": "https://github.com/org/repo/pull/10",
            "previewUrls": [{"label": "通常一覧", "url": "https://app.localhost/items"}],
            "errors": {"console": 0, "http": 0, "note": "全操作エラーなし"},
            "items": [
                {
                    "kind": "video",
                    "title": "操作動画",
                    "note": "遷移確認",
                    "src": "flow.mp4",
                    "fallbackSrc": "flow.webm",
                },
                {
                    "kind": "image",
                    "title": "0件状態",
                    "tag": "Empty",
                    "note": "空表示が自然",
                    "src": "01-empty.png",
                },
                {
                    "kind": "image",
                    "title": "狭幅375px",
                    "tag": "Mobile",
                    "mobile": True,
                    "src": "02-mobile-375.png",
                },
            ],
        }
        (self.pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

        res = review_pack.build_review_pack(self.pack_dir)
        self.assertTrue(res["ok"])
        self.assertEqual(res["itemCount"], 3)
        self.assertEqual(res["videoCount"], 1)
        self.assertEqual(res["imageCount"], 2)

        html_text = Path(res["html"]).read_text(encoding="utf-8")
        self.assertIn("UI &lt;確認&gt; パック", html_text)
        self.assertIn("https://github.com/org/repo/pull/10", html_text)
        self.assertIn("https://app.localhost/items", html_text)
        self.assertIn("エラーなし (Console 0 / HTTP 0)", html_text)
        self.assertIn("flow.mp4", html_text)
        self.assertIn("flow.webm", html_text)
        self.assertNotIn("要点 </script>", html_text)
        self.assertIn("1枚表示", html_text)
        self.assertIn("一覧表示", html_text)

    def test_auto_discovers_media_and_groups_mp4_webm_without_manifest(self) -> None:
        res = review_pack.build_review_pack(
            self.pack_dir,
            title="自動検出テスト",
            preview_urls=["通常=https://app.localhost/list"],
        )
        self.assertEqual(res["itemCount"], 3)
        self.assertEqual(res["videoCount"], 1)
        self.assertEqual(res["imageCount"], 2)
        html_text = Path(res["html"]).read_text(encoding="utf-8")
        self.assertIn("自動検出テスト", html_text)
        self.assertIn('"fallbackSrc": "flow.webm"', html_text)
        self.assertIn('"mobile": true', html_text)

    def test_sections_manifest_renders_grouped_specs_checkpoints_empty_section_and_viewport_filter(self) -> None:
        manifest = {
            "title": "Issue #210 画面確認",
            "summary": "要点 3 点のみに絞って確認",
            "prUrl": "https://github.com/org/repo/pull/215",
            "previewUrls": [{"label": "実画面", "url": "http://localhost:3100/photos"}],
            "errors": {"console": 0, "http": 0},
            "sections": [
                {
                    "title": "区分絞り込みと後続ページ検索を追加",
                    "specs": [
                        "対象画面: /stores/[id]/photos",
                        "1回10ページで一時停止して「続きを検索」を表示",
                    ],
                    "items": [
                        {
                            "kind": "video",
                            "title": "絞り込み〜中断〜0件",
                            "checkPoint": "10ページ中断時の案内文言と「続きを検索」の分かりやすさ",
                            "tag": "操作動画",
                            "src": "flow.mp4",
                            "fallbackSrc": "flow.webm",
                            "mobile": False,
                        },
                        {
                            "kind": "image",
                            "title": "スマホ幅の一覧表示",
                            "checkPoint": "狭幅で絞り込みタブと画像グリッドが崩れないこと",
                            "tag": "Mobile",
                            "src": "02-mobile-375.png",
                            "mobile": True,
                        },
                    ],
                },
                {
                    "title": "API と共通部品の調整",
                    "specs": ["media.patch で区分のみ更新"],
                    "emptyNote": "画面変更なし（単体・統合テストで確認済み）",
                    "items": [],
                },
            ],
        }
        (self.pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

        res = review_pack.build_review_pack(self.pack_dir)
        self.assertTrue(res["ok"])
        self.assertEqual(res["sectionCount"], 2)
        self.assertEqual(res["itemCount"], 2)
        self.assertNotIn("warning", res)

        html_text = Path(res["html"]).read_text(encoding="utf-8")
        self.assertIn("区分絞り込みと後続ページ検索を追加", html_text)
        self.assertIn("10ページ中断時の案内文言と「続きを検索」の分かりやすさ", html_text)
        self.assertIn("画面変更なし（単体・統合テストで確認済み）", html_text)
        self.assertIn("flt-pc", html_text)
        self.assertIn("flt-mobile", html_text)
        self.assertIn("確認観点", html_text)

    def test_warns_when_media_item_count_exceeds_recommended_limit(self) -> None:
        items = []
        for i in range(11):
            fname = f"shot-{i:02d}.png"
            (self.pack_dir / fname).write_bytes(b"\x89PNG\r\n\x1a\n")
            items.append({"kind": "image", "title": f"状態 {i + 1}", "src": fname})
        (self.pack_dir / "manifest.json").write_text(json.dumps({"items": items}), encoding="utf-8")

        res = review_pack.build_review_pack(self.pack_dir)
        self.assertEqual(res["itemCount"], 11)
        self.assertIn("warning", res)
        self.assertIn("11 media items", res["warning"])

    def test_rejects_path_traversal_missing_file_and_git_repo_root(self) -> None:
        (self.pack_dir / "manifest.json").write_text(
            json.dumps({"items": [{"src": "../escape.png"}]}),
            encoding="utf-8",
        )
        with self.assertRaises(SystemExit) as ctx_esc:
            review_pack.build_review_pack(self.pack_dir)
        self.assertIn("relative", str(ctx_esc.exception))

        (self.pack_dir / "manifest.json").write_text(
            json.dumps({"items": [{"src": "missing.png"}]}),
            encoding="utf-8",
        )
        with self.assertRaises(SystemExit) as ctx_miss:
            review_pack.build_review_pack(self.pack_dir)
        self.assertIn("not found", str(ctx_miss.exception))

        git_dir = Path(self._tmp.name) / "fake-repo"
        (git_dir / ".git").mkdir(parents=True)
        (git_dir / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        with self.assertRaises(SystemExit) as ctx_git:
            review_pack.build_review_pack(git_dir)
        self.assertIn("git repository root", str(ctx_git.exception))

    def test_cli_invocation_and_hook_rbac_allow_all_review_roles(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "git_ops" / "factory_git.py"),
                "review-pack",
                str(self.pack_dir),
                "--title",
                "CLI検証",
                "--pr-url",
                "https://github.com/org/repo/pull/99",
                "--preview-url",
                "画面=https://app.localhost/ui",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        self.assertTrue(Path(out["html"]).is_file())

        repo_root = Path(self._tmp.name) / "repo"
        repo_root.mkdir()
        for role in ("researcher", "task-lead", "concierge", "designer", "reviewer"):
            ctx = PolicyContext(
                role=role,
                main_repo=repo_root,
                worktree_root=repo_root,
                allowed_root=repo_root,
                docs_dir=repo_root / ".factory" / "work",
                tmp_dir=Path("/tmp/factory/app"),
                scratch_dirs=(),
                protected_branches=("main",),
                cwd=str(repo_root),
            )
            err = check_shell(
                f"{ROOT}/bin/factory-git review-pack /tmp/factory/app/T-1-review",
                ctx,
            )
            self.assertIsNone(err, f"Role {role} should be allowed to run factory-git review-pack, got {err}")


if __name__ == "__main__":
    unittest.main()
