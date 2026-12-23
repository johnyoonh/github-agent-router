"""Opt-in Orca model routing, live capability reconciliation, signed envelopes, and broker client.

Never invokes provider completions directly or grants merge/deployment authority.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CLASSES = {
    "audit": 1,
    "docs": 1,
    "implementation": 2,
    "security": 3,
    "device": 3,
}
FIELDS = {"repository", "issue", "base_sha", "task_class", "target", "expires_at", "job_id"}
PAYLOAD_FIELDS = FIELDS | {"version", "route"}
ROUTE_FIELDS = {
    "agent",
    "model",
    "effort",
    "target",
    "classes",
    "quality",
    "cost_rank",
    "available",
    "paid",
    "id",
}
SAFE = re.compile(r"^[A-Za-z0-9_.:/-]{1,160}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SIG_RE = re.compile(r"^[0-9a-f]{64}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]{32,256}$")
ORCA_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "TMPDIR",
    "LANG",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "ORCA_USER_DATA_PATH",
    "ORCA_ENVIRONMENT",
    "ORCA_AGENT_SESSION_ID",
    "ORCA_TERMINAL_HANDLE",
    "ORCA_STRUCTURED_SESSION",
)


class BrokerError(RuntimeError):
    """Raised when an authenticated broker HTTP call fails."""

    def __init__(self, message: str, status: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.status = status
        self.body = body


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BrokerError(f"broker redirect rejected (HTTP {code})", status=code)


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _orca_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in ORCA_ENV_KEYS}


def _run_orca_json(executable: str, args: list[str], runner=subprocess.run, timeout: int = 30) -> dict:
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise ValueError("Orca executable must be an absolute path")
    proc = runner(
        [executable, *args],
        env=_orca_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    if not stdout:
        raise ValueError(f"Orca CLI returned empty output (exit {proc.returncode})")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("Orca CLI returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("Orca CLI returned unexpected JSON shape")
    return data


def probe_orca_inventory(
    executable: str,
    agents: list[str] | tuple[str, ...] | None = None,
    *,
    runner=subprocess.run,
    timeout: int = 30,
) -> dict:
    """Query the installed Orca runtime for readiness, installed agents, and model catalogs."""
    status_doc = _run_orca_json(executable, ["status", "--json"], runner=runner, timeout=timeout)
    runtime = (status_doc.get("result") or {}).get("runtime") or {}
    runtime_ready = (
        status_doc.get("ok") is True
        and runtime.get("state") == "ready"
        and runtime.get("reachable") is True
    )
    if not runtime_ready:
        return {
            "runtime_ready": False,
            "runtime_state": runtime.get("state"),
            "app_version": runtime.get("appVersion"),
            "installed_agents": [],
            "catalogs": {},
        }

    installed_doc = _run_orca_json(
        executable, ["agent", "installed", "--json"], runner=runner, timeout=timeout
    )
    if installed_doc.get("ok") is not True:
        raise ValueError("Orca failed to list installed agents")
    raw_agents = (installed_doc.get("result") or {}).get("agents") or []
    installed_ids = sorted(
        {
            item["id"]
            for item in raw_agents
            if isinstance(item, dict) and isinstance(item.get("id"), str) and SAFE.fullmatch(item["id"])
        }
    )

    requested = installed_ids if agents is None else [a for a in dict.fromkeys(agents) if a in installed_ids]
    catalogs: dict[str, dict] = {}
    for agent_id in requested:
        models_doc = _run_orca_json(
            executable, ["agent", "models", "--agent", agent_id, "--json"], runner=runner, timeout=timeout
        )
        if models_doc.get("ok") is True:
            models_map: dict[str, list[str]] = {}
            for entry in (models_doc.get("result") or {}).get("models") or []:
                if not isinstance(entry, dict):
                    continue
                model_id = entry.get("id")
                if not isinstance(model_id, str) or not model_id:
                    continue
                efforts = [
                    eff["value"]
                    for eff in (entry.get("efforts") or [])
                    if isinstance(eff, dict) and isinstance(eff.get("value"), str)
                ]
                models_map[model_id] = efforts
            catalogs[agent_id] = {
                "discovery_supported": True,
                "origin": (models_doc.get("result") or {}).get("origin"),
                "models": models_map,
            }
        else:
            err = models_doc.get("error") or {}
            catalogs[agent_id] = {
                "discovery_supported": False,
                "error_code": err.get("code"),
                "models": {},
            }

    return {
        "runtime_ready": True,
        "runtime_state": runtime.get("state"),
        "app_version": runtime.get("appVersion"),
        "installed_agents": installed_ids,
        "catalogs": catalogs,
    }


def reconcile_routes_with_inventory(
    routes: list[dict],
    inventory: dict,
    *,
    disabled_agents: set[str] | list[str] | tuple[str, ...] = (),
    exhausted_routes: set[str] | list[str] | tuple[str, ...] = (),
    allow_unprobed_agents: bool = False,
) -> list[dict]:
    """Return a copy of routes with availability intersected against live Orca inventory."""
    disabled = set(disabled_agents)
    exhausted = set(exhausted_routes)
    runtime_ready = inventory.get("runtime_ready") is True
    installed = set(inventory.get("installed_agents") or [])
    catalogs = inventory.get("catalogs") or {}

    reconciled: list[dict] = []
    for route in routes:
        if set(route) != ROUTE_FIELDS:
            raise ValueError("invalid route configuration")
        updated = dict(route)
        is_avail = route["available"] is True and runtime_ready
        if is_avail and (route["agent"] in disabled or route["id"] in exhausted):
            is_avail = False
        if is_avail and route["agent"] not in installed:
            is_avail = False
        if is_avail:
            catalog = catalogs.get(route["agent"])
            if catalog is None:
                is_avail = allow_unprobed_agents
            elif catalog.get("discovery_supported") is True:
                models_map = catalog.get("models") or {}
                if route["model"] not in models_map:
                    is_avail = False
                else:
                    allowed_efforts = models_map[route["model"]]
                    if allowed_efforts and route["effort"] not in allowed_efforts:
                        is_avail = False
            else:
                is_avail = allow_unprobed_agents
        updated["available"] = is_avail
        reconciled.append(updated)
    return reconciled


def select_route(task: dict, routes: list[dict], allowed_repos, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    if not isinstance(task, dict) or set(task) != FIELDS or task["repository"] not in allowed_repos:
        raise ValueError("task scope denied")
    if not isinstance(task["repository"], str) or not REPO_RE.fullmatch(task["repository"]):
        raise ValueError("invalid repository")
    if (
        type(task["issue"]) is not int
        or task["issue"] < 1
        or not isinstance(task["base_sha"], str)
        or not SHA_RE.fullmatch(task["base_sha"])
    ):
        raise ValueError("invalid revision or issue")
    if not all(isinstance(task[k], str) and SAFE.fullmatch(task[k]) for k in ("job_id", "target")):
        raise ValueError("invalid identity")
    if type(task["expires_at"]) is not int or not now < task["expires_at"] <= now + 86400:
        raise ValueError("invalid expiry")
    minimum = CLASSES.get(task["task_class"])
    if minimum is None:
        raise ValueError("unsupported task class")

    seen_ids: set[str] = set()
    eligible = []
    for route in routes:
        if not isinstance(route, dict) or set(route) != ROUTE_FIELDS:
            raise ValueError("invalid route configuration")
        if not all(
            isinstance(route[k], str) and SAFE.fullmatch(route[k])
            for k in ("id", "agent", "model", "effort", "target")
        ):
            raise ValueError("invalid route identity")
        if route["id"] in seen_ids:
            raise ValueError("duplicate route IDs")
        seen_ids.add(route["id"])
        if (
            type(route["quality"]) is not int
            or route["quality"] < 1
            or type(route["cost_rank"]) is not int
            or route["cost_rank"] < 0
            or type(route["available"]) is not bool
            or type(route["paid"]) is not bool
            or not isinstance(route["classes"], list)
            or not all(isinstance(c, str) and c in CLASSES for c in route["classes"])
        ):
            raise ValueError("invalid route ranking")
        if (
            route["available"] is True
            and route["paid"] is False
            and route["target"] == task["target"]
            and task["task_class"] in route["classes"]
            and route["quality"] >= minimum
        ):
            eligible.append(route)
    if not eligible:
        raise ValueError("no eligible approved route")
    return min(eligible, key=lambda r: (r["cost_rank"], -r["quality"], r["id"]))


def make_job(task: dict, routes: list[dict], allowed_repos, key: bytes, now: int | None = None) -> dict:
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("missing dedicated signing key")
    route = select_route(task, routes, allowed_repos, now)
    payload = {"version": 1, **task, "route": {k: route[k] for k in ("id", "agent", "model", "effort")}}
    sig = hmac.new(key, b"orca-job/v1\n" + canonical(payload), hashlib.sha256).hexdigest()
    return {"payload": payload, "signature": sig}


def verify_job_signature(envelope: dict, key: bytes, now: int | None = None) -> dict:
    """Verify HMAC-SHA256 signature and envelope schema; returns validated payload."""
    now = int(time.time()) if now is None else now
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("missing dedicated signing key")
    if not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
        raise ValueError("invalid envelope")
    payload = envelope["payload"]
    sig = envelope["signature"]
    if not isinstance(payload, dict) or set(payload) != PAYLOAD_FIELDS or payload.get("version") != 1:
        raise ValueError("invalid payload shape")
    if not isinstance(sig, str) or not SIG_RE.fullmatch(sig):
        raise ValueError("invalid signature format")
    expected = hmac.new(key, b"orca-job/v1\n" + canonical(payload), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise ValueError("signature mismatch")
    if type(payload["expires_at"]) is not int or not now < payload["expires_at"] <= now + 86400:
        raise ValueError("expired or invalid job")
    if payload["task_class"] not in CLASSES:
        raise ValueError("unsupported task class")
    if not isinstance(payload["repository"], str) or not REPO_RE.fullmatch(payload["repository"]):
        raise ValueError("invalid repository")
    if (
        type(payload["issue"]) is not int
        or payload["issue"] < 1
        or not isinstance(payload["base_sha"], str)
        or not SHA_RE.fullmatch(payload["base_sha"])
    ):
        raise ValueError("invalid revision or issue")
    if not all(isinstance(payload[k], str) and SAFE.fullmatch(payload[k]) for k in ("job_id", "target")):
        raise ValueError("invalid identity")
    route = payload["route"]
    if not isinstance(route, dict) or set(route) != {"id", "agent", "model", "effort"} or not all(
        isinstance(v, str) and SAFE.fullmatch(v) for v in route.values()
    ):
        raise ValueError("invalid route")
    return payload


def _validate_broker_url(base_url: str, path: str, *, allow_insecure_localhost: bool = False) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme == "https":
        pass
    elif (
        allow_insecure_localhost
        and parsed.scheme == "http"
        and parsed.hostname in ("127.0.0.1", "localhost")
    ):
        pass
    else:
        raise ValueError("broker URL must use https://")
    if not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("invalid broker URL")
    base_path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, f"{base_path}{path}", "", ""))


def _broker_post(
    broker_url: str,
    path: str,
    token: str,
    payload: dict,
    *,
    timeout: float = 15.0,
    allow_insecure_localhost: bool = False,
    opener=None,
) -> dict:
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise ValueError("invalid broker token")
    if not (0 < timeout <= 60):
        raise ValueError("invalid timeout")
    url = _validate_broker_url(broker_url, path, allow_insecure_localhost=allow_insecure_localhost)
    data = canonical(payload)
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "github-agent-router-orca/1.0",
        },
    )
    http_opener = opener or urllib.request.build_opener(_NoRedirectHandler())
    try:
        with http_opener.open(req, timeout=timeout) as resp:
            raw = resp.read(65536).decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise BrokerError("unexpected broker response shape", status=resp.status)
            return parsed
    except urllib.error.HTTPError as exc:
        body = None
        try:
            body = json.loads(exc.read(16384).decode("utf-8"))
        except Exception:
            body = None
        raise BrokerError(f"broker request failed (HTTP {exc.code})", status=exc.code, body=body) from exc
    except urllib.error.URLError as exc:
        raise BrokerError(f"broker transport error: {exc.reason}") from exc


def submit_job(
    broker_url: str,
    submit_token: str,
    envelope: dict,
    *,
    timeout: float = 15.0,
    allow_insecure_localhost: bool = False,
    opener=None,
) -> dict:
    """Submit a signed job envelope to POST /v1/jobs."""
    if not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
        raise ValueError("invalid envelope")
    return _broker_post(
        broker_url,
        "/v1/jobs",
        submit_token,
        envelope,
        timeout=timeout,
        allow_insecure_localhost=allow_insecure_localhost,
        opener=opener,
    )


def get_job_status(
    broker_url: str,
    submit_token: str,
    job_id: str,
    *,
    timeout: float = 15.0,
    allow_insecure_localhost: bool = False,
    opener=None,
) -> dict:
    """Query POST /v1/status for a submitted job ID."""
    if not isinstance(job_id, str) or not SAFE.fullmatch(job_id):
        raise ValueError("invalid job_id")
    return _broker_post(
        broker_url,
        "/v1/status",
        submit_token,
        {"job_id": job_id},
        timeout=timeout,
        allow_insecure_localhost=allow_insecure_localhost,
        opener=opener,
    )


def _load_routes_and_reconcile(args) -> list[dict]:
    routes = json.loads(Path(args.routes).read_text(encoding="utf-8"))
    if args.inventory:
        inventory = json.loads(Path(args.inventory).read_text(encoding="utf-8"))
        routes = reconcile_routes_with_inventory(
            routes,
            inventory,
            allow_unprobed_agents=args.allow_unprobed_agents,
        )
    elif args.orca:
        route_agents = sorted({r["agent"] for r in routes if isinstance(r, dict) and isinstance(r.get("agent"), str)})
        inventory = probe_orca_inventory(args.orca, agents=route_agents)
        routes = reconcile_routes_with_inventory(
            routes,
            inventory,
            allow_unprobed_agents=args.allow_unprobed_agents,
        )
    return routes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Orca model routing, envelope signing, and broker client")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="Probe installed Orca runtime for agents and models")
    p_probe.add_argument("--orca", required=True, help="Absolute path to installed Orca CLI")
    p_probe.add_argument("--agents", default="", help="Optional comma-separated agent IDs to probe")

    for name in ("select", "sign"):
        p = sub.add_parser(name, help=f"{name.title()} a route/envelope for a task")
        p.add_argument("--task", required=True, help="Path to task JSON file")
        p.add_argument("--routes", required=True, help="Path to operator route inventory JSON file")
        p.add_argument("--allowed-repos", required=True, help="Comma-separated allowed owner/repo list")
        p.add_argument("--inventory", help="Optional pre-probed Orca inventory JSON file")
        p.add_argument("--orca", help="Optional absolute Orca CLI path for live capability probing")
        p.add_argument("--allow-unprobed-agents", action="store_true")
        if name == "sign":
            p.add_argument("--output", help="Optional output file path for signed envelope JSON")

    p_submit = sub.add_parser("submit", help="Submit a signed job envelope to the broker")
    p_submit.add_argument("--broker-url", required=True)
    p_submit.add_argument("--envelope", required=True, help="Path to signed envelope JSON file")
    p_submit.add_argument("--timeout", type=float, default=15.0)
    p_submit.add_argument("--allow-insecure-localhost", action="store_true")

    p_status = sub.add_parser("status", help="Query job status from the broker")
    p_status.add_argument("--broker-url", required=True)
    p_status.add_argument("--job-id", required=True)
    p_status.add_argument("--timeout", type=float, default=15.0)
    p_status.add_argument("--allow-insecure-localhost", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "probe":
            agents = [a.strip() for a in args.agents.split(",") if a.strip()] or None
            result = probe_orca_inventory(args.orca, agents=agents)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command in ("select", "sign"):
            task = json.loads(Path(args.task).read_text(encoding="utf-8"))
            allowed = {r.strip() for r in args.allowed_repos.split(",") if r.strip()}
            routes = _load_routes_and_reconcile(args)
            if args.command == "select":
                print(json.dumps(select_route(task, routes, allowed), sort_keys=True))
                return 0
            key_hex = os.environ.get("ORCA_JOB_KEY_HEX", "")
            key = bytes.fromhex(key_hex)
            envelope = make_job(task, routes, allowed, key)
            rendered = json.dumps(envelope, sort_keys=True)
            if args.output:
                Path(args.output).write_text(rendered + "\n", encoding="utf-8")
            else:
                print(rendered)
            return 0
        if args.command == "submit":
            token = os.environ.get("BROKER_SUBMIT_TOKEN", "")
            envelope = json.loads(Path(args.envelope).read_text(encoding="utf-8"))
            res = submit_job(
                args.broker_url,
                token,
                envelope,
                timeout=args.timeout,
                allow_insecure_localhost=args.allow_insecure_localhost,
            )
            print(json.dumps(res, sort_keys=True))
            return 0
        if args.command == "status":
            token = os.environ.get("BROKER_SUBMIT_TOKEN", "")
            res = get_job_status(
                args.broker_url,
                token,
                args.job_id,
                timeout=args.timeout,
                allow_insecure_localhost=args.allow_insecure_localhost,
            )
            print(json.dumps(res, sort_keys=True))
            return 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, BrokerError) as exc:
        print(f"orca-jobs error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
