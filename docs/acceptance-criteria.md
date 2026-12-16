# Phase Acceptance Criteria

Status reflects the implementation at this revision. Remaining limitations are
called out explicitly rather than hidden by a completion claim.

## P0 — Baseline and compatibility

- [x] Baseline tests, lint, and type-check results are recorded in
  `implementation-audit.md`.
- [x] Existing public CLI options/output have regression coverage: every legacy
  top-level command's help/options are checked, `collect --dry-run` JSON is
  asserted, and the original suite continues to exercise existing behavior.
- [x] Existing schema and the additive migration mechanism are documented.
- [x] A migration test upgrades a disposable legacy database containing a
  repository record and verifies it remains present.
- [x] Migration adds tables only; legacy tables are not rewritten.

## P1 — Source registry

- [x] Canonical `github:owner/name`, discovery method/query/run, evidence,
  confidence, branch, status, failure count, and scheduling state persist.
- [x] Duplicate source registration is idempotent.
- [x] Ordinary project metadata does not qualify as an Awesome source by
  default; linked projects are classified before recursive registration.
- [x] Search pagination (`max_search_pages`), topic/query variants, and
  classifier false positives have dedicated tests.
- [x] Search results that are forks collapse to the upstream repository
  identity so they do not inflate source diversity.
- [x] Metadata-passing search/topic/keyword/recursive candidates are
  README-validated (`validate_readme`, `readme_min_score`): fetched README
  content that does not look like a curated list rejects/demotes the
  candidate, combined confidence and evidence are stored, validated /
  rejected / unavailable outcomes are counted per discovery stage, and an
  unavailable README fails open. Configured seeds bypass the gate.

## P2 — Incremental fetch

- [x] Configured Markdown path patterns, per-run/source/file byte limits,
  response cap, timeout, and cache cap are enforced.
- [x] `MarkdownFetcher.scan_many()` implements bounded cross-source
  concurrency: workers are `min(max_concurrency, 16, source_count)` (1 is
  the legacy serial loop), the run byte budget is enforced by a
  grant/refund allocator across concurrent scans, reports are returned
  in input order, per-source checkpoint callbacks fire as scans complete,
  and a raising scan cancels not-yet-started work. The pipeline fetch
  stage and `awesome sources scan` both use it; cache writes are
  serialized and the shared GitHub client's counters are lock-guarded.
- [x] Redirects are disabled and GitHub API scheme/host are checked.
- [x] Same blob SHA skips fetch; changed content creates a revision; same
  content with changed upstream metadata avoids duplicate revisions.
- [x] Fetch/cache failure preserves the latest successful document revision.
- [x] Cache pruning preserves current revision bodies and rejects writes when
  current content leaves insufficient room.
- [x] Source failures persist retry state and `next_scan_at`.
- [x] `max_failure_count` disables a source after repeated failures, and
  successful scans schedule the next rescan using `rescan_interval_days`.

## P3 — Markdown AST parsing

- [x] Markdown-It parsing is pure, deterministic, and has HTML disabled.
- [x] Fixture coverage includes heading hierarchy, inline/reference links,
  tables, raw GitHub URLs, duplicate occurrences, and fenced/inline code
  exclusion.
- [x] Repository occurrences retain revision/source, heading path, and line
  location; repository identity is canonicalized.
- [x] A deeply nested-list fixture covers exact line boundaries, heading paths,
  table-row descriptions, and code exclusion.
- [x] Relative repository links resolve against the document's
  repo-relative path (path-absolute, protocol-relative, `../` escapes,
  encoded dot segments, table/reference forms) with depth-sensitive
  results counted in diagnostics; in-repo files, anchors, other hosts,
  non-http(s) schemes, and backslash/encoded-slash forms are rejected,
  and resolution performs no I/O.

## P4 — Keyword intelligence

- [x] Unicode normalization, configured n-grams/stopwords/weights, deterministic
  scoring, noise penalty, evidence aggregation, aliases, and lifecycle states
  are persisted.
- [x] Evidence is attributed to source, revision, line range, heading path,
  evidence type, text, and run.
- [x] Distinct canonical upstream source IDs contribute to source diversity.
- [x] Keyword mining does not write official taxonomy categories.
- [x] Alias creation is explicit by design; automatic inference/merging is not
  performed.

## P5 — Passive queue

- [x] Database constraint and scheduler enforce eligibility no earlier than
  the following run; jobs created in run N are excluded from run N.
- [x] Run-start job snapshot requires an earlier creation run and due status.
- [x] Query hashes, open-query deduplication, per-keyword/query and per-run
  limits, no-result cooldown, retry counts/backoff, leases, and results persist.
- [x] Results retain job, query, run, originating source, and canonical result.
- [x] A two-run test reopens SQLite between runs, proves run 1 does not search
  its new jobs, and proves run 2 searches and persists attributed results.
- [x] A separate per-keyword cooldown duration (`keyword_cooldown_days`) gates
  requalification independently of no-result query cooldown.

## P6 — Unified orchestration

- [x] Run numbers are monotonic under `BEGIN IMMEDIATE`.
- [x] Pipeline executes prior jobs before discovery/fetch/parse/mining and only
  queues new searches after the eligibility snapshot.
- [x] Changed documents, repository provenance, categorization, scoring, and
  keyword mining are integrated with existing storage and scoring.
- [x] Reprocessing is idempotent for entries, evidence, and search results.
- [x] Interrupted running keyword jobs become retryable after lease expiry.
- [x] `--resume` reuses the newest interrupted (`running`/`failed`) run number
  and restores per-stage checkpoints (migration `0002`,
  `discovery_run_stages`): completed stages are skipped; interrupted stages
  resume from their cursor (per-job searches, per-source fetches,
  per-document parses) and finish idempotently without double-counting stats.
  Covered by crash-simulation tests for the parse and fetch stages.
- [x] A mocked `awesome sync` integration test covers the full intelligence
  pipeline plus legacy collection, and a second run proves queued search
  execution.

## P7 — Automation and operations

- [x] Daily, weekly, and manual workflows share a non-cancelling concurrency
  group.
- [x] The SQLite database is restored from and saved to a GitHub Actions
  artifact, while generated data/docs remain committed and the database is
  removed from the Git index before workflow commits.
- [x] Manual rebuild mode no longer deletes live database/history.
- [x] Daily workflow summary includes the pipeline JSON metrics.
- [x] Latest-run reports include API calls, transport/job retries, remaining
  rate limit when supplied, and budget-exhausted counters.
- [x] An automated SQLite online backup/restore test confirms queue state
  survives, and workflow configuration is tested to preserve database state
  through artifacts under the shared concurrency group.

## Release status

- [x] Existing and new unit tests pass in this environment.
- [x] Migration upgrade, two-run passive queue, and package-wheel resource
  inclusion are verified.
- [x] No unit test makes live GitHub requests.

## Documented limitations (not required gates)

- README validation is heuristic: lists that keep their entries in linked
  sub-pages can score below `readme_min_score` and be rejected until a
  later sighting, and an unreadable README fails open on metadata alone.
- Parallel fetching spans sources only (files within a source stay
  sequential), is capped at 16 workers, and defaults to serial
  (`max_concurrency: 1`) unless configured higher.
- Search coverage is bounded by `max_search_pages` and is not exhaustive.
- Checkpoints are per-stage with in-stage cursors for jobs/fetch/parse;
  discovery and queue stages re-run idempotently when interrupted (they are
  cheap and deduplicated), and a job left `running` by a crash is only
  re-eligible after its lease expires.
- Alias inference is manual/explicit.
- A real cross-workflow Actions run is not executed by the unit suite; workflow
  persistence is verified by configuration assertions plus the backup/restore
  test.
