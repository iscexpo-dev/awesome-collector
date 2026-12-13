-- Additive SQLite migration for Awesome Intelligence Expansion.
-- Version 0001 is the first managed migration; the prior schema was initialized
-- directly by SqliteStore and had no migration ledger.

CREATE TABLE IF NOT EXISTS awesome_collector_migrations (
    version TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS discovery_runs (
    id TEXT PRIMARY KEY,
    run_number INTEGER NOT NULL UNIQUE CHECK (run_number > 0),
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL CHECK (status IN ('running','succeeded','partial','failed','cancelled')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    config_sha256 TEXT,
    stats_json TEXT NOT NULL DEFAULT '{}',
    error_summary TEXT
);
CREATE INDEX IF NOT EXISTS idx_discovery_runs_status_started
    ON discovery_runs(status, started_at DESC);

CREATE TABLE IF NOT EXISTS awesome_sources (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    discovery_method TEXT NOT NULL CHECK (discovery_method IN ('seed','search','topic','recursive','keyword','manual')),
    discovery_query TEXT,
    discovered_run_id TEXT REFERENCES discovery_runs(id),
    confidence REAL NOT NULL DEFAULT 0 CHECK (confidence >= 0 AND confidence <= 1),
    classification_evidence_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'discovered'
      CHECK (status IN ('discovered','queued','fetching','fetched','parsing','parsed','retry_wait','disabled','rejected')),
    default_branch TEXT,
    latest_commit_sha TEXT,
    last_scanned_at TEXT,
    next_scan_at TEXT,
    failure_count INTEGER NOT NULL DEFAULT 0 CHECK (failure_count >= 0),
    priority REAL NOT NULL DEFAULT 0,
    is_seed INTEGER NOT NULL DEFAULT 0 CHECK (is_seed IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_awesome_sources_status_next_scan
    ON awesome_sources(status, next_scan_at, priority DESC);
CREATE INDEX IF NOT EXISTS idx_awesome_sources_discovered_run
    ON awesome_sources(discovered_run_id);

CREATE TABLE IF NOT EXISTS source_documents (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES awesome_sources(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    document_kind TEXT NOT NULL DEFAULT 'markdown'
      CHECK (document_kind IN ('readme','docs','list','markdown')),
    current_revision_id TEXT,
    last_checked_at TEXT,
    parse_status TEXT NOT NULL DEFAULT 'pending'
      CHECK (parse_status IN ('pending','parsed','skipped','failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source_id, path)
);
CREATE INDEX IF NOT EXISTS idx_source_documents_source_parse
    ON source_documents(source_id, parse_status);

CREATE TABLE IF NOT EXISTS source_document_revisions (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES source_documents(id) ON DELETE CASCADE,
    commit_sha TEXT,
    blob_sha TEXT,
    content_sha256 TEXT NOT NULL,
    content_path TEXT NOT NULL,
    etag TEXT,
    last_modified TEXT,
    byte_count INTEGER NOT NULL CHECK (byte_count >= 0),
    fetched_at TEXT NOT NULL,
    parser_version TEXT,
    parse_status TEXT NOT NULL DEFAULT 'pending'
      CHECK (parse_status IN ('pending','parsed','failed','skipped')),
    diagnostics_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(document_id, content_sha256)
);
CREATE INDEX IF NOT EXISTS idx_document_revisions_document_fetched
    ON source_document_revisions(document_id, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_document_revisions_hash
    ON source_document_revisions(content_sha256);

CREATE TABLE IF NOT EXISTS source_scans (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES awesome_sources(id) ON DELETE CASCADE,
    discovery_run_id TEXT REFERENCES discovery_runs(id),
    status TEXT NOT NULL CHECK (status IN ('queued','running','succeeded','partial','retry_wait','failed','skipped')),
    started_at TEXT,
    finished_at TEXT,
    files_seen INTEGER NOT NULL DEFAULT 0,
    files_changed INTEGER NOT NULL DEFAULT 0,
    files_unchanged INTEGER NOT NULL DEFAULT 0,
    bytes_fetched INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    error_summary TEXT,
    next_attempt_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_source_scans_source_started
    ON source_scans(source_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_source_scans_status_next
    ON source_scans(status, next_attempt_at);

CREATE TABLE IF NOT EXISTS source_entries (
    entry_key TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL REFERENCES source_document_revisions(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL REFERENCES awesome_sources(id) ON DELETE CASCADE,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('repository','link','category','other')),
    canonical_target_id TEXT,
    canonical_url TEXT,
    anchor_text TEXT,
    description TEXT,
    heading_path_json TEXT NOT NULL DEFAULT '[]',
    line_start INTEGER,
    line_end INTEGER,
    raw_text TEXT,
    extractor_version TEXT NOT NULL,
    discovery_run_id TEXT REFERENCES discovery_runs(id),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_source_entries_target
    ON source_entries(canonical_target_id);
CREATE INDEX IF NOT EXISTS idx_source_entries_source_revision
    ON source_entries(source_id, revision_id);

CREATE TABLE IF NOT EXISTS keyword_terms (
    id TEXT PRIMARY KEY,
    normalized_term TEXT NOT NULL UNIQUE,
    display_term TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'candidate'
      CHECK (status IN ('candidate','insufficient_evidence','approved','queued','active','rejected','merged','cooldown')),
    confidence REAL NOT NULL DEFAULT 0 CHECK (confidence >= 0 AND confidence <= 1),
    score REAL NOT NULL DEFAULT 0 CHECK (score >= 0 AND score <= 1),
    score_breakdown_json TEXT NOT NULL DEFAULT '{}',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    discovered_run_id TEXT REFERENCES discovery_runs(id),
    approved_at TEXT,
    rejected_at TEXT,
    review_reason TEXT,
    merged_into_keyword_id TEXT REFERENCES keyword_terms(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_keyword_terms_status_score
    ON keyword_terms(status, score DESC, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS keyword_evidence (
    evidence_key TEXT PRIMARY KEY,
    keyword_id TEXT NOT NULL REFERENCES keyword_terms(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL REFERENCES awesome_sources(id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL REFERENCES source_document_revisions(id) ON DELETE CASCADE,
    discovery_run_id TEXT REFERENCES discovery_runs(id),
    evidence_type TEXT NOT NULL
      CHECK (evidence_type IN ('heading','link_label','description','list_context','table_cell','other')),
    evidence_text TEXT NOT NULL,
    heading_path_json TEXT NOT NULL DEFAULT '[]',
    line_start INTEGER,
    line_end INTEGER,
    evidence_weight REAL NOT NULL DEFAULT 1 CHECK (evidence_weight >= 0),
    extractor_version TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_keyword_evidence_keyword
    ON keyword_evidence(keyword_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_keyword_evidence_source
    ON keyword_evidence(source_id, keyword_id);
CREATE INDEX IF NOT EXISTS idx_keyword_evidence_revision
    ON keyword_evidence(revision_id);

CREATE TABLE IF NOT EXISTS keyword_aliases (
    id TEXT PRIMARY KEY,
    keyword_id TEXT NOT NULL REFERENCES keyword_terms(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL UNIQUE,
    alias_type TEXT NOT NULL DEFAULT 'variant'
      CHECK (alias_type IN ('variant','acronym','spelling','plural','manual')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_keyword_aliases_keyword
    ON keyword_aliases(keyword_id);

CREATE TABLE IF NOT EXISTS keyword_search_jobs (
    id TEXT PRIMARY KEY,
    keyword_id TEXT NOT NULL REFERENCES keyword_terms(id) ON DELETE CASCADE,
    origin_source_id TEXT REFERENCES awesome_sources(id),
    provider TEXT NOT NULL DEFAULT 'github',
    query_text TEXT NOT NULL,
    query_hash TEXT NOT NULL,
    created_run_id TEXT NOT NULL REFERENCES discovery_runs(id),
    created_run_number INTEGER NOT NULL CHECK (created_run_number > 0),
    available_after_run_number INTEGER NOT NULL CHECK (available_after_run_number > 0),
    status TEXT NOT NULL DEFAULT 'queued'
      CHECK (status IN ('queued','running','succeeded','no_results','retry_wait','failed','cancelled','cooldown')),
    priority REAL NOT NULL DEFAULT 0,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 4 CHECK (max_attempts > 0),
    next_attempt_at TEXT,
    lease_expires_at TEXT,
    last_error TEXT,
    result_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (available_after_run_number >= created_run_number + 1),
    UNIQUE(provider, query_hash, created_run_number)
);
CREATE INDEX IF NOT EXISTS idx_keyword_jobs_eligible
    ON keyword_search_jobs(status, available_after_run_number, next_attempt_at, priority DESC);
CREATE INDEX IF NOT EXISTS idx_keyword_jobs_keyword
    ON keyword_search_jobs(keyword_id, created_at DESC);
-- Prevent duplicate outstanding searches while allowing a later re-search after
-- a terminal state/cooldown policy has expired.
CREATE UNIQUE INDEX IF NOT EXISTS idx_keyword_jobs_one_open_query
    ON keyword_search_jobs(provider, query_hash)
    WHERE status IN ('queued','running','retry_wait','cooldown');

CREATE TABLE IF NOT EXISTS search_results (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES keyword_search_jobs(id) ON DELETE CASCADE,
    discovery_run_id TEXT REFERENCES discovery_runs(id),
    source_id TEXT REFERENCES awesome_sources(id),
    provider TEXT NOT NULL DEFAULT 'github',
    canonical_id TEXT NOT NULL,
    result_kind TEXT NOT NULL CHECK (result_kind IN ('repository_candidate','awesome_source_candidate','excluded')),
    url TEXT NOT NULL,
    title TEXT,
    description TEXT,
    confidence REAL NOT NULL DEFAULT 0 CHECK (confidence >= 0 AND confidence <= 1),
    result_json TEXT NOT NULL DEFAULT '{}',
    observed_at TEXT NOT NULL,
    UNIQUE(job_id, canonical_id)
);
CREATE INDEX IF NOT EXISTS idx_search_results_canonical
    ON search_results(canonical_id);
CREATE INDEX IF NOT EXISTS idx_search_results_kind
    ON search_results(result_kind, observed_at DESC);

INSERT OR IGNORE INTO awesome_collector_migrations(version, name)
VALUES ('0001', 'awesome_intelligence_expansion');
