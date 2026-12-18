"""Opt-in, offline routing and signed job envelopes; no provider calls or merge authority."""
import hashlib
import hmac
import json
import re
import time

CLASSES = {"audit": 1, "implementation": 2, "security": 3, "device": 3}
FIELDS = {"repository", "issue", "base_sha", "task_class", "target", "expires_at", "job_id"}
ROUTE_FIELDS = {"agent", "model", "effort", "target", "classes", "quality", "cost_rank", "available", "paid", "id"}
SAFE = re.compile(r"^[A-Za-z0-9_.:/-]{1,160}$")

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()

def select_route(task, routes, allowed_repos, now=None):
    now = int(time.time()) if now is None else now
    if set(task) != FIELDS or task["repository"] not in allowed_repos:
        raise ValueError("task scope denied")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", task["repository"]):
        raise ValueError("invalid repository")
    if type(task["issue"]) is not int or task["issue"] < 1 or not re.fullmatch(r"[0-9a-f]{40}", task["base_sha"]):
        raise ValueError("invalid revision or issue")
    if not all(isinstance(task[k], str) and SAFE.fullmatch(task[k]) for k in ("job_id", "target")):
        raise ValueError("invalid identity")
    if type(task["expires_at"]) is not int or not now < task["expires_at"] <= now + 86400:
        raise ValueError("invalid expiry")
    minimum = CLASSES.get(task["task_class"])
    if minimum is None:
        raise ValueError("unsupported task class")
    eligible = []
    for route in routes:
        if set(route) != ROUTE_FIELDS:
            raise ValueError("invalid route configuration")
        if not all(isinstance(route[k], str) and SAFE.fullmatch(route[k]) for k in ("id", "agent", "model", "effort", "target")):
            raise ValueError("invalid route identity")
        if type(route["quality"]) is not int or type(route["cost_rank"]) is not int or route["cost_rank"] < 0:
            raise ValueError("invalid route ranking")
        if route["available"] is True and route["paid"] is False and route["target"] == task["target"] and task["task_class"] in route["classes"] and route["quality"] >= minimum:
            eligible.append(route)
    if not eligible:
        raise ValueError("no eligible approved route")
    if len({r["id"] for r in eligible}) != len(eligible):
        raise ValueError("duplicate route IDs")
    return min(eligible, key=lambda r: (r["cost_rank"], -r["quality"], r["id"]))

def make_job(task, routes, allowed_repos, key, now=None):
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("missing dedicated signing key")
    route = select_route(task, routes, allowed_repos, now)
    payload = {"version": 1, **task, "route": {k: route[k] for k in ("id", "agent", "model", "effort")}}
    sig = hmac.new(key, b"orca-job/v1\n" + canonical(payload), hashlib.sha256).hexdigest()
    return {"payload": payload, "signature": sig}
