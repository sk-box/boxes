#!/usr/bin/env python3
"""Shell gate, redirect/heredoc, Markdown style, and inline visual policy tests."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import (
    CONCIERGE,
    GIT_AGENT,
    SIDE,
    WORKER,
    FactoryTestCase,
    _declare,
    _fgit,
    _hook,
)


class TestPolicyShellAndStyle(FactoryTestCase):
    def test_redirect_to_a_variable_path_and_heredocs(self) -> None:
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-8", "--title", "probe"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        bash_w = lambda cmd: _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}})
        scratch = os.path.realpath(f"/tmp/claude-{os.getuid()}") + "/p/s/scratchpad"
        self.assertEqual(bash_w(f"S={scratch}; P=$S/probe; echo x > $P/checks.log"), {})
        self.assertEqual(bash_w(f"O={self.repo}; echo x > $O/app.py")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(bash_w("echo x > $UNKNOWN_FACTORY_TEST_VAR/out.log"), {})

        bash_c = lambda cmd, sid=CONCIERGE: _hook("PreToolUse", {"cwd": str(self.repo), "session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}})
        self.assertEqual(bash_c("cat <<'EOF' > .factory/work/decisions/note.md\n> STEP 1\n> できた\nEOF"), {})
        self.assertEqual(bash_c("cat <<'EOF' > .factory/work/handoff.md\n> STEP 1\nEOF")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(bash_c('orca orchestration send --to dispatch:ctx_1 --subject hi --body "$(cat <<\'EOF\'\n> できた\nEOF\n)"'), {})
        self.assertEqual(bash_c("cat <<'EOF' > app.py\nhello\nEOF")["hookSpecificOutput"]["permissionDecision"], "deny")
        _declare(self.repo, "urg", GIT_AGENT)
        self.assertEqual(bash_c("echo $(git status 2>/dev/null)", GIT_AGENT), {})
        self.assertEqual(bash_c("((git status 2>/dev/null))", GIT_AGENT), {})
        self.assertEqual(bash_c("(echo x > app.py)")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_git_safety_tokens_quoted_redirects_and_heredoc_safety(self) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["protectedBranches"] = ["main"]
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        _declare(self.repo, "urg", GIT_AGENT)

        bash = lambda sid, cmd: _hook("PreToolUse", {"cwd": str(self.repo), "session_id": sid, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})["decision"]
        # git -C destructive & protected-branch push variants are all blocked
        for dangerous in (
            f"git -C {self.repo} reset --hard HEAD",
            f"git -C {self.repo} push --force origin feat",
            f"git -C {self.repo} clean -fdx",
            "git push",
            "git push origin HEAD:refs/heads/main",
            "git push origin +main",
        ):
            self.assertEqual(bash(GIT_AGENT, dangerous), "deny", dangerous)

        # Heredoc mentioning `git reset --hard` in its body is NOT false-positive blocked
        self.assertEqual(bash(GIT_AGENT, f"cat <<'EOF' > /tmp/factory/{self.repo.name}/note.md\nDo not run git reset --hard\nEOF"), "allow")

        # Quoted, no-space, and `&>` redirections are blocked by shlex-based policy
        for redir in (
            'echo pwn > "app.py"',
            'echo pwn > ".factory/sessions.json"',
            "echo pwn>app.py",
            "echo pwn &> app.py",
        ):
            self.assertEqual(bash(CONCIERGE, redir), "deny", redir)

    def test_markdown_bold_blocked_in_writes_patches_and_gh(self) -> None:
        _declare(self.repo, "urp", SIDE)
        _declare(self.repo, "urg", GIT_AGENT)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-BOLD", "--title", "No Bold"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        doc_path = str(self.repo / ".factory" / "work" / "active" / "T-BOLD" / "draft.md")

        def write_md(content: str, path: str = doc_path, sid: str = SIDE, cwd: Path = self.repo) -> dict:
            return _hook(
                "PreToolUse",
                {"cwd": str(cwd), "session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": path, "content": content}},
            )

        # Bold syntax (`**...**`, `***...***`, `__...__`) in Markdown is denied
        for bad in ("- **結論**：修正した\n", "ここは ***最重要*** です\n", "これは __強調__ です\n"):
            res = write_md(bad)
            self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "deny", f"should deny bold: {bad!r}")
            self.assertIn("[STYLE:", res["hookSpecificOutput"]["permissionDecisionReason"])

        # Legitimate non-bold Markdown syntax and code blocks are allowed
        safe_md = (
            "# タイトル\n\n"
            "- 項目: `**inline**` と `__inline__`\n"
            "- 対象パス: src/**/*.ts と *italic* と __init__\n"
            "- 数式: a ** b ** c\n\n"
            "***\n\n"
            "```python\n"
            "def f(**kwargs):\n"
            "    return 2 ** 3\n"
            "```\n"
        )
        self.assertEqual(write_md(safe_md), {})

        # Non-markdown files are unaffected
        self.assertEqual(write_md('s = "**not markdown**"\n', path=str(wt / "app.py"), sid=WORKER, cwd=wt), {})

        # Partial edit preserving existing bold in context is allowed; adding new bold is denied
        edit_keep = _hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "session_id": SIDE,
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": doc_path, "old_string": "**既存**\n古い文", "new_string": "**既存**\n新しい文"},
            },
        )
        self.assertEqual(edit_keep, {})
        edit_add = _hook(
            "PreToolUse",
            {
                "cwd": str(self.repo),
                "session_id": SIDE,
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": doc_path, "old_string": "古い文", "new_string": "**新規太字**の文"},
            },
        )
        self.assertEqual(edit_add["hookSpecificOutput"]["permissionDecision"], "deny")

        # `apply_patch` adding bold to Markdown is denied; plain text is allowed
        patch_bad = f"*** Begin Patch\n*** Add File: {doc_path}\n+# 見出し\n+- **NG**: 太字\n*** End Patch\n"
        patch_ok = f"*** Begin Patch\n*** Add File: {doc_path}\n+# 見出し\n+- OK: プレーン\n*** End Patch\n"
        r_pbad = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "apply_patch", "args": {"command": patch_bad}}})
        r_pok = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "apply_patch", "args": {"command": patch_ok}}})
        self.assertEqual(r_pbad["decision"], "deny")
        self.assertEqual(r_pok["decision"], "allow")

        # Shell heredoc writing bold to `.md` is denied
        r_hdoc = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "run_command", "args": {"CommandLine": f"cat <<'EOF' > {doc_path}\n**だめ**\nEOF"}}},
        )
        self.assertEqual(r_hdoc["decision"], "deny")

        # `gh pr/issue` body and body-file checks apply even to `git-operator`
        r_gh_body_bad = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": 'gh pr create --title "t" --body "## 概要\n- **変更点**: A"'}}},
        )
        self.assertEqual(r_gh_body_bad["decision"], "deny")
        self.assertIn("[STYLE:", r_gh_body_bad["reason"])

        r_gh_body_ok = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": 'gh pr create --title "t" --body "## 概要\n- 変更点: A"'}}},
        )
        self.assertEqual(r_gh_body_ok["decision"], "allow")

        body_bad_file = Path(f"/tmp/factory/{self.repo.name}/pr-bad.md")
        body_bad_file.parent.mkdir(parents=True, exist_ok=True)
        body_bad_file.write_text("## 背景\n**太字あり**\n", encoding="utf-8")
        r_gh_file_bad = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": f'gh issue create --title "t" --body-file "{body_bad_file}"'}}},
        )
        self.assertEqual(r_gh_file_bad["decision"], "deny")

        body_ok_file = Path(f"/tmp/factory/{self.repo.name}/pr-ok.md")
        body_ok_file.write_text("## 背景\n太字なし\n", encoding="utf-8")
        r_gh_file_ok = _hook(
            "PreToolUse",
            {"cwd": str(self.repo), "session_id": GIT_AGENT, "toolCall": {"name": "run_command", "args": {"CommandLine": f'gh issue create --title "t" --body-file "{body_ok_file}"'}}},
        )
        self.assertEqual(r_gh_file_ok["decision"], "allow")

    def test_orca_inline_visual_blocked_and_standalone_html_allowed(self) -> None:
        _declare(self.repo, "urc", CONCIERGE)
        _declare(self.repo, "urp", SIDE)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-V", "--title", "Visual"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)

        skill_path = "/Applications/Orca.app/Contents/Resources/native-chat-visuals/skills/orca-chat-visuals/SKILL.md"
        scratch_html = os.path.expanduser("~/Library/Application Support/orca/chat-scratch/sess-1/report.html")

        # Reading the inline-visual skill is denied across roles (including undeclared)
        for sid, cwd in ((CONCIERGE, self.repo), (SIDE, self.repo), (WORKER, wt), ("", self.repo)):
            res_r = _hook(
                "PreToolUse",
                {"cwd": str(cwd), "session_id": sid, "toolCall": {"name": "read_file", "args": {"Path": skill_path}}},
            )
            self.assertEqual(res_r["decision"], "deny")
            self.assertIn("[STYLE:", res_r["reason"])

        # Writing into Orca chat-scratch is denied across roles via write_file, apply_patch, and shell
        for sid, cwd in ((CONCIERGE, self.repo), (SIDE, self.repo), (WORKER, wt), ("", self.repo)):
            res_w = _hook(
                "PreToolUse",
                {"cwd": str(cwd), "session_id": sid, "toolCall": {"name": "write_file", "args": {"Path": scratch_html, "Content": "<h1>x</h1>"}}},
            )
            self.assertEqual(res_w["decision"], "deny")
            self.assertIn("[STYLE:", res_w["reason"])

        patch_bad = f"*** Begin Patch\n*** Add File: {scratch_html}\n+<h1>x</h1>\n*** End Patch\n"
        self.assertEqual(
            _hook("PreToolUse", {"cwd": str(self.repo), "session_id": CONCIERGE, "toolCall": {"name": "apply_patch", "args": {"command": patch_bad}}})["decision"],
            "deny",
        )

        for cmd in (
            f'cat "{skill_path}"',
            "printenv ORCA_CHAT_SCRATCH_DIR",
            'cat <<EOF > "$ORCA_CHAT_SCRATCH_DIR/report.html"\n<h1>x</h1>\nEOF',
            f'cp /tmp/a.html "{scratch_html}"',
            'python3 -c \'import os; open(os.environ["ORCA_CHAT_SCRATCH_DIR"] + "/a.html", "w").write("x")\'',
        ):
            r_sh = _hook(
                "PreToolUse",
                {"cwd": str(self.repo), "session_id": CONCIERGE, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
            )
            self.assertEqual(r_sh["decision"], "deny", f"should deny inline visual shell cmd: {cmd!r}")
            self.assertIn("[STYLE:", r_sh["reason"])

        # Standalone HTML files in `/tmp/factory/<repo>` (to share via filepath/URL) remain allowed
        tmp_html = f"/tmp/factory/{self.repo.name}/comparison.html"
        self.assertEqual(
            _hook(
                "PreToolUse",
                {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "write_file", "args": {"Path": tmp_html, "Content": "<h1>ok</h1>"}}},
            )["decision"],
            "allow",
        )

    def test_readonly_git_remote_gh_api_and_orca_task_update_note(self) -> None:
        _declare(self.repo, "urc", CONCIERGE)
        t = json.loads(_fgit(["start", "--repo", str(self.repo), "--task", "T-RO", "--title", "Readonly"]).stdout)
        wt = Path(t["worktreePath"])
        _declare(wt, "urw", WORKER)
        _declare(self.repo, "urr", SIDE)

        # Read-only `git remote` allowed; write subcommands still blocked
        for cmd in (
            "git remote",
            "git remote -v",
            "git remote --verbose",
            "git remote get-url origin",
            "git remote get-url --all origin",
            "git remote show -n origin",
        ):
            r = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "allow", f"should allow read-only git remote: {cmd!r}")

        for cmd in (
            "git remote add upstream https://example.com/repo.git",
            "git remote set-url origin https://example.com/repo.git",
            "git remote remove origin",
            "git remote -v add upstream https://example.com/repo.git",
            "git remote prune origin",
        ):
            r = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "deny", f"should deny write git remote: {cmd!r}")

        # Read-only `gh api` (GET/HEAD) allowed; POST/PATCH/DELETE, implicit POST via -f/-F/--input, and graphql blocked
        for cmd in (
            "gh api repos/org/repo/pulls/1/comments",
            "gh api repos/org/repo/issues/1/comments --paginate --jq '.[].body'",
            "gh api -X GET search/issues -f q='repo:org/repo is:open'",
            "gh api --method=HEAD repos/org/repo",
            "gh api -H 'Accept: application/vnd.github.v3.raw+json' repos/org/repo/contents/README.md",
        ):
            r = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "allow", f"should allow read-only gh api: {cmd!r}")

        for cmd in (
            "gh api repos/org/repo/issues/1/comments -f body='hi'",
            "gh api repos/org/repo/issues/1/comments -F body='hi'",
            "gh api -X POST repos/org/repo/issues",
            "gh api --method=DELETE repos/org/repo/issues/comments/1",
            "gh api -X PATCH repos/org/repo/pulls/1 -f title='x'",
            "gh api repos/org/repo/rulesets --input body.json",
            "gh api -X GET repos/org/repo/rulesets --input body.json",
            "gh api graphql -f query='query { viewer { login } }'",
            "gh api -X GET graphql",
            "gh api",
        ):
            r = _hook("PreToolUse", {"cwd": str(self.repo), "session_id": SIDE, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "deny", f"should deny non-readonly gh api: {cmd!r}")

        # `orca orchestration task-update`: passive `--note`/`--note-file` only; `--id`/`--status`/`--result`/`--run` stay blocked
        for cmd in (
            'orca orchestration task-update --from orca_session_id:abc --note "running tests"',
            'orca orchestration task-update --note="done step 1" --json',
            "orca orchestration task-update --note-file /tmp/note.txt",
        ):
            r = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "allow", f"should allow worker task-update --note: {cmd!r}")

        for cmd in (
            "orca orchestration task-update --id task_1 --status completed",
            'orca orchestration task-update --id task_1 --note "spoof"',
            'orca orchestration task-update --status failed --note "bad"',
            'orca orchestration task-update --status=completed --note="bad"',
            'orca orchestration task-update --result cancelled --note "bad"',
            'orca orchestration task-update --run run_1 --note "bad"',
            "orca orchestration task-update --from orca_session_id:abc",
        ):
            r = _hook("PreToolUse", {"cwd": str(wt), "session_id": WORKER, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(r["decision"], "deny", f"should deny mutating task-update for worker: {cmd!r}")


if __name__ == "__main__":
    unittest.main()
