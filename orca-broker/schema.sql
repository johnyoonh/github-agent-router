CREATE TABLE IF NOT EXISTS orca_jobs_v1 (
  id TEXT PRIMARY KEY NOT NULL,
  target TEXT NOT NULL,
  envelope TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('queued','claimed','launch_reported','blocked','completed','failed','ambiguous')),
  claim_id TEXT,
  claimed_at INTEGER,
  reported_at INTEGER,
  run_id TEXT,
  task_id TEXT,
  dispatch_id TEXT,
  completed_at INTEGER,
  completion_outcome TEXT,
  receipt_sha256 TEXT
);
CREATE INDEX IF NOT EXISTS orca_jobs_v1_claim ON orca_jobs_v1(target,state,expires_at,created_at);
