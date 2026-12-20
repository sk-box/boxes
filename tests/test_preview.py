#!/usr/bin/env python3
"""Executable specifications for per-task port allocation, `.factory/preview.env`, and Caddy Admin API integration."""

from __future__ import annotations

import concurrent.futures
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from urllib import parse as urlparse

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from unittest import mock

from helpers import (
    clean_factory_env,
    cleanup_factory_tmp,
    init_factory_repo,
    make_temp_repo_root,
    run_factory_git,
    run_git,
)

from factory import launch, preview, tasks


def _find_free_port_range(count: int = 25, start_hint: int = 22000, end_limit: int = 58000) -> tuple[int, int]:
    """Find a contiguous `[start, start + count - 1]` range where EVERY port in the range is free."""
    for base in range(start_hint, end_limit - count, count + 5):
        all_free = True
        for p in range(base, base + count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", p))
            except OSError:
                all_free = False
                break
            finally:
                sock.close()
        if all_free:
            return base, base + count - 1
    raise RuntimeError("Could not find a contiguous free port range for test execution.")


def _unused_port() -> int:
    """Return a localhost port that is immediately closed (unreachable)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class MockCaddyAdminServer:
    """In-memory Caddy v2 Admin API mock matching real Caddy semantics (including 409 on PUT existing dict key)."""

    def __init__(self, initial_config: Optional[dict[str, Any]] = None) -> None:
        self.lock = threading.Lock()
        self.config: dict[str, Any] = copy.deepcopy(initial_config) if initial_config is not None else {}
        self.requests: list[tuple[str, str]] = []
        self.fail_route_writes_after: Optional[int] = None
        self.route_write_fail_status: int = 500
        self.fail_server_put_status: Optional[int] = None
        self.fail_id_get_status: Optional[int] = None
        self.fail_deletes: bool = False
        self.truncate_delete_response: bool = False
        self.route_write_delay_seconds: float = 0.0
        self.truncate_post_response: bool = False
        self._route_write_count = 0
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.base_url: str = ""

    def reset(self, new_config: Optional[dict[str, Any]] = None) -> None:
        with self.lock:
            self.config = copy.deepcopy(new_config) if new_config is not None else {}
            self.fail_route_writes_after = None
            self.route_write_fail_status = 500
            self.fail_server_put_status = None
            self.fail_id_get_status = None
            self.fail_deletes = False
            self.truncate_delete_response = False
            self.route_write_delay_seconds = 0.0
            self.truncate_post_response = False
            self._route_write_count = 0

    def _find_by_id(self, node: Any, target_id: str) -> Optional[tuple[Any, Any, Any]]:
        """Return `(parent, key_or_index, obj)` for the object carrying `@id == target_id`."""
        if isinstance(node, dict):
            if node.get("@id") == target_id:
                return None, None, node
            for k, v in node.items():
                if isinstance(v, dict) and v.get("@id") == target_id:
                    return node, k, v
                found = self._find_by_id(v, target_id)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                if isinstance(item, dict) and item.get("@id") == target_id:
                    return node, idx, item
                found = self._find_by_id(item, target_id)
                if found is not None:
                    return found
        return None

    def all_routes(self) -> list[dict[str, Any]]:
        with self.lock:
            servers = self.config.get("apps", {}).get("http", {}).get("servers", {})
            out: list[dict[str, Any]] = []
            for srv in servers.values():
                if isinstance(srv, dict) and isinstance(srv.get("routes"), list):
                    out.extend(copy.deepcopy(srv["routes"]))
            return out

    def servers_snapshot(self) -> dict[str, Any]:
        with self.lock:
            return copy.deepcopy(self.config.get("apps", {}).get("http", {}).get("servers", {}))

    def _should_fail_route_write(self) -> bool:
        if self.fail_route_writes_after is None:
            return False
        self._route_write_count += 1
        return self._route_write_count > self.fail_route_writes_after

    def start(self) -> "MockCaddyAdminServer":
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _read_json(self) -> Any:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0:
                    return None
                raw = self.rfile.read(length).decode("utf-8")
                return json.loads(raw)

            def _send(self, code: int, body: Any = None) -> None:
                self.send_response(code)
                if body is not None:
                    payload = json.dumps(body).encode("utf-8")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def _traverse(self, parts: list[str]) -> tuple[bool, Any]:
                cur: Any = parent.config
                for seg in parts:
                    if isinstance(cur, dict) and seg in cur:
                        cur = cur[seg]
                    elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
                        cur = cur[int(seg)]
                    else:
                        return False, None
                return True, cur

            def do_GET(self) -> None:
                path = urlparse.urlsplit(self.path).path
                with parent.lock:
                    parent.requests.append(("GET", path))
                    if path == "/config/" or path == "/config":
                        self._send(200, parent.config)
                        return
                    if path.startswith("/config/"):
                        parts = [urlparse.unquote(p) for p in path[len("/config/") :].strip("/").split("/") if p]
                        ok, val = self._traverse(parts)
                        if not ok:
                            self._send(404, {"error": "invalid traversal path"})
                            return
                        self._send(200, val)
                        return
                    if path.startswith("/id/"):
                        if parent.fail_id_get_status is not None:
                            self._send(parent.fail_id_get_status, {"error": "simulated id get failure"})
                            return
                        rid = urlparse.unquote(path[len("/id/") :].strip("/"))
                        found = parent._find_by_id(parent.config, rid)
                        if found is None:
                            self._send(400, {"error": f"unknown object ID '{rid}'"})
                            return
                        self._send(200, found[2])
                        return
                    self._send(404, {"error": "not found"})

            def do_POST(self) -> None:
                path = urlparse.urlsplit(self.path).path
                body = self._read_json()
                delay = 0.0
                with parent.lock:
                    parent.requests.append(("POST", path))
                    if path == "/load":
                        parent.config = body if isinstance(body, dict) else {}
                        self._send(200)
                        return
                    if path.startswith("/config/"):
                        parts = [urlparse.unquote(p) for p in path[len("/config/") :].strip("/").split("/") if p]
                        if parts and parts[-1] == "routes" and parent._should_fail_route_write():
                            self._send(parent.route_write_fail_status, {"error": "simulated route write failure"})
                            return
                        ok, target = self._traverse(parts)
                        if not ok:
                            self._send(404, {"error": "invalid traversal path"})
                            return
                        if isinstance(target, list):
                            target.append(body)
                            delay = parent.route_write_delay_seconds if (parts and parts[-1] == "routes") else 0.0
                            truncate = parent.truncate_post_response and (parts and parts[-1] == "routes")
                        else:
                            self._send(400, {"error": "POST target is not a list"})
                            return
                    else:
                        self._send(404, {"error": "not found"})
                        return
                if delay > 0:
                    time.sleep(delay)
                if truncate:
                    try:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"{")
                        self.wfile.flush()
                        self.close_connection = True
                    except OSError:
                        pass
                    return
                try:
                    self._send(200)
                except OSError:
                    pass

            def do_PUT(self) -> None:
                path = urlparse.urlsplit(self.path).path
                body = self._read_json()
                delay = 0.0
                with parent.lock:
                    parent.requests.append(("PUT", path))
                    if path.startswith("/config/"):
                        parts = [urlparse.unquote(p) for p in path[len("/config/") :].strip("/").split("/") if p]
                        if len(parts) >= 2 and parts[-2] == "routes" and parent._should_fail_route_write():
                            self._send(parent.route_write_fail_status, {"error": "simulated route write failure"})
                            return
                        if len(parts) == 4 and parts[:3] == ["apps", "http", "servers"] and parent.fail_server_put_status is not None:
                            self._send(parent.fail_server_put_status, {"error": "simulated server put failure"})
                            return
                        if not parts:
                            parent.config = body
                            self._send(200)
                            return
                        ok, container = self._traverse(parts[:-1])
                        if not ok:
                            self._send(404, {"error": "invalid traversal path"})
                            return
                        last = parts[-1]
                        if isinstance(container, dict):
                            # Real Caddy Admin API returns 409 Conflict when PUT targets an already-existing dict key.
                            if last in container:
                                self._send(409, {"error": f"key already exists: {last}"})
                                return
                            container[last] = body
                            self._send(200)
                            return
                        if isinstance(container, list) and last.isdigit():
                            idx = int(last)
                            container.insert(idx, body)
                            delay = parent.route_write_delay_seconds if (len(parts) >= 2 and parts[-2] == "routes") else 0.0
                        else:
                            self._send(400, {"error": "invalid PUT target"})
                            return
                    else:
                        self._send(404, {"error": "not found"})
                        return
                if delay > 0:
                    time.sleep(delay)
                try:
                    self._send(200)
                except OSError:
                    pass

            def do_PATCH(self) -> None:
                path = urlparse.urlsplit(self.path).path
                body = self._read_json()
                with parent.lock:
                    parent.requests.append(("PATCH", path))
                    if path.startswith("/config/"):
                        parts = [urlparse.unquote(p) for p in path[len("/config/") :].strip("/").split("/") if p]
                        if not parts:
                            parent.config = body
                            self._send(200)
                            return
                        ok, container = self._traverse(parts[:-1])
                        if not ok:
                            self._send(404, {"error": "invalid traversal path"})
                            return
                        last = parts[-1]
                        if isinstance(container, dict) and last in container:
                            container[last] = body
                            self._send(200)
                            return
                        self._send(404, {"error": "PATCH target does not exist"})
                        return
                    if path.startswith("/id/"):
                        if parent._should_fail_route_write():
                            self._send(500, {"error": "simulated route patch failure"})
                            return
                        rid = urlparse.unquote(path[len("/id/") :].strip("/"))
                        found = parent._find_by_id(parent.config, rid)
                        if found is None:
                            self._send(400, {"error": f"unknown object ID '{rid}'"})
                            return
                        container, key, _ = found
                        if container is None:
                            parent.config = body
                        else:
                            container[key] = body
                        self._send(200)
                        return
                    self._send(404, {"error": "not found"})

            def do_DELETE(self) -> None:
                path = urlparse.urlsplit(self.path).path
                with parent.lock:
                    parent.requests.append(("DELETE", path))
                    if path.startswith("/id/"):
                        if parent.fail_deletes:
                            self._send(503, {"error": "simulated delete 503"})
                            return
                        rid = urlparse.unquote(path[len("/id/") :].strip("/"))
                        found = parent._find_by_id(parent.config, rid)
                        if found is None:
                            self._send(400, {"error": f"unknown object ID '{rid}'"})
                            return
                        container, key, _ = found
                        if isinstance(container, list):
                            container.pop(key)
                        elif isinstance(container, dict):
                            container.pop(key, None)
                        if parent.truncate_delete_response:
                            parent.truncate_delete_response = False
                            try:
                                self.send_response(200)
                                self.send_header("Content-Type", "application/json")
                                self.send_header("Content-Length", "2")
                                self.end_headers()
                                self.wfile.write(b"{")
                                self.wfile.flush()
                                self.close_connection = True
                            except OSError:
                                pass
                            return
                        self._send(200)
                        return
                    self._send(404, {"error": "not found"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None


class PreviewLifecycleTests(unittest.TestCase):
    """Per-task port allocation, `.factory/preview.env`, Caddy dynamic routing, sync, fallback, and launch handoff."""

    def setUp(self) -> None:
        self._tmp, self.base, repo_path = make_temp_repo_root()
        self.repo = init_factory_repo(repo_path)

    def tearDown(self) -> None:
        cleanup_factory_tmp(self.repo)
        self._tmp.cleanup()

    def _set_preview_config(self, preview_cfg: dict[str, Any]) -> None:
        cfg_path = self.repo / "factory.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["preview"] = preview_cfg
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    def test_repo_without_preview_config_remains_unchanged_and_never_requires_caddy(self) -> None:
        started = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "NO-PV", "--title", "plain"]).stdout)
        wt = Path(started["worktreePath"])

        self.assertNotIn("preview", started)
        self.assertFalse((wt / ".factory" / "preview.env").exists())

        synced = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertFalse(synced["enabled"])
        self.assertEqual(synced["synced"], [])

        with clean_factory_env():
            launched = launch.launch_session(self.repo, role="worker", task_id="NO-PV", spec_text="Implement feature", dry_run=True)
        self.assertNotIn("preview", launched)
        self.assertNotIn("## Preview 環境", launched["spec"])

        closed = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "NO-PV", "--outcome", "discarded", "--force"]).stdout
        )
        self.assertNotIn("previewCleanup", closed)

    def test_concurrent_starts_allocate_unique_ports_skip_live_listeners_and_keep_git_clean(self) -> None:
        # Also verify Caddy bootstrap when `apps.http.servers` already exists as `{}` (PUT must target child key to avoid 409)
        caddy = MockCaddyAdminServer({"apps": {"http": {"servers": {}}}}).start()
        self.addCleanup(caddy.stop)

        web_start, web_end = _find_free_port_range(count=25, start_hint=23000)
        api_start, api_end = _find_free_port_range(count=25, start_hint=web_end + 50)

        # Occupy the first free port in `web_start..web_end` with a real listening socket so allocator must skip it
        occupied_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        occupied_port = None
        for cand in range(web_start, web_end + 1):
            try:
                occupied_sock.bind(("127.0.0.1", cand))
                occupied_sock.listen(1)
                occupied_port = cand
                break
            except OSError:
                continue
        self.assertIsNotNone(occupied_port)
        self.addCleanup(occupied_sock.close)

        self._set_preview_config(
            {
                "domain": "demo.localhost",
                "adminUrl": caddy.base_url,
                "services": {
                    "web": {"env": "PORT", "portRange": [web_start, web_end]},
                    "api": {"env": "API_PORT", "portRange": [api_start, api_end]},
                },
            }
        )

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futs = [
                pool.submit(
                    run_factory_git,
                    ["start", "--repo", str(self.repo), "--task", f"T-P{i}", "--title", f"Task {i}"],
                )
                for i in range(1, 4)
            ]
            started = [json.loads(f.result().stdout) for f in futs]

        web_ports = [t["preview"]["ports"]["web"] for t in started]
        api_ports = [t["preview"]["ports"]["api"] for t in started]
        self.assertEqual(len(set(web_ports)), 3, f"duplicate web ports: {web_ports}")
        self.assertEqual(len(set(api_ports)), 3, f"duplicate api ports: {api_ports}")
        self.assertNotIn(occupied_port, web_ports)

        for t in started:
            tid = t["taskId"]
            wt = Path(t["worktreePath"])
            env_file = wt / ".factory" / "preview.env"
            self.assertTrue(env_file.is_file())
            env_text = env_file.read_text(encoding="utf-8")
            self.assertIn(f"PORT={t['preview']['ports']['web']}", env_text)
            self.assertIn(f"API_PORT={t['preview']['ports']['api']}", env_text)
            self.assertIn(f"PREVIEW_URL=https://{tid.lower()}.demo.localhost", env_text)
            self.assertIn(f"PREVIEW_API_URL=https://api-{tid.lower()}.demo.localhost", env_text)
            self.assertEqual(run_git(["status", "--short", "-uall"], wt).stdout.strip(), "")

        # Verify `finish` never commits `.factory/preview.env`
        t1 = started[0]
        wt1 = Path(t1["worktreePath"])
        (wt1 / "app.py").write_text("def add(a, b):\n    return a + b\n# preview ok\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", t1["taskId"]])
        committed = run_git(["show", "--name-only", "--pretty=format:", "HEAD"], wt1).stdout.splitlines()
        self.assertEqual(committed, ["app.py"])

    def test_host_collision_is_rejected_before_worktree_creation_and_route_ids_stay_unique(self) -> None:
        # Route IDs for task IDs that sanitize to the same slug (`x/1` vs `x-1`) or same repo basename in different paths remain distinct
        self.assertNotEqual(
            preview.build_route_id(Path("/tmp/a/demo"), "x/1", "web"),
            preview.build_route_id(Path("/tmp/a/demo"), "x-1", "web"),
        )
        self.assertNotEqual(
            preview.build_route_id(Path("/tmp/a/app"), "T1", "web"),
            preview.build_route_id(Path("/tmp/b/app"), "T1", "web"),
        )

        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        web_start, web_end = _find_free_port_range(count=20, start_hint=24000)
        api_start, api_end = _find_free_port_range(count=20, start_hint=web_end + 50)
        self._set_preview_config(
            {
                "domain": "demo.localhost",
                "adminUrl": caddy.base_url,
                "services": {
                    "web": {"env": "PORT", "portRange": [web_start, web_end]},
                    "api": {"env": "API_PORT", "portRange": [api_start, api_end]},
                },
            }
        )

        run_factory_git(["start", "--repo", str(self.repo), "--task", "abc", "--title", "First"])
        # Task `api-abc`'s `web` host (`api-abc.demo.localhost`) collides with task `abc`'s `api` host
        colliding = run_factory_git(
            ["start", "--repo", str(self.repo), "--task", "api-abc", "--title", "Second"],
            check=False,
        )
        self.assertNotEqual(colliding.returncode, 0)
        self.assertIn("host collision", colliding.stderr)
        self.assertNotIn("api-abc", tasks.load_tasks(self.repo))
        # No stray worktree or branch left behind for `api-abc`
        wt_parent = self.repo.parent / f"{self.repo.name}-worktrees"
        self.assertFalse(any("api-abc" in p.name for p in wt_parent.iterdir()))
        self.assertNotIn("api-abc", run_git(["branch", "--list"], self.repo).stdout)

    def test_start_failure_rolls_back_worktree_branch_and_partial_caddy_routes(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        web_start, web_end = _find_free_port_range(count=10, start_hint=25000)
        api_start, api_end = _find_free_port_range(count=10, start_hint=web_end + 50)
        self._set_preview_config(
            {
                "domain": "strict.localhost",
                "adminUrl": caddy.base_url,
                "requireProxy": True,
                "services": {
                    "web": {"env": "PORT", "portRange": [web_start, web_end]},
                    "api": {"env": "API_PORT", "portRange": [api_start, api_end]},
                },
            }
        )

        # Allow 1st route write (`web`) to succeed and fail 2nd route write (`api`) -> must roll back route 1, worktree, and branch
        caddy.fail_route_writes_after = 1
        failed = run_factory_git(
            ["start", "--repo", str(self.repo), "--task", "ROLL-1", "--title", "Same Title"],
            check=False,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(caddy.all_routes(), [])
        self.assertNotIn("ROLL-1", tasks.load_tasks(self.repo))
        wt_parent = self.repo.parent / f"{self.repo.name}-worktrees"
        self.assertFalse(wt_parent.exists() and any("ROLL-1" in p.name for p in wt_parent.iterdir()))
        self.assertNotIn("ROLL-1", run_git(["branch", "--list"], self.repo).stdout)

        # Retrying with the exact same task ID and title succeeds cleanly once Caddy recovers
        caddy.fail_route_writes_after = None
        recovered = json.loads(
            run_factory_git(["start", "--repo", str(self.repo), "--task", "ROLL-1", "--title", "Same Title"]).stdout
        )
        self.assertEqual(recovered["preview"]["proxyStatus"], "active")
        self.assertEqual(len(caddy.all_routes()), 2)

    def test_caddy_route_lifecycle_shares_existing_server_syncs_idempotently_and_cleans_on_close(self) -> None:
        existing_route = {
            "@id": "existing-site",
            "match": [{"host": ["other.localhost"]}],
            "handle": [{"handler": "static_response", "body": "existing"}],
        }
        initial_caddy = {
            "apps": {
                "http": {
                    "servers": {
                        "srv0": {
                            "listen": [":443"],
                            "routes": [existing_route],
                        }
                    }
                }
            }
        }
        caddy = MockCaddyAdminServer(initial_caddy).start()
        self.addCleanup(caddy.stop)

        port_start, port_end = _find_free_port_range(count=15, start_hint=26000)
        self._set_preview_config(
            {
                "domain": "plusone.localhost",
                "adminUrl": caddy.base_url,
                "services": {
                    "web": {"env": "PORT", "portRange": [port_start, port_end]},
                },
            }
        )

        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "issue-726", "--title", "AIO guidance"]).stdout)
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "voice-memo", "--title", "Voice memo"]).stdout)

        # Shared existing `srv0` (same `:443` listen) is reused without clobbering existing routes
        self.assertEqual(t1["preview"]["serverName"], "srv0")
        self.assertEqual(t1["preview"]["proxyStatus"], "active")
        self.assertEqual(t1["preview"]["url"], "https://issue-726.plusone.localhost")
        self.assertEqual(t2["preview"]["url"], "https://voice-memo.plusone.localhost")

        routes = caddy.all_routes()
        route_ids = [r.get("@id") for r in routes]
        rid1 = t1["preview"]["services"]["web"]["routeId"]
        rid2 = t2["preview"]["services"]["web"]["routeId"]
        self.assertIn("existing-site", route_ids)
        self.assertIn(rid1, route_ids)
        self.assertIn(rid2, route_ids)
        self.assertLess(route_ids.index(rid1), route_ids.index("existing-site"))
        r1_obj = next(r for r in routes if r.get("@id") == rid1)
        self.assertEqual(r1_obj["match"], [{"host": ["issue-726.plusone.localhost"]}])
        self.assertEqual(r1_obj["handle"][0]["upstreams"], [{"dial": f"127.0.0.1:{t1['preview']['ports']['web']}"}])
        self.assertTrue(r1_obj["terminal"])

        # CLI `preview url` and `preview env` return expected JSON and plain/dotenv forms
        url_json = json.loads(run_factory_git(["preview", "url", "--repo", str(self.repo), "--task", "issue-726"]).stdout)
        self.assertEqual(url_json["url"], "https://issue-726.plusone.localhost")
        url_raw = run_factory_git(["preview", "url", "--repo", str(self.repo), "--task", "issue-726", "--raw"]).stdout.strip()
        self.assertEqual(url_raw, "https://issue-726.plusone.localhost")

        env_json = json.loads(run_factory_git(["preview", "env", "--repo", str(self.repo), "--task", "issue-726"]).stdout)
        self.assertEqual(env_json["env"]["PORT"], str(t1["preview"]["ports"]["web"]))
        self.assertEqual(env_json["env"]["PREVIEW_URL"], "https://issue-726.plusone.localhost")
        dotenv_out = run_factory_git(["preview", "env", "--repo", str(self.repo), "--task", "issue-726", "--dotenv"]).stdout
        self.assertIn(f"PORT={t1['preview']['ports']['web']}\n", dotenv_out)

        # Simulate Caddy restart -> `preview sync` restores active tasks idempotently
        caddy.reset({})
        self.assertEqual(caddy.all_routes(), [])

        sync1 = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(sync1["proxyStatus"], "active")
        self.assertEqual({item["taskId"] for item in sync1["synced"]}, {"issue-726", "voice-memo"})
        self.assertEqual(len(caddy.all_routes()), 2)

        sync2 = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(len(sync2["synced"]), 2)
        self.assertEqual(len(caddy.all_routes()), 2)
        self.assertEqual(
            tasks.load_tasks(self.repo)["issue-726"]["preview"]["ports"]["web"],
            t1["preview"]["ports"]["web"],
        )

        # Closing task 1 removes its Caddy route and rejects closed-task `preview url`/`env` lookups
        closed1 = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "issue-726", "--outcome", "discarded", "--force"]).stdout
        )
        self.assertEqual(closed1["previewCleanup"]["removed"], [rid1])
        remaining_ids = [r.get("@id") for r in caddy.all_routes()]
        self.assertNotIn(rid1, remaining_ids)
        self.assertIn(rid2, remaining_ids)

        closed_url = run_factory_git(["preview", "url", "--repo", str(self.repo), "--task", "issue-726"], check=False)
        self.assertNotEqual(closed_url.returncode, 0)
        self.assertIn("released", closed_url.stderr)
        closed_env = run_factory_git(["preview", "env", "--repo", str(self.repo), "--task", "issue-726"], check=False)
        self.assertNotEqual(closed_env.returncode, 0)
        self.assertIn("released", closed_env.stderr)

    def test_http_server_disables_auto_https_and_https_does_not_misattach_to_same_named_http_server(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=15, start_hint=27000)

        # 1) Dedicated HTTP server on :8080 must set `automatic_https.disable = True`
        self._set_preview_config(
            {
                "domain": "dev.lvh.me",
                "scheme": "http",
                "listen": [":8080"],
                "serverName": "sf_preview",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        t_http = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-HTTP", "--title", "HTTP"]).stdout)
        self.assertEqual(t_http["preview"]["url"], "http://t-http.dev.lvh.me:8080")
        servers = caddy.servers_snapshot()
        self.assertEqual(servers["sf_preview"]["listen"], [":8080"])
        self.assertEqual(servers["sf_preview"]["automatic_https"], {"disable": True})

        # 2) Switching config to HTTPS :443 with the same `serverName` must NOT reuse `:8080` server
        self._set_preview_config(
            {
                "domain": "dev.localhost",
                "scheme": "https",
                "listen": [":443"],
                "serverName": "sf_preview",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        t_https = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-HTTPS", "--title", "HTTPS"]).stdout)
        self.assertNotEqual(t_https["preview"]["serverName"], "sf_preview")
        servers_after = caddy.servers_snapshot()
        https_srv = servers_after[t_https["preview"]["serverName"]]
        self.assertEqual(https_srv["listen"], [":443"])
        self.assertNotIn("automatic_https", https_srv)

    def test_caddy_offline_sync_demotes_ledger_and_env_and_all_write_failures_report_fallback(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=10, start_hint=28000)

        self._set_preview_config(
            {
                "domain": "local.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "SYNC-DM", "--title", "Demote"]).stdout)
        port = t["preview"]["ports"]["web"]
        expected_fallback = f"http://127.0.0.1:{port}"
        env_file = Path(t["worktreePath"]) / ".factory" / "preview.env"
        self.assertIn("PREVIEW_URL=https://sync-dm.local.localhost\n", env_file.read_text(encoding="utf-8"))

        # Stop Caddy and run `preview sync` -> must demote both tasks.json and `.factory/preview.env` to fallback
        caddy.stop()
        offline_sync = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(offline_sync["proxyStatus"], "fallback")
        self.assertEqual(tasks.load_tasks(self.repo)["SYNC-DM"]["preview"]["proxyStatus"], "fallback")
        self.assertEqual(tasks.load_tasks(self.repo)["SYNC-DM"]["preview"]["url"], expected_fallback)
        self.assertIn(f"PREVIEW_URL={expected_fallback}\n", env_file.read_text(encoding="utf-8"))

        # Bring Caddy up where `ping` succeeds but every route write fails -> overall status must be `fallback` with warning
        broken_caddy = MockCaddyAdminServer().start()
        self.addCleanup(broken_caddy.stop)
        broken_caddy.fail_route_writes_after = 0
        self._set_preview_config(
            {
                "domain": "local.localhost",
                "adminUrl": broken_caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        broken_sync = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(broken_sync["proxyStatus"], "fallback")
        self.assertIn("warning", broken_sync)
        self.assertEqual(tasks.load_tasks(self.repo)["SYNC-DM"]["preview"]["proxyStatus"], "fallback")

    def test_require_proxy_fails_fast_without_creating_worktree_when_caddy_is_down(self) -> None:
        dead_port = _unused_port()
        port_start, port_end = _find_free_port_range(count=10, start_hint=29000)
        self._set_preview_config(
            {
                "domain": "strict.localhost",
                "adminUrl": f"http://127.0.0.1:{dead_port}",
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )

        failed_start = run_factory_git(
            ["start", "--repo", str(self.repo), "--task", "STRICT-1", "--title", "Strict proxy"],
            check=False,
        )
        self.assertNotEqual(failed_start.returncode, 0)
        self.assertIn("Caddy Admin API", failed_start.stderr)
        self.assertIn("brew install caddy", failed_start.stderr)
        self.assertNotIn("STRICT-1", tasks.load_tasks(self.repo))
        wt_parent = self.repo.parent / f"{self.repo.name}-worktrees"
        self.assertFalse(wt_parent.exists() and any(wt_parent.iterdir()))

        failed_sync = run_factory_git(["preview", "sync", "--repo", str(self.repo)], check=False)
        self.assertNotEqual(failed_sync.returncode, 0)
        self.assertIn("Caddy Admin API", failed_sync.stderr)

    def test_launch_and_followup_inject_synced_preview_and_port_exhaustion_leaves_no_stray_worktree(self) -> None:
        dead_port = _unused_port()
        port_start, _ = _find_free_port_range(count=5, start_hint=30000)
        self._set_preview_config(
            {
                "domain": "dev.localhost",
                "adminUrl": f"http://127.0.0.1:{dead_port}",
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_start + 2]}},
            }
        )

        # Start in fallback mode, record worker dispatch, then sync with live Caddy and verify `followup` body gets upgraded URL
        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-FU-PV", "--title", "One"]).stdout)
        tasks.record_task_dispatch(self.repo, "T-FU-PV", "worker", "disp_pv_1")

        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        self._set_preview_config(
            {
                "domain": "dev.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_start + 2]}},
            }
        )
        run_factory_git(["preview", "sync", "--repo", str(self.repo)])

        with clean_factory_env():
            lead = launch.launch_session(self.repo, role="task-lead", task_id="T-FU-PV", spec_text="進行してください", dry_run=True)
            fu = launch.followup_session(self.repo, role="worker", task_id="T-FU-PV", spec_text="見た目を調整して", dry_run=True)
            stale_marker_spec = (
                "実装\n\n"
                "<!-- factory-preview:start -->\n"
                "## Preview 環境（自動割り当て済み）\n"
                "- web: `PORT=9999` / Preview URL: `http://127.0.0.1:9999`\n"
                "<!-- factory-preview:end -->\n\n"
                "## 追加メモ\n残す内容"
            )
            replaced_launch = launch.launch_session(
                self.repo,
                role="worker",
                task_id="T-FU-PV",
                spec_text=stale_marker_spec,
                dry_run=True,
            )
            stale_heading_spec = (
                "再確認\n\n"
                "## Preview 環境（自動割り当て済み）\n"
                "- web: `PORT=9999` / Preview URL: `http://127.0.0.1:9999`\n"
                "- 注意: Caddy Admin API (http://127.0.0.1:2019) に接続できなかったためフォールバック\n"
                "- 注意: pushは禁止です。\n\n"
                "追記：末尾メモ。"
            )
            replaced_fu = launch.followup_session(
                self.repo,
                role="worker",
                task_id="T-FU-PV",
                spec_text=stale_heading_spec,
                dry_run=True,
            )

        self.assertIn("https://t-fu-pv.dev.localhost", lead["spec"])
        self.assertIn("https://t-fu-pv.dev.localhost", fu["spec"])
        self.assertIn(f"PORT={t1['preview']['ports']['web']}", fu["spec"])
        self.assertEqual(replaced_launch["spec"].count("## Preview 環境（自動割り当て済み）"), 1)
        self.assertIn("https://t-fu-pv.dev.localhost", replaced_launch["spec"])
        self.assertNotIn("127.0.0.1:9999", replaced_launch["spec"])
        self.assertIn("## 追加メモ\n残す内容", replaced_launch["spec"])
        self.assertEqual(replaced_fu["spec"].count("## Preview 環境（自動割り当て済み）"), 1)
        self.assertIn("https://t-fu-pv.dev.localhost", replaced_fu["spec"])
        self.assertNotIn("127.0.0.1:9999", replaced_fu["spec"])
        self.assertNotIn("接続できなかったためフォールバック", replaced_fu["spec"])
        self.assertIn("- 注意: pushは禁止です。", replaced_fu["spec"])
        self.assertIn("追記：末尾メモ。", replaced_fu["spec"])

        # Fill remaining 2 ports, then exhaust range: must leave no stray worktree/branch so retrying same title works
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-H2", "--title", "Two"]).stdout)
        t3 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-H3", "--title", "Three"]).stdout)
        exhausted = run_factory_git(
            ["start", "--repo", str(self.repo), "--task", "T-H4", "--title", "Overflow"],
            check=False,
        )
        self.assertNotEqual(exhausted.returncode, 0)
        self.assertIn("No free port available", exhausted.stderr)
        wt_parent = self.repo.parent / f"{self.repo.name}-worktrees"
        self.assertFalse(any("T-H4" in p.name for p in wt_parent.iterdir()))
        self.assertNotIn("T-H4", run_git(["branch", "--list"], self.repo).stdout)

        freed_port = t2["preview"]["ports"]["web"]
        run_factory_git(["close", "--repo", str(self.repo), "--task", "T-H2", "--outcome", "discarded", "--force"])
        reused = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "T-H4", "--title", "Overflow"]).stdout)
        self.assertEqual(reused["preview"]["ports"]["web"], freed_port)
        self.assertNotEqual(t3["preview"]["ports"]["web"], freed_port)

    def test_route_disabled_admin_url_change_corrupt_config_close_keep_worktree_and_pending_cleanup_retry(self) -> None:
        caddy1 = MockCaddyAdminServer().start()
        self.addCleanup(caddy1.stop)
        caddy2 = MockCaddyAdminServer().start()
        self.addCleanup(caddy2.stop)
        port_start, port_end = _find_free_port_range(count=20, start_hint=31000)

        # 1) Start task on caddy1 with web + api
        self._set_preview_config(
            {
                "domain": "app.localhost",
                "adminUrl": caddy1.base_url,
                "services": {
                    "web": {"env": "PORT", "portRange": [port_start, port_start + 5]},
                    "api": {"env": "API_PORT", "portRange": [port_start + 6, port_end]},
                },
            }
        )
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "CFG-1", "--title", "Config drift"]).stdout)
        web_rid = t["preview"]["services"]["web"]["routeId"]
        api_rid = t["preview"]["services"]["api"]["routeId"]
        self.assertEqual({r["@id"] for r in caddy1.all_routes()}, {web_rid, api_rid})

        # 2) Disable `api` route AND switch adminUrl to caddy2 -> `preview sync` removes both old routes from caddy1 and puts `web` on caddy2
        self._set_preview_config(
            {
                "domain": "app.localhost",
                "adminUrl": caddy2.base_url,
                "services": {
                    "web": {"env": "PORT", "portRange": [port_start, port_start + 5]},
                    "api": {"env": "API_PORT", "portRange": [port_start + 6, port_end], "route": False},
                },
            }
        )
        synced = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(set(synced["cleaned"]), {web_rid, api_rid})
        self.assertEqual(caddy1.all_routes(), [])
        self.assertEqual({r["@id"] for r in caddy2.all_routes()}, {web_rid})

        # 3) Corrupt `factory.json`'s `preview` config AND close via `merged-local --keep-worktree`:
        #    close must still succeed, delete route from stored caddy2 adminUrl, and remove stale `.factory/preview.env`
        wt = Path(t["worktreePath"])
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n# keep wt\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "CFG-1"])
        self._set_preview_config({"domain": "", "services": "broken"})

        closed = json.loads(
            run_factory_git(
                ["close", "--repo", str(self.repo), "--task", "CFG-1", "--outcome", "merged-local", "--keep-worktree"]
            ).stdout
        )
        self.assertEqual(closed["status"], "merged")
        self.assertEqual(closed["previewCleanup"]["removed"], [web_rid])
        self.assertTrue(closed["previewCleanup"]["envRemoved"])
        self.assertTrue(wt.exists())
        self.assertFalse((wt / ".factory" / "preview.env").exists())
        self.assertEqual(caddy2.all_routes(), [])

        # 4) Pending cleanup retry: if Caddy is unreachable during `close`, `pendingCleanupRoutes` is saved and retried on next `preview sync`
        self._set_preview_config(
            {
                "domain": "app.localhost",
                "adminUrl": caddy2.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        t_pend = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "PEND-1", "--title", "Pending"]).stdout)
        pend_rid = t_pend["preview"]["services"]["web"]["routeId"]
        # Point stored adminUrl temporarily to dead port so `close` records pending cleanup
        all_tasks = tasks.load_tasks(self.repo)
        dead_url = f"http://127.0.0.1:{_unused_port()}"
        all_tasks["PEND-1"]["preview"]["adminUrl"] = dead_url
        all_tasks["PEND-1"]["preview"]["services"]["web"]["adminUrl"] = dead_url
        tasks.save_tasks(self.repo, all_tasks)

        closed_pend = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "PEND-1", "--outcome", "discarded", "--force"]).stdout
        )
        self.assertEqual(closed_pend["preview"]["proxyStatus"], "pending_cleanup")
        self.assertEqual(closed_pend["preview"]["pendingCleanupRoutes"][0]["routeId"], pend_rid)

        # Repoint stored pending cleanup entry to live caddy2 (simulating Caddy coming back on same URL) and run `preview sync`
        all_tasks = tasks.load_tasks(self.repo)
        all_tasks["PEND-1"]["preview"]["pendingCleanupRoutes"] = [{"adminUrl": caddy2.base_url, "routeId": pend_rid}]
        all_tasks["PEND-1"]["preview"]["services"]["web"]["adminUrl"] = caddy2.base_url
        all_tasks["PEND-1"]["preview"]["adminUrl"] = caddy2.base_url
        tasks.save_tasks(self.repo, all_tasks)

        retried = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertIn(pend_rid, retried["cleaned"])
        self.assertEqual(caddy2.all_routes(), [])
        self.assertEqual(tasks.load_tasks(self.repo)["PEND-1"]["preview"]["proxyStatus"], "removed")
        self.assertNotIn("pendingCleanupRoutes", tasks.load_tasks(self.repo)["PEND-1"]["preview"])

    def test_sync_backfills_preexisting_active_task_and_respects_route_false(self) -> None:
        pre = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "PRE-1", "--title", "Pre"]).stdout)
        self.assertNotIn("preview", pre)

        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=20, start_hint=32000)
        self._set_preview_config(
            {
                "domain": "app.localhost",
                "adminUrl": caddy.base_url,
                "services": {
                    "web": {"env": "PORT", "portRange": [port_start, port_start + 5]},
                    "worker": {"env": "WORKER_PORT", "portRange": [port_start + 6, port_end], "route": False},
                },
            }
        )

        synced = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(len(synced["synced"]), 1)
        self.assertEqual(synced["synced"][0]["taskId"], "PRE-1")
        self.assertIn("web", synced["synced"][0]["ports"])
        self.assertIn("worker", synced["synced"][0]["ports"])
        self.assertEqual(len(caddy.all_routes()), 1)
        self.assertTrue((Path(pre["worktreePath"]) / ".factory" / "preview.env").is_file())

    def test_sync_host_collision_aborts_before_any_caddy_or_env_mutation(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        web_start, web_end = _find_free_port_range(count=10, start_hint=33000)
        api_start, api_end = _find_free_port_range(count=10, start_hint=web_end + 50)
        self._set_preview_config(
            {
                "domain": "demo.localhost",
                "adminUrl": caddy.base_url,
                "services": {
                    "web": {"env": "PORT", "portRange": [web_start, web_end]},
                    "api": {"env": "API_PORT", "portRange": [api_start, api_end], "subdomainPrefix": "svc-"},
                },
            }
        )
        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "abc", "--title", "First"]).stdout)
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "api-abc", "--title", "Second"]).stdout)
        routes_before = caddy.all_routes()
        env1_before = (Path(t1["worktreePath"]) / ".factory" / "preview.env").read_text(encoding="utf-8")
        env2_before = (Path(t2["worktreePath"]) / ".factory" / "preview.env").read_text(encoding="utf-8")
        tasks_before = tasks.load_tasks(self.repo)

        # Changing api prefix from `svc-` to default `api-` makes `abc/api` collide with `api-abc/web`
        self._set_preview_config(
            {
                "domain": "demo.localhost",
                "adminUrl": caddy.base_url,
                "services": {
                    "web": {"env": "PORT", "portRange": [web_start, web_end]},
                    "api": {"env": "API_PORT", "portRange": [api_start, api_end]},
                },
            }
        )
        failed_sync = run_factory_git(["preview", "sync", "--repo", str(self.repo)], check=False)
        self.assertNotEqual(failed_sync.returncode, 0)
        self.assertIn("host collision", failed_sync.stderr)
        # Zero partial mutations in Caddy, `.factory/preview.env`, or `tasks.json`
        self.assertEqual(caddy.all_routes(), routes_before)
        self.assertEqual((Path(t1["worktreePath"]) / ".factory" / "preview.env").read_text(encoding="utf-8"), env1_before)
        self.assertEqual((Path(t2["worktreePath"]) / ".factory" / "preview.env").read_text(encoding="utf-8"), env2_before)
        self.assertEqual(tasks.load_tasks(self.repo), tasks_before)

    def test_pending_delete_reserves_port_and_survives_same_task_id_restart_with_route_false(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, _ = _find_free_port_range(count=5, start_hint=34000)
        self._set_preview_config(
            {
                "domain": "pend.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_start + 3]}},
            }
        )

        t1 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "P-1", "--title", "First"]).stdout)
        old_port = t1["preview"]["ports"]["web"]
        old_rid = t1["preview"]["services"]["web"]["routeId"]

        # Simulate Caddy 503 on DELETE during close
        caddy.fail_deletes = True
        closed = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "P-1", "--outcome", "discarded", "--force"]).stdout
        )
        self.assertEqual(closed["preview"]["proxyStatus"], "pending_cleanup")
        self.assertEqual({r["@id"] for r in caddy.all_routes()}, {old_rid})

        # Next task must NOT reuse `old_port` while deletion is still pending
        t2 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "P-2", "--title", "Other"]).stdout)
        self.assertNotEqual(t2["preview"]["ports"]["web"], old_port)

        # Restarting the same task ID `P-1` with `route: false` must NOT lose pending cleanup record
        self._set_preview_config(
            {
                "domain": "pend.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_start + 3], "route": False}},
            }
        )
        t1_restarted = json.loads(
            run_factory_git(["start", "--repo", str(self.repo), "--task", "P-1", "--title", "Restarted"]).stdout
        )
        self.assertNotEqual(t1_restarted["preview"]["ports"]["web"], old_port)

        # Once DELETE recovers, `preview sync` cleans the stale route from repo-level pending queue
        caddy.fail_deletes = False
        synced = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertIn(old_rid, synced["cleaned"])
        self.assertNotIn(old_rid, [r["@id"] for r in caddy.all_routes()])
        self.assertEqual(preview.load_pending_cleanups(self.repo), [])

    def test_same_basename_repos_do_not_collide_in_shared_caddy(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        shared_name = f"sf-preview-app-{self.base.name}"
        repo_a = init_factory_repo(self.base / "dir-a" / shared_name)
        repo_b = init_factory_repo(self.base / "dir-b" / shared_name)
        self.addCleanup(cleanup_factory_tmp, repo_a)
        self.addCleanup(cleanup_factory_tmp, repo_b)
        p_a, p_a_end = _find_free_port_range(count=5, start_hint=35000)
        p_b, p_b_end = _find_free_port_range(count=5, start_hint=p_a_end + 50)

        for rp, dom, ps, pe in ((repo_a, "a.localhost", p_a, p_a_end), (repo_b, "b.localhost", p_b, p_b_end)):
            cfg_path = rp / "factory.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["preview"] = {
                "domain": dom,
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [ps, pe]}},
            }
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        ta = json.loads(run_factory_git(["start", "--repo", str(repo_a), "--task", "T1", "--title", "A"]).stdout)
        tb = json.loads(run_factory_git(["start", "--repo", str(repo_b), "--task", "T1", "--title", "B"]).stdout)
        rid_a = ta["preview"]["services"]["web"]["routeId"]
        rid_b = tb["preview"]["services"]["web"]["routeId"]
        self.assertNotEqual(rid_a, rid_b)
        self.assertEqual({r["@id"] for r in caddy.all_routes()}, {rid_a, rid_b})

        run_factory_git(["close", "--repo", str(repo_a), "--task", "T1", "--outcome", "discarded", "--force"])
        self.assertEqual({r["@id"] for r in caddy.all_routes()}, {rid_b})

    def test_effective_listen_port_sets_url_and_listen_port_is_excluded_from_allocation(self) -> None:
        # 1) Shared server only listens on `:8443`, while config accepts `[":443", ":8443"]` -> URL must include `:8443`
        caddy = MockCaddyAdminServer(
            {"apps": {"http": {"servers": {"srv_alt": {"listen": [":8443"], "routes": []}}}}}
        ).start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=8, start_hint=36000)
        self._set_preview_config(
            {
                "domain": "alt.localhost",
                "scheme": "https",
                "listen": [":443", ":8443"],
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        t_alt = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "ALT-1", "--title", "Alt"]).stdout)
        self.assertEqual(t_alt["preview"]["serverName"], "srv_alt")
        self.assertEqual(t_alt["preview"]["url"], "https://alt-1.alt.localhost:8443")

        # 2) Empty Caddy with HTTP listen port inside `portRange` must exclude listen port itself from backend allocation
        run_factory_git(["close", "--repo", str(self.repo), "--task", "ALT-1", "--outcome", "discarded", "--force"])
        caddy.reset({})
        listen_port = port_start
        self._set_preview_config(
            {
                "domain": "self.lvh.me",
                "scheme": "http",
                "listen": [f":{listen_port}"],
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [listen_port, listen_port + 5]}},
            }
        )
        t_self = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "SELF-1", "--title", "Self"]).stdout)
        self.assertNotEqual(t_self["preview"]["ports"]["web"], listen_port)
        self.assertEqual(t_self["preview"]["url"], f"http://self-1.self.lvh.me:{listen_port}")

    def test_write_env_or_save_tasks_failure_rolls_back_caddy_routes_worktree_and_branch(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=10, start_hint=37000)
        self._set_preview_config(
            {
                "domain": "rb.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )

        with mock.patch("factory.preview.write_preview_env", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.start_task(self.repo, task_id="RB-ENV", title="Rollback Env")
        self.assertEqual(caddy.all_routes(), [])
        self.assertNotIn("RB-ENV", tasks.load_tasks(self.repo))
        self.assertNotIn("RB-ENV", run_git(["branch", "--list"], self.repo).stdout)

        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("ledger write error")):
            with self.assertRaises(OSError):
                tasks.start_task(self.repo, task_id="RB-LEDGER", title="Rollback Ledger")
        self.assertEqual(caddy.all_routes(), [])
        self.assertNotIn("RB-LEDGER", tasks.load_tasks(self.repo))
        self.assertNotIn("RB-LEDGER", run_git(["branch", "--list"], self.repo).stdout)

    def test_keep_worktree_close_without_preview_config_preserves_manual_preview_env(self) -> None:
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "MANUAL-1", "--title", "Manual"]).stdout)
        wt = Path(t["worktreePath"])
        manual_env = wt / ".factory" / "preview.env"
        manual_env.parent.mkdir(parents=True, exist_ok=True)
        manual_env.write_text("CUSTOM=keep\n", encoding="utf-8")
        (wt / "app.py").write_text("def add(a, b):\n    return a + b\n# manual\n", encoding="utf-8")
        run_factory_git(["finish", "--repo", str(self.repo), "--task", "MANUAL-1"])

        run_factory_git(["close", "--repo", str(self.repo), "--task", "MANUAL-1", "--outcome", "merged-local", "--keep-worktree"])
        self.assertTrue(manual_env.is_file())
        self.assertEqual(manual_env.read_text(encoding="utf-8"), "CUSTOM=keep\n")

    def test_caddy_absent_single_port_releases_on_close_and_removed_tasks_never_reenter_pending(self) -> None:
        dead_port = _unused_port()
        single_port, _ = _find_free_port_range(count=1, start_hint=38000)
        self._set_preview_config(
            {
                "domain": "nocaddy.localhost",
                "adminUrl": f"http://127.0.0.1:{dead_port}",
                "services": {"web": {"env": "PORT", "portRange": [single_port, single_port]}},
            }
        )

        # Task A starts in fallback mode (never registered in Caddy), then closes -> port must be released immediately
        ta = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "OFF-A", "--title", "A"]).stdout)
        self.assertEqual(ta["preview"]["ports"]["web"], single_port)
        self.assertEqual(ta["preview"]["services"]["web"]["routeState"], "unregistered")

        closed_a = json.loads(
            run_factory_git(["close", "--repo", str(self.repo), "--task", "OFF-A", "--outcome", "discarded", "--force"]).stdout
        )
        self.assertEqual(closed_a["preview"]["proxyStatus"], "removed")
        self.assertEqual(preview.load_pending_cleanups(self.repo), [])

        # Task B immediately reuses the single port without being blocked
        tb = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "OFF-B", "--title", "B"]).stdout)
        self.assertEqual(tb["preview"]["ports"]["web"], single_port)
        run_factory_git(["close", "--repo", str(self.repo), "--task", "OFF-B", "--outcome", "discarded", "--force"])

        # Already-removed closed tasks must NOT trigger DELETE or re-enter pending when Caddy returns 503 on DELETE
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        caddy.fail_deletes = True
        self._set_preview_config(
            {
                "domain": "nocaddy.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [single_port, single_port]}},
            }
        )
        sync_res = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(sync_res["proxyStatus"], "active")
        self.assertEqual(preview.load_pending_cleanups(self.repo), [])
        self.assertFalse(any(m == "DELETE" for m, _ in caddy.requests))

    def test_backfill_sync_midflight_failure_checkpoints_applied_task_so_ports_cannot_collide(self) -> None:
        run_factory_git(["start", "--repo", str(self.repo), "--task", "BF-1", "--title", "One"])
        run_factory_git(["start", "--repo", str(self.repo), "--task", "BF-2", "--title", "Two"])

        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=5, start_hint=39000)
        self._set_preview_config(
            {
                "domain": "bf.localhost",
                "adminUrl": caddy.base_url,
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )

        # Fail on 2nd task's route registration -> 1st task is already checkpointed to tasks.json
        caddy.fail_route_writes_after = 1
        failed = run_factory_git(["preview", "sync", "--repo", str(self.repo)], check=False)
        self.assertNotEqual(failed.returncode, 0)

        saved = tasks.load_tasks(self.repo)
        self.assertIn("preview", saved["BF-1"])
        bf1_port = saved["BF-1"]["preview"]["ports"]["web"]
        self.assertNotIn("preview", saved["BF-2"])

        # Subsequent `start` must not reuse BF-1's already-registered port
        caddy.fail_route_writes_after = None
        t3 = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "BF-3", "--title", "Three"]).stdout)
        self.assertNotEqual(t3["preview"]["ports"]["web"], bf1_port)

    def test_rollback_delete_503_persists_pending_and_reserves_port_on_strict_and_env_failures(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        web_start, web_end = _find_free_port_range(count=5, start_hint=40000)
        api_start, api_end = _find_free_port_range(count=5, start_hint=web_end + 50)
        self._set_preview_config(
            {
                "domain": "rb503.localhost",
                "adminUrl": caddy.base_url,
                "requireProxy": True,
                "services": {
                    "web": {"env": "PORT", "portRange": [web_start, web_end]},
                    "api": {"env": "API_PORT", "portRange": [api_start, api_end]},
                },
            }
        )

        # 2nd service write fails (500 = uncertain) AND rollback DELETE fails (503) -> both routes persisted in pending
        caddy.fail_route_writes_after = 1
        caddy.fail_deletes = True
        failed = run_factory_git(["start", "--repo", str(self.repo), "--task", "R503-1", "--title", "Strict503"], check=False)
        self.assertNotEqual(failed.returncode, 0)
        pending = preview.load_pending_cleanups(self.repo)
        self.assertEqual(len(pending), 2)
        stuck_ports = {p["port"] for p in pending}

        # Next task must avoid `stuck_ports` while pending cleanup exists
        caddy.fail_route_writes_after = None
        t_next = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "R503-2", "--title", "Next"]).stdout)
        self.assertNotIn(t_next["preview"]["ports"]["web"], stuck_ports)
        self.assertNotIn(t_next["preview"]["ports"]["api"], stuck_ports)

        # Also verify `write_preview_env` OSError with DELETE 503 persists pending routes
        with mock.patch("factory.preview.write_preview_env", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.start_task(self.repo, task_id="R503-ENV", title="Env503")
        pending_after_env = preview.load_pending_cleanups(self.repo)
        self.assertGreaterEqual(len(pending_after_env), 4)

        # Once DELETE recovers, `preview sync` cleans all pending routes
        caddy.fail_deletes = False
        cleaned_res = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertGreaterEqual(len(cleaned_res["cleaned"]), 3)
        self.assertEqual(preview.load_pending_cleanups(self.repo), [])

    def test_admin_url_migration_delete_503_does_not_block_new_caddy_recovery_and_sync_rejects_listen_conflict(self) -> None:
        caddy1 = MockCaddyAdminServer().start()
        self.addCleanup(caddy1.stop)
        caddy2 = MockCaddyAdminServer().start()
        self.addCleanup(caddy2.stop)
        port_start, port_end = _find_free_port_range(count=6, start_hint=41000)

        self._set_preview_config(
            {
                "domain": "mig.localhost",
                "adminUrl": caddy1.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "MIG-1", "--title", "Migrate"]).stdout)
        assigned_port = t["preview"]["ports"]["web"]

        # Migrate to caddy2 while caddy1 DELETE returns 503 -> pending cleanup recorded for caddy1
        caddy1.fail_deletes = True
        self._set_preview_config(
            {
                "domain": "mig.localhost",
                "adminUrl": caddy2.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        sync1 = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(sync1["proxyStatus"], "active")
        self.assertEqual(len(caddy2.all_routes()), 1)
        self.assertEqual(len(preview.load_pending_cleanups(self.repo)), 1)

        # Simulate caddy2 restart while caddy1 is STILL returning 503 -> sync must restore caddy2 without self-collision
        caddy2.reset({})
        sync2 = json.loads(run_factory_git(["preview", "sync", "--repo", str(self.repo)]).stdout)
        self.assertEqual(sync2["proxyStatus"], "active")
        self.assertEqual(len(caddy2.all_routes()), 1)

        # Changing HTTP listen port to collide with existing task's allocated port must be rejected before mutations
        self._set_preview_config(
            {
                "domain": "mig.localhost",
                "scheme": "http",
                "listen": [f":{assigned_port}"],
                "adminUrl": caddy2.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        listen_conflict = run_factory_git(["preview", "sync", "--repo", str(self.repo)], check=False)
        self.assertNotEqual(listen_conflict.returncode, 0)
        self.assertIn("conflicts with Caddy listen", listen_conflict.stderr)

        # Starting a new task when HTTP listen overlaps an existing task's port must also be rejected before worktree creation
        start_listen_conflict = run_factory_git(
            ["start", "--repo", str(self.repo), "--task", "MIG-2", "--title", "Overlap"],
            check=False,
        )
        self.assertNotEqual(start_listen_conflict.returncode, 0)
        self.assertIn("listen port conflict", start_listen_conflict.stderr)
        self.assertNotIn("MIG-2", tasks.load_tasks(self.repo))

    def test_post_response_timeout_treats_write_as_uncertain_and_rolls_back_or_reserves_pending(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=4, start_hint=42000)

        # Case 1: Default (non-strict) POST applies route then response times out while DELETE returns 503
        # -> route is marked `uncertain`, persisted in pending, and next task cannot reuse its port
        self._set_preview_config(
            {
                "domain": "to.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        caddy.route_write_delay_seconds = 0.25
        caddy.fail_deletes = True
        with mock.patch.object(preview, "DEFAULT_TIMEOUT_SECONDS", 0.06):
            t1 = tasks.start_task(self.repo, task_id="TO-1", title="Timeout Default")
        time.sleep(0.25)  # Let delayed POST finish applying in mock Caddy
        self.assertEqual(t1["preview"]["proxyStatus"], "fallback")
        self.assertEqual(t1["preview"]["services"]["web"]["routeState"], "uncertain")
        self.assertEqual(len(preview.load_pending_cleanups(self.repo)), 1)
        stuck_port = t1["preview"]["ports"]["web"]

        # Closing TO-1 keeps the uncertain route reserved until DELETE succeeds
        tasks.close_task(self.repo, task_id="TO-1", outcome="discarded", force=True)
        self.assertEqual(len(preview.load_pending_cleanups(self.repo)), 1)

        # Next task must avoid `stuck_port`
        caddy.route_write_delay_seconds = 0.0
        t2 = tasks.start_task(self.repo, task_id="TO-2", title="No Overlap")
        self.assertNotEqual(t2["preview"]["ports"]["web"], stuck_port)

        # Case 2: `requireProxy: true` PUT response timeout + DELETE 503 also persists pending cleanup
        self._set_preview_config(
            {
                "domain": "to.localhost",
                "adminUrl": caddy.base_url,
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        caddy.route_write_delay_seconds = 0.25
        with mock.patch.object(preview, "DEFAULT_TIMEOUT_SECONDS", 0.06):
            with self.assertRaises(SystemExit):
                tasks.start_task(self.repo, task_id="TO-STRICT", title="Timeout Strict")
        time.sleep(0.25)
        self.assertEqual(len(preview.load_pending_cleanups(self.repo)), 2)

        # Cleanup succeeds once DELETE recovers
        caddy.route_write_delay_seconds = 0.0
        caddy.fail_deletes = False
        cleaned = tasks.sync_previews(self.repo)
        self.assertGreaterEqual(len(cleaned["cleaned"]), 2)
        self.assertEqual(preview.load_pending_cleanups(self.repo), [])

    def test_sync_checkpoint_save_oserror_rolls_back_new_route_and_restores_env(self) -> None:
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "CP-1", "--title", "Checkpoint"]).stdout)
        wt = Path(t["worktreePath"])
        env_file = wt / ".factory" / "preview.env"
        self.assertFalse(env_file.exists())

        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=5, start_hint=43000)
        self._set_preview_config(
            {
                "domain": "cp.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )

        # Inject OSError on `save_tasks` during backfill sync -> Caddy route and new `.factory/preview.env` must roll back
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)

        self.assertEqual(caddy.all_routes(), [])
        self.assertFalse(env_file.exists())
        self.assertNotIn("preview", tasks.load_tasks(self.repo)["CP-1"])

        # Same failure when rollback DELETE returns 503 -> pending cleanup reserves the port
        caddy.fail_deletes = True
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        self.assertFalse(env_file.exists())
        self.assertEqual(len(preview.load_pending_cleanups(self.repo)), 1)

    def test_incomplete_read_after_post_is_handled_as_uncertain_and_rolls_back(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=4, start_hint=44000)
        self._set_preview_config(
            {
                "domain": "inc.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )

        # Truncated HTTP response (Content-Length: 2, 1 byte sent) raises http.client.IncompleteRead
        # -> must trigger rollback DELETE (or pending reservation on DELETE 503) instead of crashing unhandled
        caddy.truncate_post_response = True
        caddy.fail_deletes = True
        t1 = tasks.start_task(self.repo, task_id="INC-1", title="Truncated")
        self.assertEqual(t1["preview"]["proxyStatus"], "fallback")
        self.assertEqual(t1["preview"]["services"]["web"]["routeState"], "uncertain")
        self.assertEqual(len(preview.load_pending_cleanups(self.repo)), 1)
        stuck_port = t1["preview"]["ports"]["web"]

        # Next task must not reuse stuck_port
        caddy.truncate_post_response = False
        t2 = tasks.start_task(self.repo, task_id="INC-2", title="Next")
        self.assertNotEqual(t2["preview"]["ports"]["web"], stuck_port)

    def test_backfill_env_permission_error_aborts_before_touching_caddy_and_patch_failures_preserve_existing_route(self) -> None:
        # 1) Existing unreadable `.factory/preview.env` during backfill must fail BEFORE any Caddy registration
        t_perm = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "PERM-1", "--title", "Perm"]).stdout)
        env_file = Path(t_perm["worktreePath"]) / ".factory" / "preview.env"
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text("OLD=1\n", encoding="utf-8")

        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=6, start_hint=45000)
        self._set_preview_config(
            {
                "domain": "perm.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )

        orig_read_bytes = Path.read_bytes

        def _deny_env_read(p: Path) -> bytes:
            if p == env_file:
                raise PermissionError("permission denied")
            return orig_read_bytes(p)

        with mock.patch.object(Path, "read_bytes", _deny_env_read):
            with self.assertRaises(PermissionError):
                tasks.sync_previews(self.repo)
        self.assertEqual(caddy.all_routes(), [])
        self.assertNotIn("preview", tasks.load_tasks(self.repo)["PERM-1"])
        run_factory_git(["close", "--repo", str(self.repo), "--task", "PERM-1", "--outcome", "discarded", "--force"])

        # 2) Strict sync PATCH returning 500 on an existing route must NOT DELETE the active route
        self._set_preview_config(
            {
                "domain": "v1.localhost",
                "adminUrl": caddy.base_url,
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        t_upd = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "UPD-1", "--title", "Update"]).stdout)
        upd_rid = t_upd["preview"]["services"]["web"]["routeId"]
        self.assertEqual(caddy.all_routes()[0]["match"], [{"host": ["upd-1.v1.localhost"]}])

        caddy.fail_route_writes_after = 0
        with self.assertRaises(SystemExit):
            tasks.sync_previews(self.repo)
        # Live route must still exist in Caddy with its original host!
        routes_after_500 = caddy.all_routes()
        self.assertEqual(len(routes_after_500), 1)
        self.assertEqual(routes_after_500[0]["@id"], upd_rid)
        self.assertEqual(routes_after_500[0]["match"], [{"host": ["upd-1.v1.localhost"]}])

        # 3) Domain-change PATCH succeeds, then checkpoint `save_tasks` fails -> Caddy route must restore to old host
        caddy.fail_route_writes_after = None
        self._set_preview_config(
            {
                "domain": "v2.localhost",
                "adminUrl": caddy.base_url,
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("ledger disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        routes_after_cp_fail = caddy.all_routes()
        self.assertEqual(len(routes_after_cp_fail), 1)
        self.assertEqual(routes_after_cp_fail[0]["match"], [{"host": ["upd-1.v1.localhost"]}])
        self.assertEqual(tasks.load_tasks(self.repo)["UPD-1"]["preview"]["host"], "upd-1.v1.localhost")

    def test_route_move_admin_migration_route_disable_rollback_and_restore_failure_warning(self) -> None:
        caddy1 = MockCaddyAdminServer().start()
        self.addCleanup(caddy1.stop)
        caddy2 = MockCaddyAdminServer().start()
        self.addCleanup(caddy2.stop)
        port_start, port_end = _find_free_port_range(count=6, start_hint=46000)

        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":443"],
                "adminUrl": caddy1.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        t = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "MV-1", "--title", "Move"]).stdout)
        rid = t["preview"]["services"]["web"]["routeId"]
        orig_srv = t["preview"]["serverName"]

        # 1) Move listen `:443` -> `:8443` then fail checkpoint -> route must move BACK to `:443` server
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":8443"],
                "adminUrl": caddy1.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        srvs = caddy1.servers_snapshot()
        self.assertEqual([r["@id"] for r in srvs[orig_srv]["routes"]], [rid])
        for sname, srv in srvs.items():
            if sname != orig_srv:
                self.assertEqual(srv["routes"], [])

        # 2) Change `adminUrl` caddy1 -> caddy2 then fail checkpoint -> caddy2 cleaned and caddy1 route restored
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":443"],
                "adminUrl": caddy2.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        self.assertEqual(caddy2.all_routes(), [])
        self.assertEqual([r["@id"] for r in caddy1.all_routes()], [rid])

        # 3) Change `route: false` then fail checkpoint -> deleted route on caddy1 must be restored
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":443"],
                "adminUrl": caddy1.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end], "route": False}},
            }
        )
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        self.assertEqual([r["@id"] for r in caddy1.all_routes()], [rid])

        # 4) If restore PATCH itself returns 500, warning must be emitted explicitly (not silently swallowed)
        self._set_preview_config(
            {
                "domain": "mv2.localhost",
                "scheme": "https",
                "listen": [":443"],
                "adminUrl": caddy1.base_url,
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        caddy1.fail_route_writes_after = 0
        with self.assertRaises(SystemExit) as exc_ctx:
            tasks.sync_previews(self.repo)
        self.assertIn("ロールバック復元に失敗", str(exc_ctx.exception))

        # 5) Move `:443` -> `:8443` where new server PUT fails (400) -> old route stays untouched on `:443`
        caddy1.fail_route_writes_after = None
        caddy1.fail_server_put_status = 400
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":9443"],
                "adminUrl": caddy1.base_url,
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        with self.assertRaises(SystemExit):
            tasks.sync_previews(self.repo)
        self.assertEqual([r["@id"] for r in caddy1.servers_snapshot()[orig_srv]["routes"]], [rid])

        # 6) Move `:443` -> `:9443` where new route POST returns 400 -> old route is restored on `:443`
        caddy1.fail_server_put_status = None
        caddy1.route_write_fail_status = 400
        caddy1.fail_route_writes_after = 0
        # Allow restore POST to `:443` to succeed after failing the 1st POST to `:9443`
        orig_should_fail = caddy1._should_fail_route_write
        failed_once = {"done": False}

        def _fail_first_post_only() -> bool:
            if not failed_once["done"]:
                failed_once["done"] = True
                return True
            return False

        caddy1._should_fail_route_write = _fail_first_post_only  # type: ignore[method-assign]
        try:
            with self.assertRaises(SystemExit):
                tasks.sync_previews(self.repo)
        finally:
            caddy1._should_fail_route_write = orig_should_fail  # type: ignore[method-assign]
            caddy1.fail_route_writes_after = None
            caddy1.route_write_fail_status = 500
        self.assertEqual([r["@id"] for r in caddy1.servers_snapshot()[orig_srv]["routes"]], [rid])

        # 7) `route: false` when pre-delete snapshot GET returns 500 + checkpoint fails ->
        #    do NOT persist uncheckpointed pending entry, so retrying or reverting to `route: true` never deletes live route
        caddy1.fail_id_get_status = 500
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":443"],
                "adminUrl": caddy1.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end], "route": False}},
            }
        )
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        self.assertEqual(preview.load_pending_cleanups(self.repo), [])
        # Retrying under same conditions still keeps the live route intact
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        self.assertEqual(preview.load_pending_cleanups(self.repo), [])
        # Reverting config to `route: true` while GET 500 continues must also preserve the live route
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":443"],
                "adminUrl": caddy1.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end], "route": True}},
            }
        )
        tasks.sync_previews(self.repo)
        caddy1.fail_id_get_status = None
        self.assertEqual([r["@id"] for r in caddy1.servers_snapshot()[orig_srv]["routes"]], [rid])

        # 8) Move `:443` -> `:9443` where DELETE applies then drops response -> old route must be restored on `:443`
        caddy1.truncate_delete_response = True
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":9443"],
                "adminUrl": caddy1.base_url,
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        with self.assertRaises(SystemExit):
            tasks.sync_previews(self.repo)
        self.assertEqual([r["@id"] for r in caddy1.servers_snapshot()[orig_srv]["routes"]], [rid])

        # 9) `route: false` where DELETE applies then drops response + checkpoint fails -> old route restored on caddy1
        caddy1.truncate_delete_response = True
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":443"],
                "adminUrl": caddy1.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end], "route": False}},
            }
        )
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        self.assertEqual([r["@id"] for r in caddy1.servers_snapshot()[orig_srv]["routes"]], [rid])
        self.assertEqual(preview.load_pending_cleanups(self.repo), [])

        # 10) `adminUrl` caddy1 -> caddy2 where caddy1 DELETE drops response AND caddy2 strict POST returns 400
        #     -> old route must be restored on caddy1 (neither caddy left empty while ledger stays active)
        caddy1.truncate_delete_response = True
        caddy2.route_write_fail_status = 400
        caddy2.fail_route_writes_after = 0
        self._set_preview_config(
            {
                "domain": "mv.localhost",
                "scheme": "https",
                "listen": [":443"],
                "adminUrl": caddy2.base_url,
                "requireProxy": True,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        try:
            with self.assertRaises(SystemExit):
                tasks.sync_previews(self.repo)
        finally:
            caddy2.fail_route_writes_after = None
            caddy2.route_write_fail_status = 500
        self.assertEqual(caddy2.all_routes(), [])
        self.assertEqual([r["@id"] for r in caddy1.servers_snapshot()[orig_srv]["routes"]], [rid])

    def test_offline_sync_commits_per_task_and_restores_env_on_write_or_save_error(self) -> None:
        caddy = MockCaddyAdminServer().start()
        self.addCleanup(caddy.stop)
        port_start, port_end = _find_free_port_range(count=6, start_hint=47000)
        self._set_preview_config(
            {
                "domain": "offsync.localhost",
                "adminUrl": caddy.base_url,
                "services": {"web": {"env": "PORT", "portRange": [port_start, port_end]}},
            }
        )
        ta = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "OFF-S1", "--title", "S1"]).stdout)
        tb = json.loads(run_factory_git(["start", "--repo", str(self.repo), "--task", "OFF-S2", "--title", "S2"]).stdout)
        env_a = Path(ta["worktreePath"]) / ".factory" / "preview.env"
        env_b = Path(tb["worktreePath"]) / ".factory" / "preview.env"
        orig_env_a = env_a.read_text(encoding="utf-8")
        orig_env_b = env_b.read_text(encoding="utf-8")

        caddy.stop()

        # 1) If `save_tasks` fails on task A during offline sync, task A's env must be restored to original HTTPS
        with mock.patch("factory.tasks.save_tasks", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                tasks.sync_previews(self.repo)
        self.assertEqual(env_a.read_text(encoding="utf-8"), orig_env_a)
        self.assertEqual(tasks.load_tasks(self.repo)["OFF-S1"]["preview"]["proxyStatus"], "active")
        self.assertEqual(env_b.read_text(encoding="utf-8"), orig_env_b)

        # 2) If task B's env write raises PermissionError after task A succeeds, task A is checkpointed in both env & ledger,
        #    while task B stays unchanged in both env & ledger
        orig_write_env = preview.write_preview_env

        def _fail_b_write(wt: Path, tid: str, prev_rec: dict[str, Any]) -> Path:
            if tid == "OFF-S2":
                raise PermissionError("env unwritable")
            return orig_write_env(wt, tid, prev_rec)

        with mock.patch("factory.preview.write_preview_env", side_effect=_fail_b_write):
            with self.assertRaises(PermissionError):
                tasks.sync_previews(self.repo)
        saved = tasks.load_tasks(self.repo)
        self.assertEqual(saved["OFF-S1"]["preview"]["proxyStatus"], "fallback")
        self.assertIn(f"PREVIEW_URL=http://127.0.0.1:{ta['preview']['ports']['web']}\n", env_a.read_text(encoding="utf-8"))
        self.assertEqual(saved["OFF-S2"]["preview"]["proxyStatus"], "active")
        self.assertEqual(env_b.read_text(encoding="utf-8"), orig_env_b)

    def test_invalid_preview_config_fails_with_clear_error(self) -> None:
        self._set_preview_config({"services": {"web": {"portRange": [3100, 3110]}}})
        no_domain = run_factory_git(["start", "--repo", str(self.repo), "--task", "BAD-1", "--title", "bad"], check=False)
        self.assertNotEqual(no_domain.returncode, 0)
        self.assertIn("domain", no_domain.stderr)

        self._set_preview_config({"domain": "app.localhost", "services": {"web": {"portRange": [3200, 3100]}}})
        bad_range = run_factory_git(["start", "--repo", str(self.repo), "--task", "BAD-2", "--title", "bad"], check=False)
        self.assertNotEqual(bad_range.returncode, 0)
        self.assertIn("portRange", bad_range.stderr)


if __name__ == "__main__":
    unittest.main()
