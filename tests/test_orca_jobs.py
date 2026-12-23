import http.server
import json
import subprocess
import threading
import unittest
from github_agent_router.orca_jobs import (
    BrokerError,
    get_job_status,
    make_job,
    probe_orca_inventory,
    reconcile_routes_with_inventory,
    select_route,
    submit_job,
    verify_job_signature,
)


class _Completed:
    def __init__(self, stdout, returncode=0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


class OrcaJobTests(unittest.TestCase):
    def setUp(self):
        self.key = b"k" * 32
        self.task = dict(
            repository="example/repo",
            issue=1,
            base_sha="a" * 40,
            task_class="security",
            target="local",
            expires_at=1100,
            job_id="job-1",
        )
        self.route = dict(
            id="strong",
            agent="codex",
            model="configured-model",
            effort="high",
            target="local",
            classes=["audit", "docs", "implementation", "security", "device"],
            quality=3,
            cost_rank=1,
            available=True,
            paid=False,
        )

    def test_selection_and_signature(self):
        weak = dict(self.route, id="weak", quality=1, cost_rank=0)
        paid = dict(self.route, id="paid", paid=True, cost_rank=0)
        result = make_job(self.task, [weak, paid, self.route], ["example/repo"], self.key, 1000)
        self.assertEqual(result["payload"]["route"]["id"], "strong")
        self.assertEqual(len(result["signature"]), 64)
        verified = verify_job_signature(result, self.key, 1000)
        self.assertEqual(verified["job_id"], "job-1")

    def test_task_class_cost_and_quality_policy(self):
        cheap_audit = dict(
            self.route, id="cheap-audit", classes=["audit", "docs"], quality=1, cost_rank=0
        )
        mid_impl = dict(
            self.route, id="mid-impl", classes=["audit", "docs", "implementation"], quality=2, cost_rank=1
        )
        high_sec = dict(
            self.route, id="high-sec", classes=["implementation", "security", "device"], quality=3, cost_rank=2
        )
        routes = [cheap_audit, mid_impl, high_sec]
        self.assertEqual(
            select_route(dict(self.task, task_class="audit"), routes, ["example/repo"], 1000)["id"],
            "cheap-audit",
        )
        self.assertEqual(
            select_route(dict(self.task, task_class="docs"), routes, ["example/repo"], 1000)["id"],
            "cheap-audit",
        )
        self.assertEqual(
            select_route(dict(self.task, task_class="implementation"), routes, ["example/repo"], 1000)["id"],
            "mid-impl",
        )
        self.assertEqual(
            select_route(dict(self.task, task_class="security"), routes, ["example/repo"], 1000)["id"],
            "high-sec",
        )
        self.assertEqual(
            select_route(dict(self.task, task_class="device"), routes, ["example/repo"], 1000)["id"],
            "high-sec",
        )

    def test_fail_closed(self):
        for task in [
            dict(self.task, expires_at=999),
            dict(self.task, expires_at=1000 + 86401),
            dict(self.task, repository="other/repo"),
            dict(self.task, task_class="production"),
            dict(self.task, command="echo unsafe"),
            dict(self.task, issue=0),
            dict(self.task, base_sha="not-a-sha"),
        ]:
            with self.assertRaises(ValueError):
                select_route(task, [self.route], ["example/repo"], 1000)
        with self.assertRaises(ValueError):
            select_route(self.task, [dict(self.route, available=False)], ["example/repo"], 1000)
        with self.assertRaises(ValueError):
            select_route(self.task, [self.route, dict(self.route)], ["example/repo"], 1000)
        with self.assertRaises(ValueError):
            make_job(self.task, [self.route], ["example/repo"], b"short", 1000)

    def test_verify_signature_rejects_tamper_and_expiry(self):
        env = make_job(self.task, [self.route], ["example/repo"], self.key, 1000)
        with self.assertRaises(ValueError):
            verify_job_signature(env, self.key, 1100)
        tampered = {"payload": dict(env["payload"], issue=2), "signature": env["signature"]}
        with self.assertRaises(ValueError):
            verify_job_signature(tampered, self.key, 1000)

    def test_probe_and_reconcile_live_orca_inventory(self):
        def fake_runner(argv, **kwargs):
            cmd = argv[1:]
            if cmd == ["status", "--json"]:
                return _Completed(
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "runtime": {"state": "ready", "reachable": True, "appVersion": "1.4.0"}
                            },
                        }
                    )
                )
            if cmd == ["agent", "installed", "--json"]:
                return _Completed(
                    json.dumps({"ok": True, "result": {"agents": [{"id": "codex"}, {"id": "muse"}]}})
                )
            if cmd == ["agent", "models", "--agent", "codex", "--json"]:
                return _Completed(
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "agent": "codex",
                                "origin": "probe",
                                "models": [
                                    {
                                        "id": "configured-model",
                                        "efforts": [{"value": "low"}, {"value": "high"}],
                                    }
                                ],
                            },
                        }
                    )
                )
            if cmd == ["agent", "models", "--agent", "muse", "--json"]:
                return _Completed(
                    json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "capability_unsupported", "message": "unsupported"},
                        }
                    ),
                    returncode=1,
                )
            raise AssertionError(f"unexpected command: {argv}")

        inv = probe_orca_inventory("/usr/local/bin/orca", agents=["codex", "muse"], runner=fake_runner)
        self.assertTrue(inv["runtime_ready"])
        self.assertEqual(inv["installed_agents"], ["codex", "muse"])
        self.assertTrue(inv["catalogs"]["codex"]["discovery_supported"])
        self.assertFalse(inv["catalogs"]["muse"]["discovery_supported"])

        bad_effort = dict(self.route, id="bad-effort", effort="ultra")
        missing_agent = dict(self.route, id="missing-agent", agent="claude")
        unprobed_muse = dict(self.route, id="muse-route", agent="muse", model="default", effort="low")
        reconciled = reconcile_routes_with_inventory(
            [self.route, bad_effort, missing_agent, unprobed_muse], inv
        )
        by_id = {r["id"]: r["available"] for r in reconciled}
        self.assertTrue(by_id["strong"])
        self.assertFalse(by_id["bad-effort"])
        self.assertFalse(by_id["missing-agent"])
        self.assertFalse(by_id["muse-route"])

        exhausted = reconcile_routes_with_inventory(
            [self.route], inv, exhausted_routes={"strong"}
        )
        self.assertFalse(exhausted[0]["available"])

    def test_probe_detects_runtime_not_running(self):
        def not_running(argv, **kwargs):
            return _Completed(
                json.dumps({"ok": True, "result": {"runtime": {"state": "not_running", "reachable": False}}})
            )

        inv = probe_orca_inventory("/usr/local/bin/orca", runner=not_running)
        self.assertFalse(inv["runtime_ready"])
        reconciled = reconcile_routes_with_inventory([self.route], inv)
        self.assertFalse(reconciled[0]["available"])

    def test_broker_client_rejects_http_and_redirects_and_succeeds_on_localhost(self):
        env = make_job(self.task, [self.route], ["example/repo"], self.key, 1000)
        token = "s" * 40
        with self.assertRaises(ValueError):
            submit_job("http://broker.example", token, env)
        with self.assertRaises(ValueError):
            submit_job("http://broker.example", token, env, allow_insecure_localhost=True)

        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen.append((self.path, self.headers.get("Authorization"), self.headers.get("User-Agent"), body))
                if self.path == "/redirect/v1/jobs":
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example/v1/jobs")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if self.path == "/v1/jobs":
                    self.wfile.write(json.dumps({"job_id": body["payload"]["job_id"], "state": "queued"}).encode())
                elif self.path == "/v1/status":
                    self.wfile.write(json.dumps({"id": body["job_id"], "state": "queued", "expired": False}).encode())

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            res = submit_job(base, token, env, allow_insecure_localhost=True)
            self.assertEqual(res["state"], "queued")
            status = get_job_status(base, token, "job-1", allow_insecure_localhost=True)
            self.assertEqual(status["state"], "queued")
            self.assertEqual(seen[0][2], "github-agent-router-orca/1.0")
            with self.assertRaises(BrokerError):
                submit_job(f"{base}/redirect", token, env, allow_insecure_localhost=True)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
