# Data Model and Migration Contract

## Existing tables to preserve

The current documented dataset includes `repositories`, `categories`, `repository_categories`, `sources`, `daily_metrics`, and `security_findings`. Do not rename, repurpose, drop, or silently change their semantics. The current category taxonomy remains configured in `config/categories.yml` and is authoritative.

## New tables

| Table | Purpose | Key uniqueness |
|---|---|---|
| `discovery_runs` | Run identity, sequence, status, metrics | `run_number` |
| `awesome_sources` | Independent Awesome source registry | canonical source `id`, URL |
| `source_documents` | Stable document identity per source/path | `(source_id,path)` |
| `source_document_revisions` | Immutable fetched content revisions | `(document_id,content_sha256)` |
| `source_scans` | Scan attempts and outcomes | scan ID; indexed by source/status/time |
| `source_entries` | Markdown occurrences of repositories/links | deterministic `entry_key` |
| `keyword_terms` | Canonical normalized terms and lifecycle | `normalized_term` |
| `keyword_evidence` | Evidence with document revision and location | deterministic `evidence_key` |
| `keyword_aliases` | Alias-to-canonical relationship | normalized alias |
| `keyword_search_jobs` | Future search jobs | query hash + creation run |
| `search_results` | Search result and source attribution | job + canonical result ID |

## Relationships

- A source has many documents and scan attempts.
- A document has many immutable revisions.
- A revision produces repository/link entries and keyword evidence.
- A keyword has many evidence rows and aliases.
- A keyword creates search jobs; a job returns results.
- Every scan/job/result references the discovery run that caused it.

## Persistence policy

Document bodies live in the byte-bounded filesystem cache. SQLite stores
metadata, hashes, paths, statuses, and provenance. Content-addressed revision
identity is immutable; when the same body is observed with new upstream
commit/blob/validator metadata, the metadata on that content revision is
refreshed without creating a duplicate body revision.

## Key types

- IDs: text; repository/source IDs use the project's existing `github:owner/name` format.
- Timestamps: UTC ISO-8601 text.
- Confidence/scores: real number in `[0,1]` for discovery/keyword confidence; preserve existing repository 0–100 score semantics separately.
- JSON arrays/objects: serialized text with schema validation at application boundaries.
- `available_after_run_number`: integer; must be at least `created_run_number + 1` for keyword jobs.

## Migration application

`src/storage/migrations/0001_awesome_intelligence.sql` is the first managed
additive migration; the prior schema had no migration ledger.
`src/storage/migrations/0002_resume_checkpoints.sql` adds
`discovery_run_stages` (run ID + stage primary key, status, cursor JSON,
stage stats JSON, timestamps), persisting one checkpoint row per pipeline
stage (`jobs`, `discovery`, `fetch`, `parse`, `queue`) per discovery run.
The migration runner applies migrations transactionally in version order and
records them in `awesome_collector_migrations`. Foreign keys are enabled on
every store connection. `tests/test_intelligence.py` upgrades a disposable
legacy database containing a repository row and verifies that the row
survives, and upgrades a database stopped at `0001` while preserving its
runs.

`source_documents.current_revision_id` is a nullable pointer to the latest successful revision; because a document row is created before its first revision, the pointer is validated by the storage layer when updated rather than enforced as a cyclic foreign key.

An outstanding-query partial unique index prevents duplicate `queued`/`running`/`retry_wait`/`cooldown` jobs for the same provider/query. After a terminal result and configured cooldown, a later run may create a new job for the same query.

## Idempotency keys

- Source: canonical repository ID.
- Document: source ID + normalized path.
- Revision: document ID + SHA-256.
- Entry: hash of revision ID + kind + canonical target + normalized context/location.
- Keyword: normalized canonical term.
- Evidence: hash of keyword + revision + evidence type + exact text + line range.
- Search query: provider + normalized query hash.
- Search result: job ID + canonical result ID.

## Retention

Never delete current source/document/keyword state as part of routine sync. Document body cache retention may prune old bodies only after a configurable retention period and only when the corresponding revision metadata/evidence remains intelligible. Export/backup before any pruning policy is enabled.
