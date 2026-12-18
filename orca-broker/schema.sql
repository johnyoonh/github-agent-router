CREATE TABLE IF NOT EXISTS orca_jobs_v1 (
  id TEXT PRIMARY KEY NOT NULL,
  target TEXT NOT NULL,
  envelope TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('queued','claimed','launch_reported','blocked')),
  claim_id TEXT,
  claimed_at INTEGER,
  reported_at INTEGER,
  dispatch_id TEXT
);
CREATE INDEX IF NOT EXISTS orca_jobs_v1_claim ON orca_jobs_v1(target,state,expires_at,created_at);
