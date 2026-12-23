import test from "node:test";
import assert from "node:assert/strict";
import workerDefault, { handle } from "./worker.mjs";
import { createSqliteD1, startLocalBroker } from "./local-server.mjs";

const SUBMIT_TOKEN = "a".repeat(40);
const TARGET_A_TOKEN = "b".repeat(40);
const TARGET_B_TOKEN = "c".repeat(40);

function baseEnv(DB) {
  return {
    BROKER_ENABLED: "true",
    BROKER_SUBMIT_TOKEN: SUBMIT_TOKEN,
    BROKER_TARGET_TOKENS: JSON.stringify({ local: TARGET_A_TOKEN, other: TARGET_B_TOKEN }),
    BROKER_REPOS: JSON.stringify(["example/repo"]),
    DB,
  };
}

function req(path, token, body) {
  return new Request("https://broker.example" + path, {
    method: "POST",
    headers: { Authorization: "Bearer " + token, "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

function sampleEnvelope(overrides = {}) {
  return {
    payload: {
      version: 1,
      repository: "example/repo",
      issue: 42,
      base_sha: "a".repeat(40),
      task_class: "audit",
      target: "local",
      expires_at: 2000,
      job_id: "job-1",
      route: { id: "cheap", agent: "codex", model: "configured-model", effort: "low" },
      ...overrides,
    },
    signature: "f".repeat(64),
  };
}

test("disabled and unauthenticated fail before DB", async () => {
  const failDb = {
    prepare() {
      throw Error("unexpected DB access");
    },
  };
  const env = baseEnv(failDb);
  assert.equal((await handle(req("/v1/jobs", SUBMIT_TOKEN, {}), { ...env, BROKER_ENABLED: "false" }, 1000)).status, 503);
  assert.equal((await handle(req("/v1/jobs", "x".repeat(40), {}), env, 1000)).status, 401);
});

test("target cannot submit; submitter cannot claim or complete", async () => {
  const failDb = {
    prepare() {
      throw Error("unexpected DB access");
    },
  };
  const env = baseEnv(failDb);
  assert.equal((await handle(req("/v1/jobs", TARGET_A_TOKEN, {}), env, 1000)).status, 403);
  assert.equal((await handle(req("/v1/claim", SUBMIT_TOKEN, {}), env, 1000)).status, 403);
  assert.equal((await handle(req("/v1/report", SUBMIT_TOKEN, {}), env, 1000)).status, 403);
  assert.equal((await handle(req("/v1/complete", SUBMIT_TOKEN, {}), env, 1000)).status, 403);
});

test("unknown payload or raw command rejected", async () => {
  const failDb = {
    prepare() {
      throw Error("unexpected DB access");
    },
  };
  const env = baseEnv(failDb);
  assert.equal((await handle(req("/v1/jobs", SUBMIT_TOKEN, { command: "echo test" }), env, 1000)).status, 400);
});

test("full SQLite lifecycle: submit -> idempotent -> claim -> report -> complete -> status", async () => {
  const d1 = createSqliteD1();
  const env = baseEnv(d1);
  try {
    const envelope = sampleEnvelope();
    // 1. Submit
    let res = await handle(req("/v1/jobs", SUBMIT_TOKEN, envelope), env, 1000);
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), { job_id: "job-1", state: "queued" });

    // 2. Identical resubmit is idempotent
    res = await handle(req("/v1/jobs", SUBMIT_TOKEN, envelope), env, 1001);
    assert.equal(res.status, 200);

    // 3. Conflicting payload with same job_id returns 409
    res = await handle(req("/v1/jobs", SUBMIT_TOKEN, sampleEnvelope({ issue: 99 })), env, 1001);
    assert.equal(res.status, 409);

    // 4. Other target cannot claim local's job
    res = await handle(req("/v1/claim", TARGET_B_TOKEN, {}), env, 1002);
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), { job: null });

    // 5. Correct target claims atomically
    res = await handle(req("/v1/claim", TARGET_A_TOKEN, {}), env, 1003);
    assert.equal(res.status, 200);
    const claimed = await res.json();
    assert.equal(claimed.envelope.payload.job_id, "job-1");
    assert.match(claimed.claim_id, /^[0-9a-f-]{36}$/);

    // 6. Second claim returns null (atomic single-claim, never requeues)
    res = await handle(req("/v1/claim", TARGET_A_TOKEN, {}), env, 1004);
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), { job: null });

    // 7. Report launch_reported with real Orca ctx_ dispatch_id, run_id, task_id
    const reportBody = {
      job_id: "job-1",
      claim_id: claimed.claim_id,
      state: "launch_reported",
      dispatch_id: "ctx_09dd9d6e4dff",
      run_id: "run_xyz",
      task_id: "task_123",
    };
    res = await handle(req("/v1/report", TARGET_A_TOKEN, reportBody), env, 1005);
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), { state: "launch_reported" });

    // 8. Identical re-report is idempotent; conflicting report is 409
    res = await handle(req("/v1/report", TARGET_A_TOKEN, reportBody), env, 1006);
    assert.equal(res.status, 200);
    res = await handle(
      req("/v1/report", TARGET_A_TOKEN, { ...reportBody, dispatch_id: "dispatch_other" }),
      env,
      1006
    );
    assert.equal(res.status, 409);

    // 9. Completion validation: cannot mark failed outcome as completed
    res = await handle(
      req("/v1/complete", TARGET_A_TOKEN, {
        job_id: "job-1",
        claim_id: claimed.claim_id,
        dispatch_id: "ctx_09dd9d6e4dff",
        state: "completed",
        outcome: "failed",
        receipt_sha256: null,
      }),
      env,
      1010
    );
    assert.equal(res.status, 400);

    // 10. Valid completion report
    const receiptSha = "e".repeat(64);
    const completeBody = {
      job_id: "job-1",
      claim_id: claimed.claim_id,
      dispatch_id: "ctx_09dd9d6e4dff",
      state: "completed",
      outcome: "succeeded",
      receipt_sha256: receiptSha,
    };
    res = await handle(req("/v1/complete", TARGET_A_TOKEN, completeBody), env, 1011);
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), { state: "completed", outcome: "succeeded" });

    // 11. Identical completion is idempotent; conflicting completion is 409
    res = await handle(req("/v1/complete", TARGET_A_TOKEN, completeBody), env, 1012);
    assert.equal(res.status, 200);
    res = await handle(
      req("/v1/complete", TARGET_A_TOKEN, { ...completeBody, state: "failed", outcome: "failed" }),
      env,
      1012
    );
    assert.equal(res.status, 409);

    // 12. Status reflects full lifecycle
    res = await handle(req("/v1/status", SUBMIT_TOKEN, { job_id: "job-1" }), env, 1015);
    assert.equal(res.status, 200);
    const st = await res.json();
    assert.equal(st.state, "completed");
    assert.equal(st.dispatch_id, "ctx_09dd9d6e4dff");
    assert.equal(st.run_id, "run_xyz");
    assert.equal(st.task_id, "task_123");
    assert.equal(st.completion_outcome, "succeeded");
    assert.equal(st.receipt_sha256, receiptSha);
    assert.equal(st.claimed_at, 1003);
    assert.equal(st.reported_at, 1005);
    assert.equal(st.completed_at, 1011);
    assert.equal(st.expired, false);
  } finally {
    d1.close();
  }
});

test("expired queued jobs are never claimed and blocked transitions work", async () => {
  const d1 = createSqliteD1();
  const env = baseEnv(d1);
  try {
    // Expired job
    let res = await handle(req("/v1/jobs", SUBMIT_TOKEN, sampleEnvelope({ job_id: "job-exp", expires_at: 1050 })), env, 1000);
    assert.equal(res.status, 200);
    res = await handle(req("/v1/claim", TARGET_A_TOKEN, {}), env, 1060);
    assert.deepEqual(await res.json(), { job: null });

    // Blocked transition
    res = await handle(req("/v1/jobs", SUBMIT_TOKEN, sampleEnvelope({ job_id: "job-blk", task_class: "docs", expires_at: 2000 })), env, 1060);
    assert.equal(res.status, 200);
    res = await handle(req("/v1/claim", TARGET_A_TOKEN, {}), env, 1061);
    const claimed = await res.json();
    res = await handle(
      req("/v1/report", TARGET_A_TOKEN, {
        job_id: "job-blk",
        claim_id: claimed.claim_id,
        state: "blocked",
        dispatch_id: null,
      }),
      env,
      1062
    );
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), { state: "blocked" });
  } finally {
    d1.close();
  }
});

test("default Cloudflare fetch(request, env, ctx) ignores ExecutionContext 3rd arg", async () => {
  const d1 = createSqliteD1();
  const env = baseEnv(d1);
  try {
    const now = Math.floor(Date.now() / 1000);
    const fakeCtx = { waitUntil() {}, passThroughOnException() {} };
    const res = await workerDefault.fetch(
      req("/v1/jobs", SUBMIT_TOKEN, sampleEnvelope({ job_id: "job-ctx-1", expires_at: now + 600 })),
      env,
      fakeCtx
    );
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), { job_id: "job-ctx-1", state: "queued" });
  } finally {
    d1.close();
  }
});

test("local loopback server rejects non-loopback host and handles HTTP lifecycle", async () => {
  assert.throws(() => startLocalBroker({ host: "0.0.0.0", env: baseEnv(null) }));
  const server = await startLocalBroker({
    host: "127.0.0.1",
    port: 0,
    env: {
      BROKER_ENABLED: "true",
      BROKER_SUBMIT_TOKEN: SUBMIT_TOKEN,
      BROKER_TARGET_TOKENS: JSON.stringify({ local: TARGET_A_TOKEN }),
      BROKER_REPOS: JSON.stringify(["example/repo"]),
    },
  });
  try {
    const now = Math.floor(Date.now() / 1000);
    const envPayload = sampleEnvelope({ job_id: "job-http-1", expires_at: now + 600 });
    const submitRes = await fetch(`${server.url}/v1/jobs`, {
      method: "POST",
      headers: { Authorization: `Bearer ${SUBMIT_TOKEN}`, "content-type": "application/json" },
      body: JSON.stringify(envPayload),
    });
    assert.equal(submitRes.status, 200);
    assert.deepEqual(await submitRes.json(), { job_id: "job-http-1", state: "queued" });
  } finally {
    await server.close();
  }
});
