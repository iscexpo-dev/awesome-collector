# Awesome Intelligence Architecture

## Existing application boundaries

The project retains its Click entrypoint (`awesome = src.main:cli`), GitHub API
client, `SqliteStore`, JSON repository store, taxonomy parser, and existing
collection/scoring/export commands. The intelligence pipeline is additive:

| Module | Responsibility |
|---|---|
| `src/intelligence/sources.py` | Metadata classification plus README validation, source discovery, bounded API-only Markdown fetch |
| `src/intelligence/markdown.py` | Pure Markdown-It token parsing and source-attributed occurrences/evidence |
| `src/intelligence/keywords.py` | Pure normalization, n-grams, deterministic scoring |
| `src/intelligence/pipeline.py` | Run ordering, previous-job execution, fetch/parse/mine/queue |
| `src/storage/sqlite.py` | Additive schema migration and persistent lifecycle/queue state |
| `src/github/client.py` | Redirect/host checks, response caps, timeouts, transient API retries |

`config/categories.yml` remains the sole official taxonomy authority.

## Run order

Each invocation creates a numbered run under a write transaction and snapshots
eligible keyword jobs before it begins discovery. Its operational order is:

1. Execute only jobs from that prior-run eligibility snapshot.
2. Discover configured seeds and bounded GitHub search/topic candidates.
3. Add already-persisted queued sources up to the source budget.
4. Fetch changed Markdown and persist successful content revisions.
5. Parse pending revisions and persist repository occurrences/provenance.
6. Enrich linked repositories through the existing repository/category path.
7. Aggregate keyword evidence across parsed revisions and score candidates.
8. Queue qualified searches with eligibility at least the following run.
9. Persist metrics and terminal run status.

Network work occurs outside SQLite write transactions. Search jobs generated
after the run-start snapshot cannot execute until a later invocation.

## Persistence

The SQLite database is the operational source of truth at
`data/database/awesome.sqlite`. Bodies are content-addressed in
`data/cache/markdown` and bounded by configuration. Workflow concurrency
serializes state writers; Actions artifacts carry the database between runs,
while generated data outputs are committed to the repository. This keeps the
operational database out of Git history and below GitHub's file-size limit.

## Limits and failure recovery

- Source count, file count, per-file bytes, per-source bytes, per-run bytes,
  cache bytes, request timeout, and response size are bounded.
- The fetcher scans sources with bounded concurrency
  (`min(max_concurrency, 16, source_count)` workers; default 1 = serial)
  under a shared grant/refund run-byte budget; cache writes are serialized
  and the shared GitHub client lock-guards its counters.
- Failed/partial source scans preserve the last successful revision and set a
  persisted retry time.
- Keyword jobs use leases and persisted retry timestamps; expired running jobs
  are made eligible for retry.
- A normal invocation creates a new run number. `--resume` reuses the newest
  interrupted (`running`/`failed`) run number and restores its per-stage
  checkpoints from `discovery_run_stages` (migration `0002`): completed
  stages are skipped, and an interrupted stage resumes from its persisted
  cursor/stats (per-job for searches, per-source for fetching, per-document
  for parsing) and re-executes only the remaining work idempotently.

## Compatibility and scope

The six legacy operational tables, canonical `github:owner/name` IDs, top-level
Click commands, repository scoring semantics, and generated exports remain in
place. Search and source discovery are bounded and non-exhaustive. No arbitrary
Markdown URL is fetched and no repository code is executed.
