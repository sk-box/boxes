"""Shared test helpers and base TestCase for software-factory tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOOK = ROOT / "bin" / "factory-hook"
FGIT = ROOT / "bin" / "factory-git"

CONCIERGE = "concierge-session"
WORKER = "worker-session"
SIDE = "side-session"
GIT_AGENT = "git-session"


def _declare(repo: Path, token: str = "urc", session: str = CONCIERGE, env_extra: dict[str, str] | None = None) -> dict:
    """What a user or launcher does in a fresh tab: send the role token on a line of its own."""
    return _hook(
        "UserPromptSubmit",
        {"cwd": str(repo), "hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": token},
        env_extra=env_extra,
    )


def _git(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *cmd], cwd=str(cwd), capture_output=True, text=True, check=True)


def _fgit(args: list[str], check: bool = True, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "FACTORY_CODEX_TRUST": "0", "FACTORY_ORCA_LIVE": "0"}
    if env_extra:
        env.update(env_extra)
    return subprocess.run([str(FGIT), *args], capture_output=True, text=True, check=check, env=env)


def _hook(event: str, payload: dict, env_extra: dict[str, str] | None = None) -> dict:
    env = dict(os.environ)
    env["FACTORY_ORCA_LIVE"] = "0"
    if env_extra:
        env.update(env_extra)
    if not (env_extra and "ORCA_AGENT_SESSION_ID" in env_extra):
        env.pop("ORCA_AGENT_SESSION_ID", None)
    if not (env_extra and "ORCA_PANE_KEY" in env_extra):
        env.pop("ORCA_PANE_KEY", None)
    if "conversationId" not in payload and "session_id" not in payload:
        payload = {"session_id": CONCIERGE, **payload}
    res = subprocess.run([str(HOOK), event], input=json.dumps(payload), capture_output=True, text=True, env=env, check=True)
    return json.loads(res.stdout)


class FactoryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.repo = self.base / "app"
        self.repo.mkdir()
        _git(["init", "-b", "main"], self.repo)
        _git(["config", "user.email", "test@example.com"], self.repo)
        _git(["config", "user.name", "Test"], self.repo)
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "test_app.py").write_text(
            "import unittest\nfrom app import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(1, 2), 3)\n",
            encoding="utf-8",
        )
        _git(["add", "-A"], self.repo)
        _git(["commit", "-m", "init"], self.repo)
        _fgit(["init", str(self.repo), "--check", f"{sys.executable} -m unittest -q"])
        _declare(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()
