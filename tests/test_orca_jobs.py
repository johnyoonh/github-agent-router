import unittest
from github_agent_router.orca_jobs import make_job, select_route

class OrcaJobTests(unittest.TestCase):
    def setUp(self):
        self.task = dict(repository="example/repo", issue=1, base_sha="a"*40, task_class="security", target="local", expires_at=1100, job_id="job-1")
        self.route = dict(id="strong", agent="codex", model="configured-model", effort="high", target="local", classes=["security"], quality=3, cost_rank=1, available=True, paid=False)

    def test_selection_and_signature(self):
        weak = dict(self.route, id="weak", quality=1, cost_rank=0)
        paid = dict(self.route, id="paid", paid=True, cost_rank=0)
        result = make_job(self.task, [weak, paid, self.route], ["example/repo"], b"k"*32, 1000)
        self.assertEqual(result["payload"]["route"]["id"], "strong")
        self.assertEqual(len(result["signature"]), 64)

    def test_fail_closed(self):
        for task in [dict(self.task, expires_at=999), dict(self.task, repository="other/repo"), dict(self.task, task_class="production"), dict(self.task, command="echo unsafe")]:
            with self.assertRaises(ValueError):
                select_route(task, [self.route], ["example/repo"], 1000)
        with self.assertRaises(ValueError):
            select_route(self.task, [dict(self.route, available=False)], ["example/repo"], 1000)
        with self.assertRaises(ValueError):
            make_job(self.task, [self.route], ["example/repo"], b"short", 1000)
