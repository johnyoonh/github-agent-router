# Orca dispatch v1 (opt-in)

This module selects an Orca route, reconciles availability against the installed Orca runtime, creates authenticated signed job envelopes, and submits/queries jobs through the authenticated broker. It is not wired into the existing Jules probe, sweeper, GitHub Actions, merge evaluator, or production deployment. See https://orca.dev/docs/cli/orchestration for the supported worker-start interface.

## Task classes and selection policy

The trusted coordinator classifies a task, pins the current base SHA and issue, chooses an allowed target and expiration (maximum 24h), and reconciles an operator-maintained route inventory with live Orca runtime discovery (`orca status --json`, `orca agent installed --json`, and `orca agent models --agent <id> --json`):

| `task_class`     | Minimum quality | Routing intent                               |
| ---------------- | --------------- | -------------------------------------------- |
| `audit`          | 1               | Lowest-cost capable available model          |
| `docs`           | 1               | Fast model with sufficient context           |
| `implementation` | 2               | Strong coding model                          |
| `security`       | 3               | High-reasoning model with independent review |
| `device`         | 3               | Device-capable agent on target               |

Unknown, unavailable, uninstalled, unsupported-effort, or `paid: true` routes are rejected fail-closed. Cost rank is a preference, not a billing guarantee. Model selection is separate from execution and merge authority.

## Contract

Envelope: `payload` plus lowercase hex HMAC-SHA256 `signature` over ASCII bytes `"orca-job/v1\n"` + compact sorted-key ASCII JSON `payload`. Dedicated key >=32 bytes, supplied out of band via `ORCA_JOB_KEY_HEX`.

Payload fields: `version=1`, `repository`, `issue`, `base_sha`, `task_class`, `target`, `expires_at` (Unix seconds), `job_id`, `route` (`id`, `agent`, `model`, `effort`). No arbitrary shell, prompt, token, secret, deployment permission, or filesystem path. Issue content is untrusted and cannot grant authority. The local executor rechecks exact base, repository, signature, live Orca availability, and trusted local policy before launch.

## CLI usage

```sh
# Probe installed Orca runtime capabilities
PYTHONPATH=src python3 -m github_agent_router.orca_jobs probe --orca /path/to/orca

# Select and sign an envelope reconciled with live Orca inventory
ORCA_JOB_KEY_HEX="$KEY_HEX" PYTHONPATH=src python3 -m github_agent_router.orca_jobs sign \
  --task path/to/task.json \
  --routes path/to/routes.json \
  --allowed-repos owner/repo \
  --orca /path/to/orca \
  --output path/to/envelope.json

# Submit signed envelope and inspect status (HTTPS required; redirects rejected)
BROKER_SUBMIT_TOKEN="$TOKEN" PYTHONPATH=src python3 -m github_agent_router.orca_jobs submit \
  --broker-url https://broker.example \
  --envelope path/to/envelope.json

BROKER_SUBMIT_TOKEN="$TOKEN" PYTHONPATH=src python3 -m github_agent_router.orca_jobs status \
  --broker-url https://broker.example \
  --job-id job-1
```

## Verification

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_orca_jobs.py' -v
```
