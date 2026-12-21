#!/usr/bin/env python3
"""Software Factory CLI (`factory-git`).

Commands:
- init, start, finish, push, rebase, pr create|edit, close, status : deterministic repo & task lifecycle (`factory.tasks`)
- preview sync|url|env                                             : per-task port allocation & Caddy dynamic routing (`factory.preview`)
- sandbox create|list|rm|prune                                     : disposable verification sandbox worktrees (`factory.tasks`)
- launch, followup, quota                                          : model selection, Orca session launch, and same-context follow-up (`factory.launch`)
- close-session                                                    : close a kept-open Orca session tab
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from factory import launch, layout, tasks


def _dump(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_init(args: argparse.Namespace) -> int:
    _dump(
        tasks.init_repo(
            Path(args.repo),
            default_branch=args.default_branch,
            branch_prefix=args.branch_prefix,
            protected_branches=args.protected_branch,
            checks=args.check,
            work_dir=args.work_dir,
            autonomy=args.autonomy,
        )
    )
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    _dump(
        tasks.start_task(
            Path(args.repo),
            task_id=args.task,
            title=args.title,
            branch=args.branch,
            base_branch=args.base_branch,
            mode=args.mode,
            checks=args.check,
        )
    )
    return 0


def cmd_finish(args: argparse.Namespace) -> int:
    _dump(
        tasks.finish_task(
            Path(args.repo),
            task_id=args.task,
            message=args.message,
            checks_override=args.check,
        )
    )
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    _dump(
        tasks.push_task(
            Path(args.repo),
            task_id=args.task,
            remote=args.remote,
        )
    )
    return 0


def cmd_rebase(args: argparse.Namespace) -> int:
    _dump(
        tasks.rebase_task(
            Path(args.repo),
            task_id=args.task,
            onto=args.onto,
            remote=args.remote,
            fetch=not args.no_fetch,
        )
    )
    return 0


def cmd_pr_create(args: argparse.Namespace) -> int:
    _dump(
        tasks.create_pr_task(
            Path(args.repo),
            task_id=args.task,
            title=args.title,
            body_file=args.body_file,
            base=args.base,
            draft=args.draft,
            remote=args.remote,
            push=not args.no_push,
        )
    )
    return 0


def cmd_pr_edit(args: argparse.Namespace) -> int:
    _dump(
        tasks.edit_pr_task(
            Path(args.repo),
            task_id=args.task,
            title=args.title,
            body_file=args.body_file,
        )
    )
    return 0


def cmd_close(args: argparse.Namespace) -> int:
    code, result = tasks.close_task(
        Path(args.repo),
        task_id=args.task,
        outcome=args.outcome,
        into=args.into,
        pr=args.pr,
        merge_sha=args.merge_sha,
        keep_worktree=args.keep_worktree,
        force=args.force,
    )
    _dump(result)
    return code


def cmd_sandbox_create(args: argparse.Namespace) -> int:
    _dump(
        tasks.create_sandbox(
            Path(args.repo),
            name=args.name,
            task_id=args.task,
            ref=args.ref,
            mode=args.mode,
        )
    )
    return 0


def cmd_sandbox_list(args: argparse.Namespace) -> int:
    _dump(tasks.list_sandboxes(Path(args.repo)))
    return 0


def cmd_sandbox_rm(args: argparse.Namespace) -> int:
    _dump(tasks.remove_sandbox(Path(args.repo), name=args.name))
    return 0


def cmd_sandbox_prune(args: argparse.Namespace) -> int:
    _dump(tasks.prune_sandboxes(Path(args.repo)))
    return 0


def cmd_preview_sync(args: argparse.Namespace) -> int:
    _dump(tasks.sync_previews(Path(args.repo)))
    return 0


def cmd_preview_url(args: argparse.Namespace) -> int:
    res = tasks.get_task_preview_url(Path(args.repo), task_id=args.task, service=args.service)
    if args.raw:
        print(res.get("url") or "")
    else:
        _dump(res)
    return 0


def cmd_preview_env(args: argparse.Namespace) -> int:
    res = tasks.get_task_preview_env(Path(args.repo), task_id=args.task)
    if args.dotenv:
        sys.stdout.write(str(res.get("dotenv") or ""))
    else:
        _dump(res)
    return 0


def cmd_launch(args: argparse.Namespace) -> int:
    _dump(
        launch.launch_session(
            Path(args.repo),
            role=args.role,
            playbooks=args.playbook,
            task_id=args.task,
            title=args.title,
            spec_text=args.spec,
            spec_file=args.spec_file,
            discussion_context=args.discussion_context,
            agent=args.agent,
            model=args.model,
            effort=args.effort,
            worktree=args.worktree,
            sandbox=args.sandbox,
            keep_open=args.keep_open,
            dry_run=args.dry_run,
        )
    )
    return 0


def cmd_followup(args: argparse.Namespace) -> int:
    _dump(
        launch.followup_session(
            Path(args.repo),
            role=args.role,
            task_id=args.task,
            spec_text=args.spec,
            spec_file=args.spec_file,
            subject=args.subject,
            dispatch_id=args.dispatch,
            dry_run=args.dry_run,
        )
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    cfg = layout.load_config(repo)
    _dump(
        {
            "repo": str(repo),
            "autonomy": layout.autonomy_mode(cfg),
            "config": cfg,
            "docsDir": str(layout.docs_dir(repo, cfg)),
            "tasks": list(tasks.load_tasks(repo).values()),
        }
    )
    return 0


def cmd_quota(args: argparse.Namespace) -> int:
    _dump(launch.pick_worker_profile(tier=args.tier))
    return 0


def cmd_close_session(args: argparse.Namespace) -> int:
    """Close the tab of a session this caller started with `worker-start` (a discussion seat, a kept-open side).

    Orca only closes a worker whose Dispatch is still open. One that already reported is settled, so it is
    given an empty follow-up first and that follow-up is stopped. Only the session that started it can do this.
    """
    orca_bin = shutil.which("orca")
    if not orca_bin:
        raise SystemExit("`orca` CLI not found on PATH.")

    def stop(dispatch: str) -> dict[str, Any]:
        res = subprocess.run([orca_bin, "orchestration", "worker-stop", "--dispatch", dispatch, "--json"], capture_output=True, text=True, timeout=30)
        try:
            return json.loads(res.stdout).get("result", {})
        except json.JSONDecodeError:
            raise SystemExit(f"worker-stop failed: {(res.stderr or res.stdout).strip()[:300]}")

    out = stop(args.dispatch)
    if out.get("alreadySettled"):
        res = subprocess.run(
            [orca_bin, "orchestration", "send", "--to", f"dispatch:{args.dispatch}", "--subject", "close", "--body", "このあとすぐ閉じます。何もせずに待ってください。報告は不要です。", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        try:
            follow_up = json.loads(res.stdout)["result"]["dispatchId"]
        except (json.JSONDecodeError, KeyError):
            raise SystemExit(f"Could not reopen the session to close it: {(res.stderr or res.stdout).strip()[:300]}")
        out = stop(follow_up)
    _dump({"closed": out.get("processAction") == "closed_agent_terminal", "detail": out})
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="factory-git", description="Software Factory CLI")
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Wire hooks and exclude factory files via .git/info/exclude")
    p_init.add_argument("repo")
    p_init.add_argument("--default-branch", default="main")
    p_init.add_argument("--branch-prefix", default="factory/")
    p_init.add_argument("--protected-branch", action="append", default=[])
    p_init.add_argument("--check", action="append", default=[])
    p_init.add_argument("--work-dir", default=None, help="Document folder relative to repo or absolute (default: .factory/work)")
    p_init.add_argument("--autonomy", choices=tuple(sorted(layout.AUTONOMY_MODES)), default=None, help="Autonomy mode (`standard` default or `auto`)")
    p_init.set_defaults(func=cmd_init)

    p_start = sub.add_parser("start", help="Create isolated worktree for a task")
    p_start.add_argument("--repo", required=True)
    p_start.add_argument("--task", required=True)
    p_start.add_argument("--title", required=True)
    p_start.add_argument("--branch", default=None)
    p_start.add_argument("--base-branch", default=None)
    p_start.add_argument("--mode", choices=("local", "orca"), default="local")
    p_start.add_argument("--check", action="append", default=[])
    p_start.set_defaults(func=cmd_start)

    p_fin = sub.add_parser("finish", help="Run checks and commit on task branch (keeps worktree open for review)")
    p_fin.add_argument("--repo", required=True)
    p_fin.add_argument("--task", required=True)
    p_fin.add_argument("--message", default=None)
    p_fin.add_argument("--check", action="append", default=[])
    p_fin.set_defaults(func=cmd_finish)

    p_push = sub.add_parser("push", help="Push a task's feature branch from its isolated worktree under repo_lock")
    p_push.add_argument("--repo", required=True)
    p_push.add_argument("--task", required=True)
    p_push.add_argument("--remote", default="origin")
    p_push.set_defaults(func=cmd_push)

    p_reb = sub.add_parser("rebase", help="Rebase a task's branch inside its isolated worktree (auto-aborts on conflict)")
    p_reb.add_argument("--repo", required=True)
    p_reb.add_argument("--task", required=True)
    p_reb.add_argument("--onto", default=None)
    p_reb.add_argument("--remote", default="origin")
    p_reb.add_argument("--no-fetch", action="store_true")
    p_reb.set_defaults(func=cmd_rebase)

    p_pr = sub.add_parser("pr", help="Create or update a task-scoped pull request under repo_lock")
    pr_sub = p_pr.add_subparsers(dest="pr_command", required=True)

    p_pr_create = pr_sub.add_parser("create", help="Push the task branch (unless --no-push) and open a PR")
    p_pr_create.add_argument("--repo", required=True)
    p_pr_create.add_argument("--task", required=True)
    p_pr_create.add_argument("--title", default=None)
    p_pr_create.add_argument("--body-file", default=None)
    p_pr_create.add_argument("--base", default=None)
    p_pr_create.add_argument("--draft", action="store_true")
    p_pr_create.add_argument("--remote", default="origin")
    p_pr_create.add_argument("--no-push", action="store_true")
    p_pr_create.set_defaults(func=cmd_pr_create)

    p_pr_edit = pr_sub.add_parser("edit", help="Edit title/body of a task's PR")
    p_pr_edit.add_argument("--repo", required=True)
    p_pr_edit.add_argument("--task", required=True)
    p_pr_edit.add_argument("--title", default=None)
    p_pr_edit.add_argument("--body-file", default=None)
    p_pr_edit.set_defaults(func=cmd_pr_edit)

    p_cl = sub.add_parser("close", help="Close a task (merged-local, merged-pr, or discarded) and clean up worktree, branch, and active docs")
    p_cl.add_argument("--repo", required=True)
    p_cl.add_argument("--task", required=True)
    p_cl.add_argument("--outcome", choices=("merged-local", "merged-pr", "discarded"), required=True)
    p_cl.add_argument("--into", default=None)
    p_cl.add_argument("--pr", default=None)
    p_cl.add_argument("--merge-sha", default=None)
    p_cl.add_argument("--keep-worktree", action="store_true")
    p_cl.add_argument("--force", action="store_true", help="Proceed even when unmerged/uncommitted work would be lost")
    p_cl.set_defaults(func=cmd_close)

    p_sb = sub.add_parser("sandbox", help="Manage disposable verification sandbox worktrees")
    sb_sub = p_sb.add_subparsers(dest="sandbox_command", required=True)

    p_sb_create = sb_sub.add_parser("create", help="Create a disposable sandbox worktree")
    p_sb_create.add_argument("--repo", required=True)
    p_sb_create.add_argument("--name", default=None)
    sb_src = p_sb_create.add_mutually_exclusive_group()
    sb_src.add_argument("--task", default=None)
    sb_src.add_argument("--ref", default=None)
    p_sb_create.add_argument("--mode", choices=("local", "orca"), default="local")
    p_sb_create.set_defaults(func=cmd_sandbox_create)

    p_sb_list = sb_sub.add_parser("list", help="List registered sandbox worktrees")
    p_sb_list.add_argument("--repo", required=True)
    p_sb_list.set_defaults(func=cmd_sandbox_list)

    p_sb_rm = sb_sub.add_parser("rm", help="Immediately remove a sandbox worktree without safety prompts")
    p_sb_rm.add_argument("--repo", required=True)
    p_sb_rm.add_argument("--name", required=True)
    p_sb_rm.set_defaults(func=cmd_sandbox_rm)

    p_sb_prune = sb_sub.add_parser("prune", help="Remove all registered sandbox worktrees")
    p_sb_prune.add_argument("--repo", required=True)
    p_sb_prune.set_defaults(func=cmd_sandbox_prune)

    p_pv = sub.add_parser("preview", help="Manage per-task preview ports and Caddy dynamic routes")
    pv_sub = p_pv.add_subparsers(dest="preview_command", required=True)

    p_pv_sync = pv_sub.add_parser("sync", help="Idempotently resync active task routes with the host Caddy Admin API")
    p_pv_sync.add_argument("--repo", required=True)
    p_pv_sync.set_defaults(func=cmd_preview_sync)

    p_pv_url = pv_sub.add_parser("url", help="Show allocated Preview URL(s) for a task")
    p_pv_url.add_argument("--repo", required=True)
    p_pv_url.add_argument("--task", required=True)
    p_pv_url.add_argument("--service", default=None)
    p_pv_url.add_argument("--raw", action="store_true", help="Print only the selected URL string")
    p_pv_url.set_defaults(func=cmd_preview_url)

    p_pv_env = pv_sub.add_parser("env", help="Show allocated preview environment variables for a task")
    p_pv_env.add_argument("--repo", required=True)
    p_pv_env.add_argument("--task", required=True)
    p_pv_env.add_argument("--dotenv", action="store_true", help="Print in .env KEY=VALUE format")
    p_pv_env.set_defaults(func=cmd_preview_env)

    p_la = sub.add_parser("launch", help="Launch a visible Orca session with Role × Playbook separation")
    p_la.add_argument("--repo", required=True)
    p_la.add_argument("--role", choices=("task-lead", "researcher", "planner", "architect", "designer", "worker", "reviewer"), required=True)
    p_la.add_argument("--playbook", action="append", default=[], help="Playbook(s) under playbooks/<category>/<name>.md (short name or category/name, e.g. dev/frontend, design/ui-design, review, issue)")
    p_la.add_argument("--task", default=None)
    p_la.add_argument("--title", default=None)
    p_la.add_argument("--spec-file", default=None)
    p_la.add_argument("--spec", default=None)
    p_la.add_argument("--discussion-context", default=None, help="File path or text of prior context (required for --playbook discussion)")
    p_la.add_argument("--agent", default=None)
    p_la.add_argument("--model", default=None)
    p_la.add_argument("--effort", default=None)
    p_la.add_argument("--worktree", default=None, help="Explicit Orca --worktree value (e.g. current, id:..., path:...)")
    p_la.add_argument("--sandbox", default=None, help="Registered sandbox name from .factory/sandboxes.json")
    p_la.add_argument("--keep-open", action="store_true")
    p_la.add_argument("--dry-run", action="store_true", help="Write spec and print command without invoking orca")
    p_la.set_defaults(func=cmd_launch)

    p_fu = sub.add_parser("followup", help="Send a same-context follow-up to an existing task-lead, worker, or reviewer dispatch")
    p_fu.add_argument("--repo", required=True)
    p_fu.add_argument("--role", choices=("task-lead", "worker", "reviewer"), required=True)
    p_fu.add_argument("--task", required=True)
    p_fu.add_argument("--subject", default=None)
    p_fu.add_argument("--spec-file", default=None)
    p_fu.add_argument("--spec", default=None)
    p_fu.add_argument("--dispatch", default=None, help="Explicit dispatchId override (defaults to .factory/tasks.json dispatches.<role>)")
    p_fu.add_argument("--dry-run", action="store_true", help="Write body file and print command without invoking orca")
    p_fu.set_defaults(func=cmd_followup)

    p_st = sub.add_parser("status", help="Show factory config and tasks")
    p_st.add_argument("--repo", required=True)
    p_st.set_defaults(func=cmd_status)

    p_q = sub.add_parser("quota", help="Inspect Orca rateLimits and show recommended worker & reviewer flags")
    p_q.add_argument("--tier", choices=tuple(launch.MODEL_TIERS.keys()), default=launch.DEFAULT_TIER)
    p_q.set_defaults(func=cmd_quota)

    p_cs = sub.add_parser("close-session", help="Close the tab of a session you started with worker-start")
    p_cs.add_argument("--dispatch", required=True)
    p_cs.set_defaults(func=cmd_close_session)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
