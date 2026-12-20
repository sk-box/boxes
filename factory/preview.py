"""Per-task port allocation, `.factory/preview.env` generation, and Caddy Admin API routing.

Hides:
- Parsing and validation of `factory.json`'s optional `preview` block
- Collision-free TCP port allocation (excluding active tasks, pending-cleanup routes, live OS listeners, and Caddy listen ports)
- Explicit per-route lifecycle state (`unregistered` | `registered` | `uncertain` | `removed`)
- Persisting failed route deletions/rollbacks in `.factory/preview-pending.json` so retries survive task ID reuse
- Writing and removing worktree-local `.factory/preview.env` atomically
- Talking to a shared host Caddy Admin API via Python stdlib `urllib.request`
- Graceful fallback to `http://127.0.0.1:<port>` when Caddy is absent (unless `requireProxy: true`)
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
from typing import Any, Callable, Optional
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from factory import layout

DEFAULT_ADMIN_URL = "http://127.0.0.1:2019"
DEFAULT_SERVER_NAME = "sf_preview"
DEFAULT_SCHEME = "https"
DEFAULT_TIMEOUT_SECONDS = 3.0
PREVIEW_ENV_REL = Path(".factory") / "preview.env"
PENDING_CLEANUP_FILE = "preview-pending.json"
CLOSED_STATUSES = frozenset({"merged", "discarded"})
DELETABLE_ROUTE_STATES = frozenset({"registered", "uncertain"})

PREVIEW_MARKER_START = "<!-- factory-preview:start -->"
PREVIEW_MARKER_END = "<!-- factory-preview:end -->"
PREVIEW_SECTION_HEADING = "## Preview 環境（自動割り当て済み）"

_DNS_INVALID_RE = re.compile(r"[^a-z0-9-]+")
_MULTI_HYPHEN_RE = re.compile(r"-{2,}")
_ENV_INVALID_RE = re.compile(r"[^A-Z0-9_]+")
_ROUTE_ID_INVALID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MARKER_BLOCK_RE = re.compile(
    re.escape(PREVIEW_MARKER_START) + r".*?" + re.escape(PREVIEW_MARKER_END),
    re.DOTALL,
)
# Legacy markerless heading block: only match known auto-generated bullet formats so adjacent user bullets stay intact.
_LEGACY_GENERATED_LINE = (
    r"- (?:"
    r"env ファイル: `[^\n`]+`"
    r"|プロキシ状態: [^\n]+"
    r"|[A-Za-z0-9._-]+: `[A-Za-z0-9_]+=\d+` / Preview URL: `[^\n`]+`(?:（直接接続: `[^\n`]+`）)?"
    r"|注意: Caddy Admin API \([^\n]+"
    r")"
)
_HEADING_BLOCK_RE = re.compile(
    r"^" + re.escape(PREVIEW_SECTION_HEADING) + r"(?:\n" + _LEGACY_GENERATED_LINE + r")*",
    re.MULTILINE,
)


class CaddyError(RuntimeError):
    """Base error raised when interacting with Caddy Admin API."""


class CaddyUnavailableError(CaddyError):
    """Raised when the Caddy Admin API cannot be reached."""

    def __init__(self, message: str, *, connection_refused: bool = False) -> None:
        super().__init__(message)
        self.connection_refused = connection_refused


class CaddyWriteUncertainError(CaddyError):
    """Raised when a mutating request may have been applied by Caddy before failing/timing out."""


class CaddyApiError(CaddyError):
    """Raised when Caddy Admin API responds with an unexpected HTTP error."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.detail = message


@dataclass(frozen=True)
class PreviewServiceConfig:
    name: str
    env: str
    port_start: int
    port_end: int
    primary: bool
    subdomain_prefix: str
    route: bool
    url_env: str


@dataclass(frozen=True)
class PreviewConfig:
    domain: str
    scheme: str
    listen: tuple[str, ...]
    admin_url: str
    server_name: str
    require_proxy: bool
    services: tuple[PreviewServiceConfig, ...]


@dataclass(frozen=True)
class PlannedPreview:
    config: PreviewConfig
    ports: dict[str, int]
    services: dict[str, dict[str, Any]]


def _dns_label(text: str) -> str:
    cleaned = _DNS_INVALID_RE.sub("-", text.lower())
    cleaned = _MULTI_HYPHEN_RE.sub("-", cleaned).strip("-")
    if len(cleaned) > 63:
        cleaned = cleaned[:63].rstrip("-")
    return cleaned or "task"


def _env_key_fragment(text: str) -> str:
    cleaned = _ENV_INVALID_RE.sub("_", text.upper()).strip("_")
    return cleaned or "SERVICE"


def _route_id_fragment(text: str) -> str:
    cleaned = _ROUTE_ID_INVALID_RE.sub("-", text.strip()).strip("-")
    return cleaned or "item"


def _parse_port_range(raw: Any, label: str) -> tuple[int, int]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise SystemExit(f"Invalid `preview.{label}.portRange`: expected [start, end].")
    start, end = raw[0], raw[1]
    if isinstance(start, bool) or isinstance(end, bool) or not isinstance(start, int) or not isinstance(end, int):
        raise SystemExit(f"Invalid `preview.{label}.portRange`: start and end must be integers.")
    if start < 1 or end > 65535 or start > end:
        raise SystemExit(f"Invalid `preview.{label}.portRange`: must satisfy 1 <= start <= end <= 65535.")
    return start, end


def _parse_listen(raw: Any, scheme: str) -> tuple[str, ...]:
    if raw is None:
        return (":80",) if scheme == "http" else (":443",)
    if isinstance(raw, str):
        val = raw.strip()
        if not val:
            raise SystemExit("Invalid `preview.listen`: must not be empty.")
        return (val,)
    if isinstance(raw, list) and raw and all(isinstance(x, str) and x.strip() for x in raw):
        return tuple(x.strip() for x in raw)
    raise SystemExit("Invalid `preview.listen`: expected a non-empty string or list of listen addresses.")


def _extract_listen_port(listen_addr: str) -> Optional[int]:
    addr = listen_addr.strip()
    if ":" not in addr:
        return None
    port_part = addr.rsplit(":", 1)[1].strip()
    if not port_part.isdigit():
        return None
    port = int(port_part)
    return port if 1 <= port <= 65535 else None


def _listen_ports(listen: tuple[str, ...]) -> set[int]:
    return {p for p in (_extract_listen_port(a) for a in listen) if p is not None}


def _service_route_state(svc: dict[str, Any]) -> str:
    state = svc.get("routeState")
    if isinstance(state, str) and state in ("unregistered", "registered", "uncertain", "removed"):
        return state
    return "registered" if svc.get("proxied") is True else "unregistered"


def load_preview_config(cfg: Optional[dict[str, Any]]) -> Optional[PreviewConfig]:
    """Parse optional `preview` section from `factory.json`. Returns `None` when disabled/absent."""
    if not isinstance(cfg, dict):
        return None
    raw = cfg.get("preview")
    if raw is None or raw is False:
        return None
    if not isinstance(raw, dict):
        raise SystemExit("Invalid `preview` config in factory.json: expected an object.")
    if raw.get("enabled") is False:
        return None
    if not raw:
        return None

    domain = str(raw.get("domain") or "").strip().strip(".").lower()
    if not domain:
        raise SystemExit("Invalid `preview` config in factory.json: `domain` is required.")

    scheme = str(raw.get("scheme") or DEFAULT_SCHEME).strip().lower()
    if scheme not in ("http", "https"):
        raise SystemExit(f"Invalid `preview.scheme`: {scheme!r} (expected 'http' or 'https').")

    listen = _parse_listen(raw.get("listen"), scheme)
    env_admin = os.environ.get("FACTORY_CADDY_ADMIN_URL", "").strip()
    admin_url = str(raw.get("adminUrl") or env_admin or DEFAULT_ADMIN_URL).strip().rstrip("/")
    if not admin_url:
        admin_url = DEFAULT_ADMIN_URL

    server_name = str(raw.get("serverName") or DEFAULT_SERVER_NAME).strip() or DEFAULT_SERVER_NAME
    require_proxy = bool(raw.get("requireProxy", False))

    raw_services = raw.get("services")
    if raw_services is None and "portRange" in raw:
        raw_services = {
            "web": {
                "env": raw.get("env") or "PORT",
                "portRange": raw["portRange"],
                "primary": True,
                "route": raw.get("route", True),
            }
        }
    if not isinstance(raw_services, dict) or not raw_services:
        raise SystemExit("Invalid `preview` config in factory.json: non-empty `services` mapping is required.")

    explicit_primary = [name for name, spec in raw_services.items() if isinstance(spec, dict) and spec.get("primary") is True]
    if len(explicit_primary) > 1:
        raise SystemExit(f"Invalid `preview.services`: multiple services marked primary ({', '.join(explicit_primary)}).")
    primary_name = explicit_primary[0] if explicit_primary else next(iter(raw_services.keys()))

    parsed_services: list[PreviewServiceConfig] = []
    for svc_name, svc_spec in raw_services.items():
        if not isinstance(svc_name, str) or not svc_name.strip():
            raise SystemExit("Invalid `preview.services`: service name must be a non-empty string.")
        if not isinstance(svc_spec, dict):
            raise SystemExit(f"Invalid `preview.services.{svc_name}`: expected an object.")
        name = svc_name.strip()
        is_primary = name == primary_name
        start, end = _parse_port_range(svc_spec.get("portRange"), f"services.{name}")
        default_env = "PORT" if is_primary else f"{_env_key_fragment(name)}_PORT"
        env_name = str(svc_spec.get("env") or default_env).strip()
        if not env_name:
            raise SystemExit(f"Invalid `preview.services.{name}.env`: must not be empty.")
        if "subdomainPrefix" in svc_spec and svc_spec["subdomainPrefix"] is not None:
            sub_prefix = str(svc_spec["subdomainPrefix"])
        else:
            sub_prefix = "" if is_primary else f"{_dns_label(name)}-"
        route_enabled = bool(svc_spec.get("route", True))
        default_url_env = "PREVIEW_URL" if is_primary else f"PREVIEW_{_env_key_fragment(name)}_URL"
        url_env = str(svc_spec.get("urlEnv") or default_url_env).strip() or default_url_env
        parsed_services.append(
            PreviewServiceConfig(
                name=name,
                env=env_name,
                port_start=start,
                port_end=end,
                primary=is_primary,
                subdomain_prefix=sub_prefix,
                route=route_enabled,
                url_env=url_env,
            )
        )

    return PreviewConfig(
        domain=domain,
        scheme=scheme,
        listen=listen,
        admin_url=admin_url,
        server_name=server_name,
        require_proxy=require_proxy,
        services=tuple(parsed_services),
    )


def _pending_file(repo: Path) -> Path:
    return layout.state_file(repo, PENDING_CLEANUP_FILE)


def load_pending_cleanups(repo: Path) -> list[dict[str, Any]]:
    raw = layout.load_json(_pending_file(repo), [])
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict) and item.get("routeId"):
            out.append(dict(item))
    return out


def save_pending_cleanups(repo: Path, entries: list[dict[str, Any]]) -> None:
    path = _pending_file(repo)
    if not entries:
        if path.exists():
            try:
                path.unlink()
            except OSError:
                layout.save_json(path, [])
        return
    layout.save_json(path, entries)


def _merge_pending_entries(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in (*existing, *incoming):
        rid = str(item.get("routeId") or "").strip()
        admin = str(item.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/") or DEFAULT_ADMIN_URL
        if not rid:
            continue
        key = (admin, rid)
        merged = dict(by_key.get(key, {}))
        merged.update({k: v for k, v in item.items() if v is not None})
        merged["adminUrl"] = admin
        merged["routeId"] = rid
        by_key[key] = merged
    return list(by_key.values())


def _record_pending_entries(repo: Path, failed_entries: list[dict[str, Any]]) -> None:
    if not failed_entries:
        return
    merged = _merge_pending_entries(load_pending_cleanups(repo), failed_entries)
    save_pending_cleanups(repo, merged)


def _is_port_free(port: int, host: str = "127.0.0.1") -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _reserved_ports(
    tasks: dict[str, dict[str, Any]],
    pending: list[dict[str, Any]],
    listen: tuple[str, ...],
    exclude_task_id: Optional[str] = None,
) -> set[int]:
    """Collect ports reserved by active tasks, pending-cleanup routes, and Caddy's own listen addresses."""
    used: set[int] = set(_listen_ports(listen))
    for item in pending:
        p = item.get("port")
        if isinstance(p, int):
            used.add(p)
    for tid, rec in tasks.items():
        if tid == exclude_task_id or not isinstance(rec, dict):
            continue
        prev = rec.get("preview")
        if not isinstance(prev, dict):
            continue
        is_closed = rec.get("status") in CLOSED_STATUSES
        if is_closed:
            if prev.get("proxyStatus") != "pending_cleanup":
                continue
            pending_rids = {
                str(e.get("routeId") or "")
                for e in (prev.get("pendingCleanupRoutes") or [])
                if isinstance(e, dict)
            }
            svcs = prev.get("services")
            if isinstance(svcs, dict):
                for svc_rec in svcs.values():
                    if isinstance(svc_rec, dict) and isinstance(svc_rec.get("port"), int):
                        if str(svc_rec.get("routeId") or "") in pending_rids:
                            used.add(svc_rec["port"])
            continue
        svcs = prev.get("services")
        if isinstance(svcs, dict):
            for svc_rec in svcs.values():
                if isinstance(svc_rec, dict) and isinstance(svc_rec.get("port"), int):
                    used.add(svc_rec["port"])
        ports_map = prev.get("ports")
        if isinstance(ports_map, dict):
            for p in ports_map.values():
                if isinstance(p, int):
                    used.add(p)
    return used


def _reserved_routed_hosts_and_ids(
    tasks: dict[str, dict[str, Any]],
    pending: list[dict[str, Any]],
    target_admin_url: str,
    exclude_task_id: Optional[str] = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return `(host -> owner_label, route_id -> owner_label)` on `target_admin_url`.

    Pending cleanups on a different Caddy `adminUrl` (e.g. an old server during migration) do not block
    routing on `target_admin_url`, though their ports remain reserved globally via `_reserved_ports`.
    """
    norm_admin = target_admin_url.strip().rstrip("/")
    hosts: dict[str, str] = {}
    route_ids: dict[str, str] = {}

    for item in pending:
        item_admin = str(item.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/")
        if item_admin != norm_admin:
            continue
        owner = f"pending-cleanup:{item.get('taskId') or item.get('routeId')}"
        host = str(item.get("host") or "").strip().lower()
        rid = str(item.get("routeId") or "").strip()
        if host:
            hosts[host] = owner
        if rid:
            route_ids[rid] = owner

    for tid, rec in tasks.items():
        if tid == exclude_task_id or not isinstance(rec, dict):
            continue
        prev = rec.get("preview")
        if not isinstance(prev, dict):
            continue
        is_closed = rec.get("status") in CLOSED_STATUSES
        if is_closed and prev.get("proxyStatus") != "pending_cleanup":
            continue
        svcs = prev.get("services")
        if not isinstance(svcs, dict):
            continue
        pending_on_target = (
            {
                str(e.get("routeId") or "")
                for e in (prev.get("pendingCleanupRoutes") or [])
                if isinstance(e, dict)
                and str(e.get("adminUrl") or prev.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/") == norm_admin
            }
            if is_closed
            else set()
        )
        for svc_name, svc_rec in svcs.items():
            if not isinstance(svc_rec, dict) or svc_rec.get("route") is False:
                continue
            rid = str(svc_rec.get("routeId") or "").strip()
            if is_closed and rid not in pending_on_target:
                continue
            owner = f"pending-cleanup:{tid}/{svc_name}" if is_closed else f"{tid}/{svc_name}"
            host = str(svc_rec.get("host") or "").strip().lower()
            if host:
                hosts[host] = owner
            if rid:
                route_ids[rid] = owner
    return hosts, route_ids


def allocate_port(
    start: int,
    end: int,
    used_ports: set[int],
    port_probe: Callable[[int], bool] = _is_port_free,
) -> int:
    for port in range(start, end + 1):
        if port in used_ports:
            continue
        if port_probe(port):
            return port
    raise SystemExit(f"No free port available in range {start}-{end} (reserved: {sorted(used_ports)}).")


def build_service_host(task_id: str, domain: str, subdomain_prefix: str = "") -> str:
    label = _dns_label(f"{subdomain_prefix}{_dns_label(task_id)}")
    return f"{label}.{domain}"


def build_proxy_url(scheme: str, host: str, listen: tuple[str, ...]) -> str:
    default_port = 443 if scheme == "https" else 80
    ports = [p for p in (_extract_listen_port(a) for a in listen) if p is not None]
    if not ports or default_port in ports:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{ports[0]}"


def build_route_id(repo: Path | str, task_id: str, service_name: str) -> str:
    """Build a deterministic, repo-path-scoped Caddy `@id` that prevents cross-repo and slug collisions."""
    if isinstance(repo, Path):
        repo_canonical = os.path.realpath(str(repo))
        repo_label = repo.name
    else:
        repo_canonical = str(repo)
        repo_label = Path(repo).name or str(repo)
    digest = hashlib.sha256(f"{repo_canonical}\0{task_id}\0{service_name}".encode("utf-8")).hexdigest()[:10]
    return (
        f"sf:{_route_id_fragment(repo_label)}:{_route_id_fragment(task_id)}:"
        f"{_route_id_fragment(service_name)}:{digest}"
    )


def build_caddy_route(route_id: str, host: str, port: int) -> dict[str, Any]:
    return {
        "@id": route_id,
        "match": [{"host": [host]}],
        "handle": [
            {
                "handler": "reverse_proxy",
                "upstreams": [{"dial": f"127.0.0.1:{port}"}],
            }
        ],
        "terminal": True,
    }


def _caddy_setup_hint(admin_url: str) -> str:
    return (
        f"Caddy Admin API ({admin_url}) に接続できません。"
        "ホストで共有 Caddy を起動してください（例: macOS は `brew install caddy && brew services start caddy`、"
        "Linux は `sudo systemctl start caddy`、または `caddy run`）。"
    )


def _server_config_for_scheme(listen: tuple[str, ...], scheme: str) -> dict[str, Any]:
    srv: dict[str, Any] = {"listen": list(listen), "routes": []}
    if scheme == "http":
        # Prevent Caddy Automatic HTTPS from upgrading non-:80 HTTP preview servers (e.g. `:8080`) to TLS.
        srv["automatic_https"] = {"disable": True}
    return srv


def _matching_listen_addrs(srv: dict[str, Any], listen: tuple[str, ...]) -> tuple[str, ...]:
    srv_listen = srv.get("listen")
    if not isinstance(srv_listen, list) or not srv_listen:
        return ()
    wanted = set(listen)
    return tuple(str(a).strip() for a in srv_listen if str(a).strip() in wanted)


def _server_matches_scheme_and_listen(srv: dict[str, Any], listen: tuple[str, ...], scheme: str) -> bool:
    matched = _matching_listen_addrs(srv, listen)
    if not matched:
        return False

    auto_https = srv.get("automatic_https")
    auto_disabled = isinstance(auto_https, dict) and auto_https.get("disable") is True
    has_tls_policies = bool(srv.get("tls_connection_policies"))
    actual = {str(a).strip() for a in srv.get("listen", [])}

    if scheme == "http":
        if has_tls_policies:
            return False
        actual_ports = {_extract_listen_port(a) for a in actual}
        return auto_disabled or actual_ports == {80}
    return not auto_disabled


def _pick_free_server_name(base: str, scheme: str, listen: tuple[str, ...], existing: dict[str, Any]) -> str:
    if base not in existing:
        return base
    ports = [str(p) for p in (_extract_listen_port(a) for a in listen) if p is not None]
    suffix = f"{scheme}_{ports[0]}" if ports else scheme
    cand = f"{base}_{suffix}"
    if cand not in existing:
        return cand
    i = 2
    while f"{cand}_{i}" in existing:
        i += 1
    return f"{cand}_{i}"


class CaddyClient:
    """Minimal stdlib HTTP client for Caddy v2 Admin API."""

    def __init__(self, admin_url: str = DEFAULT_ADMIN_URL, timeout: Optional[float] = None) -> None:
        self.admin_url = admin_url.rstrip("/")
        self.timeout = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout

    def _request(self, method: str, path: str, payload: Any = None) -> tuple[int, Any]:
        url = f"{self.admin_url}{path}"
        headers = {"Accept": "application/json"}
        data: Optional[bytes] = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urlrequest.Request(url, data=data, headers=headers, method=method)
        try:
            with urlrequest.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return resp.status, None
                try:
                    return resp.status, json.loads(raw)
                except json.JSONDecodeError:
                    return resp.status, raw
        except urlerror.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()
            except (OSError, http.client.HTTPException):
                body = str(exc)
            finally:
                exc.close()
            raise CaddyApiError(exc.code, body[:400]) from exc
        except urlerror.URLError as exc:
            refused = isinstance(getattr(exc, "reason", None), ConnectionRefusedError)
            raise CaddyUnavailableError(str(exc), connection_refused=refused) from exc
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            refused = isinstance(exc, ConnectionRefusedError)
            raise CaddyUnavailableError(str(exc), connection_refused=refused) from exc

    def ping(self) -> Any:
        _, body = self._request("GET", "/config/")
        return body

    def _is_unknown_id_error(self, exc: CaddyApiError) -> bool:
        if exc.status == 404:
            return True
        if exc.status in (400, 500):
            low = exc.detail.lower()
            if "unknown object id" in low or "invalid traversal" in low or "not found" in low:
                return True
        return False

    def _set_object_key(self, parent_dict: dict[str, Any], key: str, path: str, value: Any) -> None:
        method = "PATCH" if key in parent_dict else "PUT"
        self._request(method, path, value)

    def _find_route_server(self, cfg: Any, route_id: str) -> Optional[str]:
        if not isinstance(cfg, dict):
            return None
        servers = cfg.get("apps", {}).get("http", {}).get("servers", {})
        if not isinstance(servers, dict):
            return None
        for srv_name, srv in servers.items():
            if not isinstance(srv, dict):
                continue
            routes = srv.get("routes")
            if isinstance(routes, list) and any(isinstance(r, dict) and r.get("@id") == route_id for r in routes):
                return srv_name
        return None

    def ensure_server(
        self,
        preferred_name: str,
        listen: tuple[str, ...],
        scheme: str = DEFAULT_SCHEME,
    ) -> tuple[str, tuple[str, ...]]:
        """Ensure an HTTP server matching `listen` and `scheme` exists in Caddy."""
        cfg = self.ping()
        server_obj = _server_config_for_scheme(listen, scheme)

        if not isinstance(cfg, dict) or not cfg:
            self._request("POST", "/load", {"apps": {"http": {"servers": {preferred_name: server_obj}}}})
            return preferred_name, listen

        apps = cfg.get("apps")
        if not isinstance(apps, dict):
            self._set_object_key(cfg, "apps", "/config/apps", {"http": {"servers": {preferred_name: server_obj}}})
            return preferred_name, listen

        http_app = apps.get("http")
        if not isinstance(http_app, dict):
            self._set_object_key(apps, "http", "/config/apps/http", {"servers": {preferred_name: server_obj}})
            return preferred_name, listen

        servers = http_app.get("servers")
        if not isinstance(servers, dict):
            self._set_object_key(http_app, "servers", "/config/apps/http/servers", {preferred_name: server_obj})
            return preferred_name, listen

        chosen: Optional[str] = None
        if (
            preferred_name in servers
            and isinstance(servers[preferred_name], dict)
            and _server_matches_scheme_and_listen(servers[preferred_name], listen, scheme)
        ):
            chosen = preferred_name
        else:
            for name, srv in servers.items():
                if isinstance(srv, dict) and _server_matches_scheme_and_listen(srv, listen, scheme):
                    chosen = name
                    break

        if chosen is None:
            new_name = _pick_free_server_name(preferred_name, scheme, listen, servers)
            enc_name = urlparse.quote(new_name, safe="")
            self._request("PUT", f"/config/apps/http/servers/{enc_name}", server_obj)
            return new_name, listen

        chosen_srv = servers[chosen]
        if not isinstance(chosen_srv.get("routes"), list):
            enc_chosen = urlparse.quote(chosen, safe="")
            self._set_object_key(chosen_srv, "routes", f"/config/apps/http/servers/{enc_chosen}/routes", [])
        effective_listen = _matching_listen_addrs(chosen_srv, listen) or listen
        return chosen, effective_listen

    def _mutate_request(self, method: str, path: str, payload: Any = None) -> tuple[int, Any]:
        """Send a mutating request; wrap non-refused transport failures / 5xx as `CaddyWriteUncertainError`."""
        try:
            return self._request(method, path, payload)
        except CaddyUnavailableError as exc:
            if exc.connection_refused:
                raise
            raise CaddyWriteUncertainError(str(exc)) from exc
        except CaddyApiError as exc:
            if exc.status >= 500:
                raise CaddyWriteUncertainError(str(exc)) from exc
            raise

    def _infer_server_scheme(self, srv: dict[str, Any]) -> str:
        auto_https = srv.get("automatic_https")
        if isinstance(auto_https, dict) and auto_https.get("disable") is True:
            return "http"
        ports = {_extract_listen_port(str(a)) for a in (srv.get("listen") or [])}
        if ports == {80} and not srv.get("tls_connection_policies"):
            return "http"
        return "https"

    def snapshot_route(self, route_id: str) -> Optional[dict[str, Any]]:
        """Capture a route's full placement snapshot (`route`, `serverName`, `listen`, `scheme`, `adminUrl`)."""
        enc_id = urlparse.quote(route_id, safe="")
        try:
            _, existing_obj = self._request("GET", f"/id/{enc_id}")
        except CaddyApiError as exc:
            if self._is_unknown_id_error(exc):
                return None
            raise
        if not isinstance(existing_obj, dict):
            return None
        cfg = self.ping()
        owner_srv = self._find_route_server(cfg, route_id)
        servers = cfg.get("apps", {}).get("http", {}).get("servers", {}) if isinstance(cfg, dict) else {}
        srv_obj = servers.get(owner_srv) if (owner_srv and isinstance(servers, dict)) else None
        listen_raw = srv_obj.get("listen") if isinstance(srv_obj, dict) else None
        listen_tuple = tuple(str(a).strip() for a in listen_raw) if isinstance(listen_raw, list) and listen_raw else (":443",)
        scheme = self._infer_server_scheme(srv_obj) if isinstance(srv_obj, dict) else DEFAULT_SCHEME
        return {
            "adminUrl": self.admin_url,
            "routeId": route_id,
            "previousRoute": dict(existing_obj),
            "serverName": owner_srv or DEFAULT_SERVER_NAME,
            "listen": listen_tuple,
            "scheme": scheme,
        }

    def restore_route(self, route: dict[str, Any], preferred_server: str, listen: tuple[str, ...], scheme: str) -> None:
        """Restore a previously captured route snapshot onto its original server/listen placement."""
        route_id = str(route["@id"])
        enc_id = urlparse.quote(route_id, safe="")
        try:
            self._request("GET", f"/id/{enc_id}")
            exists = True
        except CaddyApiError as exc:
            if self._is_unknown_id_error(exc):
                exists = False
            else:
                raise
        if exists:
            cfg = self.ping()
            owner_srv = self._find_route_server(cfg, route_id)
            servers = cfg.get("apps", {}).get("http", {}).get("servers", {}) if isinstance(cfg, dict) else {}
            if (
                owner_srv == preferred_server
                and isinstance(servers, dict)
                and isinstance(servers.get(owner_srv), dict)
                and _server_matches_scheme_and_listen(servers[owner_srv], listen, scheme)
            ):
                self._mutate_request("PATCH", f"/id/{enc_id}", route)
                return
            self.delete_route(route_id)
        server_key, _ = self.ensure_server(preferred_server, listen, scheme=scheme)
        enc_srv = urlparse.quote(server_key, safe="")
        _, existing_routes = self._request("GET", f"/config/apps/http/servers/{enc_srv}/routes")
        if isinstance(existing_routes, list) and existing_routes:
            self._mutate_request("PUT", f"/config/apps/http/servers/{enc_srv}/routes/0", route)
        else:
            self._mutate_request("POST", f"/config/apps/http/servers/{enc_srv}/routes", route)

    def upsert_route(
        self,
        route: dict[str, Any],
        preferred_server: str,
        listen: tuple[str, ...],
        scheme: str = DEFAULT_SCHEME,
    ) -> tuple[str, tuple[str, ...], Optional[dict[str, Any]]]:
        """Create or update a route identified by `@id`.

        Returns `(server_key, effective_listen, previous_snapshot)` where `previous_snapshot` is `None`
        when newly created, or the prior placement snapshot dict when an existing route was updated/moved.
        """
        route_id = str(route["@id"])
        enc_id = urlparse.quote(route_id, safe="")
        prev_snapshot = self.snapshot_route(route_id)
        exists = prev_snapshot is not None

        if exists and prev_snapshot is not None:
            cfg = self.ping()
            owner_srv = prev_snapshot["serverName"]
            servers = cfg.get("apps", {}).get("http", {}).get("servers", {}) if isinstance(cfg, dict) else {}
            if (
                owner_srv
                and isinstance(servers, dict)
                and isinstance(servers.get(owner_srv), dict)
                and _server_matches_scheme_and_listen(servers[owner_srv], listen, scheme)
            ):
                try:
                    self._mutate_request("PATCH", f"/id/{enc_id}", route)
                except CaddyWriteUncertainError as exc:
                    exc.previous_snapshot = prev_snapshot  # type: ignore[attr-defined]
                    raise
                effective_listen = _matching_listen_addrs(servers[owner_srv], listen) or listen
                return owner_srv, effective_listen, prev_snapshot

            # Prepare destination server BEFORE deleting the old route so server-creation failures never drop it.
            server_key, effective_listen = self.ensure_server(preferred_server, listen, scheme=scheme)
            enc_srv = urlparse.quote(server_key, safe="")
            try:
                self.delete_route(route_id)
                _, existing_routes = self._request("GET", f"/config/apps/http/servers/{enc_srv}/routes")
                if isinstance(existing_routes, list) and existing_routes:
                    self._mutate_request("PUT", f"/config/apps/http/servers/{enc_srv}/routes/0", route)
                else:
                    self._mutate_request("POST", f"/config/apps/http/servers/{enc_srv}/routes", route)
            except CaddyError as exc:
                # Old route deletion was attempted; attach its snapshot on ANY failure (including dropped DELETE response) for restore.
                exc.previous_snapshot = prev_snapshot  # type: ignore[attr-defined]
                raise
            return server_key, effective_listen, prev_snapshot

        server_key, effective_listen = self.ensure_server(preferred_server, listen, scheme=scheme)
        enc_srv = urlparse.quote(server_key, safe="")
        _, existing_routes = self._request("GET", f"/config/apps/http/servers/{enc_srv}/routes")
        if isinstance(existing_routes, list) and existing_routes:
            self._mutate_request("PUT", f"/config/apps/http/servers/{enc_srv}/routes/0", route)
        else:
            self._mutate_request("POST", f"/config/apps/http/servers/{enc_srv}/routes", route)
        return server_key, effective_listen, None

    def delete_route(self, route_id: str) -> bool:
        """Delete a route by `@id`. Returns True if deleted, False if already absent."""
        enc_id = urlparse.quote(route_id, safe="")
        try:
            self._request("DELETE", f"/id/{enc_id}")
            return True
        except CaddyApiError as exc:
            if self._is_unknown_id_error(exc):
                return False
            raise


def preview_env_path(wt_path: Path) -> Path:
    return wt_path / PREVIEW_ENV_REL


def remove_preview_env(wt_path: Optional[Path], preview_rec: Optional[dict[str, Any]] = None) -> bool:
    """Remove `.factory/preview.env` only when `preview_rec` confirms it was generated by software-factory."""
    if not isinstance(preview_rec, dict):
        return False
    env_file_raw = preview_rec.get("envFile")
    target: Optional[Path] = None
    if isinstance(env_file_raw, str) and env_file_raw.strip():
        target = Path(env_file_raw)
    elif wt_path is not None:
        target = preview_env_path(wt_path)
    if not target:
        return False
    if target.is_file() or target.is_symlink():
        try:
            target.unlink()
            return True
        except OSError:
            return False
    return False


def build_preview_env_map(task_id: str, preview_rec: dict[str, Any]) -> dict[str, str]:
    env_map: dict[str, str] = {
        "FACTORY_TASK_ID": task_id,
        "FACTORY_PREVIEW_PROXY_STATUS": str(preview_rec.get("proxyStatus") or "fallback"),
    }
    svcs = preview_rec.get("services")
    if isinstance(svcs, dict):
        for svc_name, svc in svcs.items():
            if not isinstance(svc, dict):
                continue
            port = svc.get("port")
            env_var = str(svc.get("env") or "").strip()
            url_env = str(svc.get("urlEnv") or "").strip()
            url = str(svc.get("url") or "").strip()
            fallback_url = str(svc.get("fallbackUrl") or "").strip()
            frag = _env_key_fragment(svc_name)
            if env_var and isinstance(port, int):
                env_map[env_var] = str(port)
            if isinstance(port, int):
                env_map[f"PREVIEW_{frag}_PORT"] = str(port)
            if url_env and url:
                env_map[url_env] = url
            if url:
                env_map[f"PREVIEW_{frag}_URL"] = url
            if fallback_url:
                env_map[f"PREVIEW_{frag}_FALLBACK_URL"] = fallback_url
    return env_map


def format_dotenv(task_id: str, env_map: dict[str, str]) -> str:
    lines = [f"# Generated by software-factory preview (task: {task_id})"]
    for key, val in env_map.items():
        if re.search(r"[\s#\"'\\]", val):
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{key}="{escaped}"')
        else:
            lines.append(f"{key}={val}")
    return "\n".join(lines) + "\n"


def write_preview_env(wt_path: Path, task_id: str, preview_rec: dict[str, Any]) -> Path:
    target = preview_env_path(wt_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = format_dotenv(task_id, build_preview_env_map(task_id, preview_rec))
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _delete_route_entries(
    entries: list[dict[str, Any]],
    client_factory: Callable[[str], CaddyClient] = CaddyClient,
) -> tuple[list[str], list[str], list[dict[str, Any]], list[str]]:
    """Attempt deletion of route entries; returns `(removed, already_absent, failed_entries, warnings)`."""
    removed: list[str] = []
    already_absent: list[str] = []
    failed_entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    clients: dict[str, CaddyClient] = {}
    failed_admins: set[str] = set()

    for entry in entries:
        admin_url = str(entry.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/") or DEFAULT_ADMIN_URL
        rid = str(entry.get("routeId") or "").strip()
        if not rid:
            continue
        if admin_url in failed_admins:
            failed_entries.append(dict(entry))
            continue
        client = clients.setdefault(admin_url, client_factory(admin_url))
        try:
            if client.delete_route(rid):
                removed.append(rid)
            else:
                already_absent.append(rid)
        except CaddyError as exc:
            failed_admins.add(admin_url)
            failed_entries.append(dict(entry))
            warnings.append(f"Caddy Admin API ({admin_url}) に接続できずルート削除を保留しました（理由: {exc}）。")
    return removed, already_absent, failed_entries, warnings


def _rollback_or_record_pending(
    repo: Path,
    entries: list[dict[str, Any]],
    client_factory: Callable[[str], CaddyClient] = CaddyClient,
    *,
    updated_snapshots: Optional[list[dict[str, Any]]] = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Roll back newly created routes (delete or record pending) and restore previously updated/deleted routes.

    Returns `(failed_delete_entries, restore_warnings)`.
    """
    restore_warnings: list[str] = []
    if updated_snapshots:
        for snap in reversed(updated_snapshots):
            admin_url = str(snap.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/") or DEFAULT_ADMIN_URL
            prev_route = snap.get("previousRoute")
            if not isinstance(prev_route, dict) or not prev_route.get("@id"):
                continue
            srv = str(snap.get("serverName") or DEFAULT_SERVER_NAME)
            listen = tuple(snap.get("listen") or (":443",))
            scheme = str(snap.get("scheme") or DEFAULT_SCHEME)
            try:
                client_factory(admin_url).restore_route(prev_route, srv, listen, scheme)
            except CaddyError as exc:
                msg = (
                    f"Caddy ルート `{prev_route.get('@id')}` ({admin_url}) のロールバック復元に失敗しました"
                    f"（理由: {exc}）。`factory-git preview sync` で再同期してください。"
                )
                restore_warnings.append(msg)
                sys.stderr.write(f"[preview] {msg}\n")
    if not entries:
        return [], restore_warnings
    _, _, failed, _ = _delete_route_entries(list(reversed(entries)), client_factory=client_factory)
    if failed:
        _record_pending_entries(repo, failed)
    return failed, restore_warnings


def _apply_routes_to_caddy(
    repo: Path,
    task_id: str,
    pcfg: PreviewConfig,
    services_rec: dict[str, dict[str, Any]],
    client_factory: Callable[[str], CaddyClient] = CaddyClient,
) -> tuple[str, Optional[str], Optional[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Register/update all routable services in Caddy; rolls back creates and restores updates on error.

    Returns `(proxy_status, server_used, warning, created_entries, updated_snapshots)`.
    """
    routable = [
        (name, svc)
        for name, svc in services_rec.items()
        if svc.get("route") is not False and svc.get("routeId")
    ]
    if not routable:
        for svc in services_rec.values():
            svc["proxied"] = False
            svc["url"] = svc["fallbackUrl"]
            if _service_route_state(svc) != "removed":
                svc["routeState"] = "unregistered"
        return "disabled", None, None, [], []

    client = client_factory(pcfg.admin_url)
    server_used: Optional[str] = None
    created_entries: list[dict[str, Any]] = []
    updated_snapshots: list[dict[str, Any]] = []
    current_entry: Optional[dict[str, Any]] = None
    try:
        for _name, svc in routable:
            rid = str(svc["routeId"])
            current_entry = {
                "adminUrl": pcfg.admin_url,
                "routeId": rid,
                "port": int(svc["port"]),
                "host": str(svc["host"]),
                "taskId": task_id,
            }
            route_payload = build_caddy_route(rid, svc["host"], int(svc["port"]))
            srv_key, effective_listen, prev_snapshot = client.upsert_route(
                route_payload,
                pcfg.server_name,
                pcfg.listen,
                scheme=pcfg.scheme,
            )
            if prev_snapshot is None:
                created_entries.append(current_entry)
            else:
                updated_snapshots.append(prev_snapshot)
            current_entry = None
            server_used = srv_key
            actual_proxy_url = build_proxy_url(pcfg.scheme, svc["host"], effective_listen)
            svc["proxyUrl"] = actual_proxy_url
            svc["proxied"] = True
            svc["routeState"] = "registered"
            svc["url"] = actual_proxy_url
            svc["adminUrl"] = pcfg.admin_url
        for _name, svc in services_rec.items():
            if svc.get("route") is False or not svc.get("routeId"):
                svc["proxied"] = False
                svc["url"] = svc["fallbackUrl"]
                if _service_route_state(svc) != "removed":
                    svc["routeState"] = "unregistered"
        return "active", server_used, None, created_entries, updated_snapshots
    except CaddyError as exc:
        rollback_creates = list(created_entries)
        rollback_updates = list(updated_snapshots)
        prev_snap = getattr(exc, "previous_snapshot", None)
        if isinstance(prev_snap, dict):
            rollback_updates.append(prev_snap)
        elif isinstance(exc, CaddyWriteUncertainError) and current_entry is not None:
            rollback_creates.append(current_entry)
        failed_rollback, restore_warnings = _rollback_or_record_pending(
            repo,
            rollback_creates,
            client_factory=lambda _u: client,
            updated_snapshots=rollback_updates,
        )
        failed_rids = {e["routeId"] for e in failed_rollback}
        if pcfg.require_proxy:
            extra = f" {' '.join(restore_warnings)}" if restore_warnings else ""
            raise SystemExit(f"{_caddy_setup_hint(pcfg.admin_url)} ({exc}){extra}")
        rolled_rids = {e["routeId"] for e in rollback_creates}
        for _name, svc in services_rec.items():
            rid = str(svc.get("routeId") or "")
            svc["proxied"] = False
            svc["url"] = svc["fallbackUrl"]
            if rid and rid in failed_rids:
                svc["routeState"] = "uncertain"
                svc["adminUrl"] = pcfg.admin_url
            elif rid and rid in rolled_rids:
                svc["routeState"] = "unregistered"
            elif svc.get("routeState") is None:
                svc["routeState"] = "unregistered"
        first_fallback = next((svc["fallbackUrl"] for svc in services_rec.values()), "http://127.0.0.1")
        warning = (
            f"Caddy Admin API ({pcfg.admin_url}) に接続できなかったため {first_fallback} へフォールバックしました"
            f"（理由: {exc}）。Caddy 起動後に `factory-git preview sync` でルートを同期できます。"
        )
        if restore_warnings:
            warning = f"{warning} {' '.join(restore_warnings)}"
        return "fallback", None, warning, [], []


def _primary_service_summary(services_rec: dict[str, dict[str, Any]]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    primary = next((s for s in services_rec.values() if s.get("primary")), None)
    if primary is None and services_rec:
        primary = next(iter(services_rec.values()))
    if not primary:
        return None, None, None
    return primary.get("host"), primary.get("url"), primary.get("fallbackUrl")


def _plan_services_for_task(
    repo: Path,
    task_id: str,
    pcfg: PreviewConfig,
    used_ports: set[int],
    active_hosts: dict[str, str],
    active_rids: dict[str, str],
    *,
    port_probe: Callable[[int], bool] = _is_port_free,
) -> tuple[dict[str, int], dict[str, dict[str, Any]]]:
    services_rec: dict[str, dict[str, Any]] = {}
    ports_map: dict[str, int] = {}

    for svc in pcfg.services:
        host = build_service_host(task_id, pcfg.domain, svc.subdomain_prefix)
        route_id = build_route_id(repo, task_id, svc.name) if svc.route else None
        if svc.route:
            host_key = host.lower()
            if host_key in active_hosts:
                raise SystemExit(
                    f"Preview host collision for `{task_id}/{svc.name}`: `{host}` is already used by `{active_hosts[host_key]}`."
                )
            if route_id and route_id in active_rids:
                raise SystemExit(
                    f"Preview route ID collision for `{task_id}/{svc.name}`: `{route_id}` is already used by `{active_rids[route_id]}`."
                )
            active_hosts[host_key] = f"{task_id}/{svc.name}"
            if route_id:
                active_rids[route_id] = f"{task_id}/{svc.name}"

        port = allocate_port(svc.port_start, svc.port_end, used_ports, port_probe=port_probe)
        used_ports.add(port)
        ports_map[svc.name] = port
        proxy_url = build_proxy_url(pcfg.scheme, host, pcfg.listen)
        fallback_url = f"http://127.0.0.1:{port}"
        services_rec[svc.name] = {
            "env": svc.env,
            "urlEnv": svc.url_env,
            "port": port,
            "primary": svc.primary,
            "route": svc.route,
            "host": host,
            "proxyUrl": proxy_url,
            "fallbackUrl": fallback_url,
            "url": fallback_url,
            "routeId": route_id,
            "proxied": False,
            "routeState": "unregistered",
        }

    return ports_map, services_rec


def plan_task_preview(
    repo: Path,
    task_id: str,
    cfg: Optional[dict[str, Any]],
    tasks: dict[str, dict[str, Any]],
    *,
    port_probe: Callable[[int], bool] = _is_port_free,
    client_factory: Callable[[str], CaddyClient] = CaddyClient,
) -> Optional[PlannedPreview]:
    """Validate config, proxy readiness, ports, and host/ID uniqueness BEFORE creating a worktree."""
    pcfg = load_preview_config(cfg)
    if not pcfg:
        return None

    if pcfg.require_proxy:
        client = client_factory(pcfg.admin_url)
        try:
            client.ping()
        except CaddyError as exc:
            raise SystemExit(f"{_caddy_setup_hint(pcfg.admin_url)} ({exc})")

    pending = load_pending_cleanups(repo)
    listen_ports = _listen_ports(pcfg.listen)
    existing_allocated = _reserved_ports(tasks, pending, listen=(), exclude_task_id=task_id)
    listen_overlap = sorted(existing_allocated & listen_ports)
    if listen_overlap:
        raise SystemExit(
            f"Preview listen port conflict: Caddy listen {list(pcfg.listen)} overlaps existing allocated/pending port(s) {listen_overlap}."
        )
    used_ports = existing_allocated | listen_ports
    active_hosts, active_rids = _reserved_routed_hosts_and_ids(tasks, pending, pcfg.admin_url, exclude_task_id=task_id)
    ports_map, services_rec = _plan_services_for_task(
        repo,
        task_id,
        pcfg,
        used_ports,
        active_hosts,
        active_rids,
        port_probe=port_probe,
    )
    return PlannedPreview(config=pcfg, ports=ports_map, services=services_rec)


def activate_task_preview(
    repo: Path,
    task_id: str,
    wt_path: Path,
    plan: Optional[PlannedPreview],
    *,
    client_factory: Callable[[str], CaddyClient] = CaddyClient,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Register planned routes in Caddy and write `<wt>/.factory/preview.env` (rolling back/pending on error)."""
    if plan is None:
        return None, None

    pcfg = plan.config
    services_rec = {k: dict(v) for k, v in plan.services.items()}
    proxy_status, server_used, warning, created_entries, updated_snapshots = _apply_routes_to_caddy(
        repo,
        task_id,
        pcfg,
        services_rec,
        client_factory=client_factory,
    )
    primary_host, primary_url, primary_fallback = _primary_service_summary(services_rec)

    preview_rec: dict[str, Any] = {
        "domain": pcfg.domain,
        "scheme": pcfg.scheme,
        "adminUrl": pcfg.admin_url,
        "serverName": server_used or pcfg.server_name,
        "proxyStatus": proxy_status,
        "host": primary_host,
        "url": primary_url,
        "fallbackUrl": primary_fallback,
        "ports": dict(plan.ports),
        "services": services_rec,
        "envFile": str(preview_env_path(wt_path)),
    }
    if warning:
        preview_rec["warning"] = warning

    try:
        write_preview_env(wt_path, task_id, preview_rec)
    except BaseException:
        _rollback_or_record_pending(
            repo,
            created_entries,
            client_factory=client_factory,
            updated_snapshots=updated_snapshots,
        )
        raise
    return preview_rec, warning


def _collect_cleanup_entries(task_id: str, prev: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect only routes that were actually registered or are uncertain/pending cleanup."""
    default_admin = str(prev.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/") or DEFAULT_ADMIN_URL
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(item: dict[str, Any]) -> None:
        a = str(item.get("adminUrl") or default_admin).strip().rstrip("/") or default_admin
        r = str(item.get("routeId") or "").strip()
        if not r or (a, r) in seen:
            return
        seen.add((a, r))
        out: dict[str, Any] = {"adminUrl": a, "routeId": r, "taskId": str(item.get("taskId") or task_id)}
        if isinstance(item.get("port"), int):
            out["port"] = item["port"]
        if item.get("host"):
            out["host"] = str(item["host"])
        entries.append(out)

    pending = prev.get("pendingCleanupRoutes")
    if isinstance(pending, list):
        for item in pending:
            if isinstance(item, dict) and item.get("routeId"):
                _add(item)

    svcs = prev.get("services")
    if isinstance(svcs, dict):
        for svc in svcs.values():
            if not isinstance(svc, dict) or not svc.get("routeId"):
                continue
            if _service_route_state(svc) not in DELETABLE_ROUTE_STATES:
                continue
            _add(
                {
                    "adminUrl": svc.get("adminUrl") or default_admin,
                    "routeId": svc["routeId"],
                    "port": svc.get("port"),
                    "host": svc.get("host"),
                    "taskId": task_id,
                }
            )
    return entries


def teardown_task_preview(
    repo: Path,
    cfg: Optional[dict[str, Any]],
    task: dict[str, Any],
    *,
    client_factory: Callable[[str], CaddyClient] = CaddyClient,
) -> Optional[dict[str, Any]]:
    """Remove Caddy routes that were registered/uncertain on `task`.

    Routes never registered in Caddy (`unregistered`) are released immediately without calling Caddy.
    Failed deletions are persisted in `.factory/preview-pending.json` until Caddy confirms deletion.
    """
    prev = task.get("preview")
    if not isinstance(prev, dict):
        return None

    task_id = str(task.get("taskId") or "")
    entries = _collect_cleanup_entries(task_id, prev)
    svcs = prev.get("services")
    if not entries:
        prev["proxyStatus"] = "removed"
        prev.pop("pendingCleanupRoutes", None)
        if isinstance(svcs, dict):
            for s in svcs.values():
                if isinstance(s, dict):
                    s["proxied"] = False
                    s["routeState"] = "removed"
        return {"removed": [], "alreadyAbsent": [], "skipped": True}

    removed, already_absent, failed_entries, warnings = _delete_route_entries(entries, client_factory=client_factory)
    failed_rids = {e["routeId"] for e in failed_entries}
    if isinstance(svcs, dict):
        for s in svcs.values():
            if not isinstance(s, dict):
                continue
            rid = str(s.get("routeId") or "")
            if rid and rid in failed_rids:
                s["proxied"] = False
                s["routeState"] = "uncertain"
            else:
                s["proxied"] = False
                s["routeState"] = "removed"

    existing_pending = load_pending_cleanups(repo)
    cleared_keys = {
        (str(e["adminUrl"]), str(e["routeId"]))
        for e in entries
        if str(e["routeId"]) in set(removed) | set(already_absent)
    }
    remaining_pending = [
        item
        for item in existing_pending
        if (str(item.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/"), str(item.get("routeId") or ""))
        not in cleared_keys
    ]
    merged_pending = _merge_pending_entries(remaining_pending, failed_entries)
    save_pending_cleanups(repo, merged_pending)

    if failed_entries:
        prev["pendingCleanupRoutes"] = failed_entries
        prev["proxyStatus"] = "pending_cleanup"
        return {
            "removed": removed,
            "alreadyAbsent": already_absent,
            "pendingCleanup": failed_entries,
            "skipped": True,
            "warning": " ".join(warnings),
        }

    prev.pop("pendingCleanupRoutes", None)
    prev["proxyStatus"] = "removed"
    return {
        "removed": removed,
        "alreadyAbsent": already_absent,
    }


def _snapshot_env_file(wt_dir: Optional[Path]) -> tuple[Optional[Path], bool, Optional[bytes]]:
    if wt_dir is None:
        return None, False, None
    env_target = preview_env_path(wt_dir)
    if env_target.is_file():
        return env_target, True, env_target.read_bytes()
    return env_target, False, None


def _commit_task_preview_checkpoint(
    tid: str,
    rec: dict[str, Any],
    new_prev: dict[str, Any],
    wt_dir: Optional[Path],
    env_snapshot: tuple[Optional[Path], bool, Optional[bytes]],
    tasks: dict[str, dict[str, Any]],
    save_checkpoint: Optional[Callable[[dict[str, dict[str, Any]]], None]],
    *,
    on_failure: Optional[Callable[[], None]] = None,
) -> None:
    """Atomically write `.factory/preview.env` and persist `tasks.json`, restoring both on failure."""
    had_prev = "preview" in rec
    orig_prev = rec.get("preview")
    env_target, had_env, orig_env_bytes = env_snapshot
    try:
        if wt_dir is not None:
            new_prev["envFile"] = str(write_preview_env(wt_dir, tid, new_prev))
        rec["preview"] = new_prev
        if save_checkpoint:
            save_checkpoint(tasks)
    except BaseException:
        if had_prev:
            rec["preview"] = orig_prev
        else:
            rec.pop("preview", None)
        if env_target is not None:
            try:
                if had_env and orig_env_bytes is not None:
                    env_target.write_bytes(orig_env_bytes)
                elif env_target.is_file():
                    env_target.unlink()
            except OSError:
                pass
        if on_failure is not None:
            on_failure()
        raise


def _demote_active_task_to_fallback(
    tid: str,
    rec: dict[str, Any],
    pcfg: PreviewConfig,
    warning: str,
    tasks: dict[str, dict[str, Any]],
    save_checkpoint: Optional[Callable[[dict[str, dict[str, Any]]], None]],
) -> Optional[dict[str, Any]]:
    orig_prev = rec.get("preview")
    if not isinstance(orig_prev, dict):
        return None
    orig_svcs = orig_prev.get("services")
    if not isinstance(orig_svcs, dict):
        return None

    wt_raw = str(rec.get("worktreePath") or "").strip()
    wt_dir = Path(wt_raw) if wt_raw and Path(wt_raw).is_dir() else None
    env_snapshot = _snapshot_env_file(wt_dir)

    new_svcs: dict[str, dict[str, Any]] = {}
    for svc_name, orig_svc in orig_svcs.items():
        if not isinstance(orig_svc, dict):
            continue
        svc = dict(orig_svc)
        if isinstance(svc.get("port"), int):
            svc["fallbackUrl"] = f"http://127.0.0.1:{svc['port']}"
        svc["proxied"] = False
        svc["url"] = svc.get("fallbackUrl") or ""
        if _service_route_state(svc) == "registered":
            svc["routeState"] = "uncertain"
        new_svcs[svc_name] = svc

    primary_host, primary_url, primary_fallback = _primary_service_summary(new_svcs)
    new_prev = dict(orig_prev)
    new_prev["services"] = new_svcs
    new_prev["proxyStatus"] = "fallback"
    new_prev["host"] = primary_host
    new_prev["url"] = primary_url
    new_prev["fallbackUrl"] = primary_fallback
    new_prev["adminUrl"] = pcfg.admin_url
    new_prev["warning"] = warning

    _commit_task_preview_checkpoint(tid, rec, new_prev, wt_dir, env_snapshot, tasks, save_checkpoint)
    return {"taskId": tid, "url": primary_url, "ports": new_prev.get("ports", {}), "proxyStatus": "fallback"}


def sync_repo_previews(
    repo: Path,
    cfg: Optional[dict[str, Any]],
    tasks: dict[str, dict[str, Any]],
    *,
    port_probe: Callable[[int], bool] = _is_port_free,
    client_factory: Callable[[str], CaddyClient] = CaddyClient,
    save_checkpoint: Optional[Callable[[dict[str, dict[str, Any]]], None]] = None,
) -> dict[str, Any]:
    """Idempotently resync Caddy routes for all tasks in `tasks.json`.

    Validates all active task hosts, route IDs, listen-port collisions, and backfill ports BEFORE
    applying any Caddy/env mutations, and persists checkpoints after each applied task so partial
    failures never desync `tasks.json` from Caddy.
    """
    pcfg = load_preview_config(cfg)
    if not pcfg:
        return {"enabled": False, "repo": str(repo), "synced": [], "cleaned": []}

    client = client_factory(pcfg.admin_url)
    try:
        client.ping()
        caddy_reachable = True
        ping_error: Optional[CaddyError] = None
    except CaddyError as exc:
        caddy_reachable = False
        ping_error = exc

    if not caddy_reachable:
        if pcfg.require_proxy:
            raise SystemExit(f"{_caddy_setup_hint(pcfg.admin_url)} ({ping_error})")
        warning = f"{_caddy_setup_hint(pcfg.admin_url)} ({ping_error})"
        demoted: list[dict[str, Any]] = []
        for tid, rec in tasks.items():
            if not isinstance(rec, dict) or rec.get("status") in CLOSED_STATUSES:
                continue
            item = _demote_active_task_to_fallback(tid, rec, pcfg, warning, tasks, save_checkpoint)
            if item is not None:
                demoted.append(item)
        return {
            "enabled": True,
            "repo": str(repo),
            "adminUrl": pcfg.admin_url,
            "proxyStatus": "fallback",
            "synced": demoted,
            "cleaned": [],
            "warning": warning,
        }

    def _client_for(url: str) -> CaddyClient:
        if url.strip().rstrip("/") == pcfg.admin_url:
            return client
        return client_factory(url)

    # Phase 0: Clean up repo-level pending deletions and deletable routes on closed tasks.
    cleaned: list[str] = []
    warnings: list[str] = []
    repo_pending = load_pending_cleanups(repo)
    closed_entries: list[dict[str, Any]] = []
    for tid, rec in tasks.items():
        if not isinstance(rec, dict) or rec.get("status") not in CLOSED_STATUSES:
            continue
        prev = rec.get("preview")
        if not isinstance(prev, dict):
            continue
        closed_entries.extend(_collect_cleanup_entries(tid, prev))

    all_closed_entries = _merge_pending_entries(repo_pending, closed_entries)
    remaining_pending: list[dict[str, Any]] = []
    if all_closed_entries:
        rem, _, failed, clean_warns = _delete_route_entries(all_closed_entries, client_factory=_client_for)
        cleaned.extend(rem)
        warnings.extend(clean_warns)
        remaining_pending = failed
        failed_keys = {(e["adminUrl"], e["routeId"]) for e in failed}
        for tid, rec in tasks.items():
            if not isinstance(rec, dict) or rec.get("status") not in CLOSED_STATUSES:
                continue
            prev = rec.get("preview")
            if not isinstance(prev, dict):
                continue
            task_entries = _collect_cleanup_entries(tid, prev)
            if not task_entries:
                continue
            task_failed = [e for e in task_entries if (e["adminUrl"], e["routeId"]) in failed_keys]
            svcs = prev.get("services")
            if isinstance(svcs, dict):
                task_failed_rids = {e["routeId"] for e in task_failed}
                for s in svcs.values():
                    if not isinstance(s, dict):
                        continue
                    rid = str(s.get("routeId") or "")
                    if rid and rid in task_failed_rids:
                        s["proxied"] = False
                        s["routeState"] = "uncertain"
                    else:
                        s["proxied"] = False
                        s["routeState"] = "removed"
            if task_failed:
                prev["pendingCleanupRoutes"] = task_failed
                prev["proxyStatus"] = "pending_cleanup"
            else:
                prev.pop("pendingCleanupRoutes", None)
                prev["proxyStatus"] = "removed"
        save_pending_cleanups(repo, remaining_pending)
        if save_checkpoint:
            save_checkpoint(tasks)

    # Phase A (pure planning, zero Caddy/file mutations): compute and validate every active task first.
    listen_ports = _listen_ports(pcfg.listen)
    planned_active_hosts: dict[str, str] = {}
    planned_active_rids: dict[str, str] = {}
    for item in remaining_pending:
        # Only pending entries on the SAME target Caddy adminUrl can collide with new routes on `pcfg.admin_url`.
        item_admin = str(item.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/")
        if item_admin != pcfg.admin_url:
            continue
        owner = f"pending-cleanup:{item.get('taskId') or item.get('routeId')}"
        if item.get("host"):
            planned_active_hosts[str(item["host"]).lower()] = owner
        if item.get("routeId"):
            planned_active_rids[str(item["routeId"])] = owner

    used_ports = _reserved_ports(tasks, remaining_pending, pcfg.listen)

    active_plans: list[dict[str, Any]] = []
    for tid, rec in tasks.items():
        if not isinstance(rec, dict) or rec.get("status") in CLOSED_STATUSES:
            continue
        prev = rec.get("preview")
        wt_raw = str(rec.get("worktreePath") or "").strip()
        wt_dir = Path(wt_raw) if wt_raw and Path(wt_raw).is_dir() else None

        if not isinstance(prev, dict):
            if wt_dir is None:
                continue
            ports_map, new_svcs = _plan_services_for_task(
                repo,
                tid,
                pcfg,
                used_ports,
                planned_active_hosts,
                planned_active_rids,
                port_probe=port_probe,
            )
            active_plans.append(
                {
                    "taskId": tid,
                    "rec": rec,
                    "wtDir": wt_dir,
                    "ports": ports_map,
                    "services": new_svcs,
                    "staleEntries": [],
                    "oldServerName": None,
                }
            )
            continue

        svcs = prev.get("services")
        if not isinstance(svcs, dict):
            continue

        old_default_admin = str(prev.get("adminUrl") or pcfg.admin_url).strip().rstrip("/") or pcfg.admin_url
        stale_entries: list[dict[str, Any]] = []
        pending_existing = prev.get("pendingCleanupRoutes")
        if isinstance(pending_existing, list):
            for item in pending_existing:
                if isinstance(item, dict) and item.get("routeId"):
                    stale_entries.append(
                        {
                            "adminUrl": str(item.get("adminUrl") or old_default_admin).strip().rstrip("/"),
                            "routeId": str(item["routeId"]),
                            "port": item.get("port"),
                            "host": item.get("host"),
                            "taskId": tid,
                        }
                    )

        new_svcs: dict[str, dict[str, Any]] = {}
        for svc_name, orig_svc in svcs.items():
            if not isinstance(orig_svc, dict) or not isinstance(orig_svc.get("port"), int):
                continue
            svc = dict(orig_svc)
            port = int(svc["port"])
            if port in listen_ports:
                raise SystemExit(
                    f"Preview port conflict for `{tid}/{svc_name}`: allocated port {port} conflicts with Caddy listen {list(pcfg.listen)}."
                )

            old_rid = str(svc.get("routeId") or "").strip()
            old_admin = str(svc.get("adminUrl") or old_default_admin).strip().rstrip("/") or old_default_admin
            old_state = _service_route_state(svc)

            cfg_svc = next((s for s in pcfg.services if s.name == svc_name), None)
            sub_prefix = cfg_svc.subdomain_prefix if cfg_svc else ("" if svc.get("primary") else f"{_dns_label(svc_name)}-")
            route_enabled = cfg_svc.route if cfg_svc else bool(svc.get("route", True))
            new_host = build_service_host(tid, pcfg.domain, sub_prefix)
            new_rid = build_route_id(repo, tid, svc_name) if route_enabled else None

            if route_enabled:
                host_key = new_host.lower()
                if host_key in planned_active_hosts:
                    raise SystemExit(
                        f"Preview host collision for `{tid}/{svc_name}`: `{new_host}` is already used by `{planned_active_hosts[host_key]}`."
                    )
                if new_rid and new_rid in planned_active_rids:
                    raise SystemExit(
                        f"Preview route ID collision for `{tid}/{svc_name}`: `{new_rid}` is already used by `{planned_active_rids[new_rid]}`."
                    )
                planned_active_hosts[host_key] = f"{tid}/{svc_name}"
                if new_rid:
                    planned_active_rids[new_rid] = f"{tid}/{svc_name}"

            if old_rid and old_state in DELETABLE_ROUTE_STATES and (
                not route_enabled or old_rid != new_rid or old_admin != pcfg.admin_url
            ):
                stale_entries.append(
                    {
                        "adminUrl": old_admin,
                        "routeId": old_rid,
                        "port": port,
                        "host": svc.get("host"),
                        "taskId": tid,
                    }
                )

            svc["route"] = route_enabled
            svc["host"] = new_host
            svc["proxyUrl"] = build_proxy_url(pcfg.scheme, new_host, pcfg.listen)
            svc["fallbackUrl"] = f"http://127.0.0.1:{port}"
            svc["routeId"] = new_rid
            if not route_enabled:
                svc["routeState"] = "removed" if old_state in DELETABLE_ROUTE_STATES else "unregistered"
            elif old_rid != new_rid or old_admin != pcfg.admin_url:
                svc["routeState"] = "unregistered"
            new_svcs[svc_name] = svc

        active_plans.append(
            {
                "taskId": tid,
                "rec": rec,
                "wtDir": wt_dir,
                "ports": dict(prev.get("ports") or {k: v["port"] for k, v in new_svcs.items()}),
                "services": new_svcs,
                "staleEntries": stale_entries,
                "oldServerName": prev.get("serverName"),
            }
        )

    # Phase B (apply): snapshot existing `.factory/preview.env` and stale routes BEFORE any Caddy mutations,
    # then apply and checkpoint per task with full rollback on failure.
    synced: list[dict[str, Any]] = []
    for plan in active_plans:
        tid = plan["taskId"]
        rec = plan["rec"]
        wt_dir = plan["wtDir"]
        new_svcs = plan["services"]
        stale_entries = plan["staleEntries"]
        failed_stale: list[dict[str, Any]] = []
        deleted_stale_snapshots: list[dict[str, Any]] = []

        env_snapshot = _snapshot_env_file(wt_dir)

        if stale_entries:
            # Capture pre-deletion snapshots on each entry's original adminUrl; hold deletion if snapshot GET fails.
            pre_delete_snaps: dict[tuple[str, str], dict[str, Any]] = {}
            deletable_stale: list[dict[str, Any]] = []
            snapshot_failed_stale: list[dict[str, Any]] = []
            for entry in stale_entries:
                e_admin = str(entry.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/") or DEFAULT_ADMIN_URL
                e_rid = str(entry.get("routeId") or "").strip()
                if not e_rid:
                    continue
                try:
                    snap = _client_for(e_admin).snapshot_route(e_rid)
                    if snap is not None:
                        pre_delete_snaps[(e_admin, e_rid)] = snap
                    deletable_stale.append(entry)
                except CaddyError as exc:
                    snapshot_failed_stale.append(dict(entry))
                    warnings.append(
                        f"Caddy Admin API ({e_admin}) で旧ルート `{e_rid}` の退避取得に失敗したため削除を保留しました（理由: {exc}）。"
                    )

            rem, _, del_failed, clean_warns = _delete_route_entries(deletable_stale, client_factory=_client_for)
            cleaned.extend(rem)
            warnings.extend(clean_warns)
            failed_stale = [*snapshot_failed_stale, *del_failed]
            attempted_keys = {
                (
                    str(e.get("adminUrl") or DEFAULT_ADMIN_URL).strip().rstrip("/") or DEFAULT_ADMIN_URL,
                    str(e.get("routeId") or "").strip(),
                )
                for e in deletable_stale
            }
            for (e_admin, e_rid), snap in pre_delete_snaps.items():
                if (e_admin, e_rid) in attempted_keys:
                    deleted_stale_snapshots.append(snap)

        try:
            proxy_status, server_used, warn, created_entries, updated_snapshots = _apply_routes_to_caddy(
                repo,
                tid,
                pcfg,
                new_svcs,
                client_factory=_client_for,
            )
        except BaseException:
            if deleted_stale_snapshots:
                _rollback_or_record_pending(
                    repo,
                    [],
                    client_factory=_client_for,
                    updated_snapshots=deleted_stale_snapshots,
                )
            raise

        primary_host, primary_url, primary_fallback = _primary_service_summary(new_svcs)

        prev = dict(rec.get("preview")) if isinstance(rec.get("preview"), dict) else {}
        prev["domain"] = pcfg.domain
        prev["scheme"] = pcfg.scheme
        prev["adminUrl"] = pcfg.admin_url
        prev["serverName"] = server_used or plan["oldServerName"] or pcfg.server_name
        prev["proxyStatus"] = proxy_status
        prev["host"] = primary_host
        prev["url"] = primary_url
        prev["fallbackUrl"] = primary_fallback
        prev["ports"] = plan["ports"]
        prev["services"] = new_svcs
        if failed_stale:
            prev["pendingCleanupRoutes"] = failed_stale
        else:
            prev.pop("pendingCleanupRoutes", None)
        if warn:
            prev["warning"] = warn
            warnings.append(warn)
        else:
            prev.pop("warning", None)

        all_restore_snaps = [*deleted_stale_snapshots, *updated_snapshots]
        _commit_task_preview_checkpoint(
            tid,
            rec,
            prev,
            wt_dir,
            env_snapshot,
            tasks,
            save_checkpoint,
            on_failure=lambda c=created_entries, s=all_restore_snaps: _rollback_or_record_pending(
                repo,
                c,
                client_factory=_client_for,
                updated_snapshots=s,
            ),
        )
        if failed_stale:
            remaining_pending = _merge_pending_entries(remaining_pending, failed_stale)
            save_pending_cleanups(repo, remaining_pending)
        synced.append({"taskId": tid, "url": primary_url, "ports": prev.get("ports", {}), "proxyStatus": proxy_status})

    statuses = {item["proxyStatus"] for item in synced}
    if not synced:
        overall_status = "active"
    elif statuses == {"fallback"}:
        overall_status = "fallback"
    elif "fallback" in statuses:
        overall_status = "partial"
    elif statuses == {"disabled"}:
        overall_status = "disabled"
    else:
        overall_status = "active"

    result: dict[str, Any] = {
        "enabled": True,
        "repo": str(repo),
        "adminUrl": pcfg.admin_url,
        "proxyStatus": overall_status,
        "synced": synced,
        "cleaned": cleaned,
    }
    if warnings:
        result["warning"] = " ".join(warnings)
        result["warnings"] = warnings
    return result


def format_launch_preview_section(task_rec: Optional[dict[str, Any]]) -> Optional[str]:
    """Render a concise Markdown section describing a task's allocated ports and Preview URLs."""
    if not isinstance(task_rec, dict):
        return None
    prev = task_rec.get("preview")
    if not isinstance(prev, dict):
        return None
    svcs = prev.get("services")
    if not isinstance(svcs, dict) or not svcs:
        return None

    status = str(prev.get("proxyStatus") or "fallback")
    status_label = {
        "active": "active（Caddy 経由でサブドメイン利用可）",
        "fallback": "fallback（Caddy 未起動のため 127.0.0.1 へフォールバック）",
        "disabled": "disabled（ポート採番のみ）",
    }.get(status, status)

    lines = [PREVIEW_MARKER_START, PREVIEW_SECTION_HEADING]
    env_file = prev.get("envFile")
    if env_file:
        lines.append(f"- env ファイル: `{env_file}`")
    lines.append(f"- プロキシ状態: {status_label}")
    for svc_name, svc in svcs.items():
        if not isinstance(svc, dict):
            continue
        env_var = svc.get("env") or "PORT"
        port = svc.get("port")
        url = svc.get("url") or svc.get("fallbackUrl") or ""
        fallback_url = svc.get("fallbackUrl") or ""
        suffix = f"（直接接続: `{fallback_url}`）" if fallback_url and url != fallback_url else ""
        lines.append(f"- {svc_name}: `{env_var}={port}` / Preview URL: `{url}`{suffix}")
    warning = prev.get("warning")
    if warning:
        lines.append(f"- 注意: {warning}")
    lines.append(PREVIEW_MARKER_END)
    return "\n".join(lines)


def inject_or_replace_preview_section(body: str, preview_section: Optional[str]) -> str:
    """Append `preview_section` or replace an earlier auto-generated Preview block with the latest version."""
    if not preview_section:
        return body
    if _MARKER_BLOCK_RE.search(body):
        return _MARKER_BLOCK_RE.sub(lambda _m: preview_section, body, count=1)
    if _HEADING_BLOCK_RE.search(body):
        return _HEADING_BLOCK_RE.sub(lambda _m: preview_section, body, count=1)
    return f"{body}\n\n{preview_section}" if body else preview_section
