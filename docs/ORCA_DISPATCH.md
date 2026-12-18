# Orca dispatch v1 (opt-in proposal)

This module selects a route and creates an authenticated job envelope. It is not wired into the existing Jules probe, sweeper, GitHub Actions, merge evaluator or production deployment. No live provider availability is assumed. See https://orca.dev/docs/cli/orchestration for the supported worker-start interface.

The trusted coordinator classifies a task, pins the current base SHA and issue, chooses an allowed target and expiration (maximum 24h), and passes an operator-maintained route inventory. The inventory declares actual enabled agent, opaque provider model ID, effort, available flag, task classes, quality and cost ranking. Unknown/unavailable/paid routes are rejected; use explicit inventory updates when quota changes. Cost rank is a preference, not a billing guarantee. Security/device work needs quality 3 and local review. Model selection is separate from execution and merge authority.

## Contract
Envelope: payload plus lowercase hex HMAC-SHA256 signature over ASCII bytes "orca-job/v1" + LF + compact sorted-key ASCII JSON payload. Dedicated key >=32 bytes, supplied out of band. Payload fields: version=1, repository, issue, base_sha, task_class, target, expires_at (Unix seconds), job_id, route (id, agent, model, effort). No arbitrary shell, prompt, token, secret, deployment permission or path. Issue content is untrusted and cannot grant authority. The local executor rechecks exact base, repository and route against trusted policy.

## Transport and orchestration rollout
Reuse a separately reviewed event-hub adapter rather than altering the existing Actions sweeper. An authenticated broker should accept only signed envelopes from approved submitters, durably reserve unique job IDs, lease to a machine-specific identity, reject conflicting duplicate payloads, and record dispatch/ack/result. Expired or ambiguous reservations require reconciliation, never blind retry. D1 conditional writes can implement state transitions; do not use KV as a lock. No inbound shell or public workstation port. Local polling must use authenticated HTTPS, no redirects, bounded timeouts. Do not put signing keys in the broker or in PRs. Device evidence and production authorization stay separate. Cloudflare broker implementation and live Orca capability probing remain a separate rollout gate.

On the target, verify Orca status and local model support before starting a dedicated supervised run/task; use worker-start with explicit agent/model/effort, new child worktree, and inspect effective launch preferences. Record run/task/dispatch identity before reporting dispatched. A successful launch is NOT completion. Follow Orca worker completion, then Git Fleet exact-candidate verification and existing independent merge gates. No fallback to another agent after an uncertain launch.

Local tests: python -m unittest discover -s tests -p 'test_orca_jobs.py' -v (with PYTHONPATH=src).
