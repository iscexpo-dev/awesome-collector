-- Additive per-stage checkpoints for resumable discovery runs.
-- Completed stages are skipped by `awesome sync --resume`; incomplete stages
-- are re-executed idempotently from their persisted inputs.

CREATE TABLE IF NOT EXISTS discovery_run_stages (
    run_id TEXT NOT NULL REFERENCES discovery_runs(id) ON DELETE CASCADE,
    stage TEXT NOT NULL
      CHECK (stage IN ('jobs', 'discovery', 'fetch', 'parse', 'queue')),
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK (status IN ('pending', 'running', 'succeeded', 'partial', 'failed', 'skipped')),
    cursor_json TEXT NOT NULL DEFAULT '{}',
    stats_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    error_summary TEXT,
    PRIMARY KEY (run_id, stage)
);
CREATE INDEX IF NOT EXISTS idx_discovery_run_stages_status
    ON discovery_run_stages(status, updated_at DESC);

INSERT OR IGNORE INTO awesome_collector_migrations(version, name)
VALUES ('0002', 'resume_checkpoints');
