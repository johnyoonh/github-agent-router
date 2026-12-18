# Orca broker prototype (disabled by default; source only)

Companion to `github-agent-router` PR #12 and `git-fleet` PR #13. This is an independent Worker module suitable for review before integrating into an existing event hub. Do not deploy to a live event hub or migrate its database from this PR. No Wrangler binding, cron, automatic deployment, provider API, or GitHub Actions dispatch is included.

## Configuration

Configure only in an isolated Worker/D1 test environment (or locally via `local-server.mjs` bound strictly to `127.0.0.1`):
- `DB`: D1 binding initialized from `schema.sql`.
- `BROKER_ENABLED`: must explicitly equal `"true"`.
- `BROKER_REPOS`: JSON list of approved `owner/repo` strings.
- `BROKER_SUBMIT_TOKEN`: high-entropy submitter bearer token (32-256 chars).
- `BROKER_TARGET_TOKENS`: JSON object mapping target machine name to unique high-entropy bearer token.

No signing key is stored in the broker. Submitter authentication plus shape validation is NOT signature verification; the local executor must verify the end-to-end HMAC signature and local policy before launch.

## Endpoints

- `POST /v1/jobs` (submitter): accepts signed envelope; idempotent insert on identical payload, `409` on conflicting job ID.
- `POST /v1/claim` (target): atomic one-time reservation of oldest non-expired queued job for that target. Expired jobs are never claimed. No auto-requeue on ambiguous launch.
- `POST /v1/report` (target): records `launch_reported` (with `dispatch_id`, optional `run_id`/`task_id`), `blocked` (`dispatch_id: null`), or `ambiguous`. Idempotent on identical re-report, `409` on conflict.
- `POST /v1/complete` (target): transitions `launch_reported` -> `completed` (`succeeded`), `failed` (`failed`|`exited`), or `ambiguous` (`lost`|`unverifiable`) with optional `receipt_sha256`. Idempotent on identical re-report, `409` on conflict. Never claims merge/QA approval.
- `POST /v1/status` (submitter): returns sanitized lifecycle timestamps, state, `run_id`, `task_id`, `dispatch_id`, `completion_outcome`, `receipt_sha256`, and `expired`.

## Verification

```sh
node --test orca-broker/worker.test.mjs
```
