# Awesome Intelligence Expansion — Implementation Plan and Status

## Objective

Extend the existing collector with an independent Awesome-source registry,
bounded incremental Markdown fetch, source-attributed parsing, deterministic
keyword intelligence, and a persisted search queue that only executes
keywords discovered in an earlier run.

## Architecture and compatibility

- Keep the Click `awesome` entrypoint, legacy top-level commands, repository
  IDs (`github:owner/name`), SQLite store, GitHub client, and existing
  repository/category/scoring/export paths.
- `config/categories.yml` remains the only official taxonomy authority.
- Add `src/intelligence/` for source fetching, parsing, keyword processing,
  and orchestration. Add the source/keyword schema through migration `0001`.
- Store bounded Markdown bodies under `data/cache/markdown`; SQLite stores
  metadata, revisions, provenance, queue state, and run metrics.
- Persist Actions state by committing `data/` and `docs/`, serialized with a
  shared non-cancelling workflow concurrency group.

## Phase status

### Phase 0 — Baseline and compatibility

**Implemented:** repository/CLI/storage/workflow audit, disposable baseline
database inspection, migration choice, baseline tests and quality results.
`docs/implementation-audit.md` records commands and findings.

**Remaining:** comprehensive tests for all legacy public option/output
combinations are not exhaustive; current regression tests cover every legacy
top-level command's help/options plus `collect --dry-run` JSON, and the original
suite continues to exercise existing behavior.

### Phase 1 — Source registry

**Implemented:** seed/search/topic candidate discovery, canonical IDs,
provenance, confidence, branch and scan state, idempotent registration,
source list/discovery CLI, queued scans, bounded multi-page search, fork
collapse to upstream identity, and metadata classifier. Pagination/topic and
false-positive behavior is tested.

**Remaining:** classification does not inspect README evidence, and search
coverage is bounded rather than exhaustive.

### Phase 2 — Incremental fetch

**Implemented:** Git tree/Contents API fetch, configured Markdown path
patterns, blob/content hashes, ETag/Last-Modified metadata, content-addressed
cache, byte/file/source/run limits, response cap, timeout, host/redirect
validation, transient API retry, configurable rescan interval, failure-count
cap, and preservation of successful revisions.

**Remaining:** fetch is sequential.

### Phase 3 — Markdown parser and entries

**Implemented:** pure Markdown-It parsing with table support, heading paths,
links, reference links, raw GitHub repository URLs, tables, nested lists, code
exclusion, entry provenance, exact line-boundary fixtures, and legacy parser
call sites left unchanged.

**Remaining:** relative links are intentionally not resolved.

### Phase 4 — Keyword intelligence

**Implemented:** conservative Unicode normalization, n-grams, stopwords,
source-attributed evidence, deterministic scoring, explicit aliases, lifecycle
states, review commands, fork-collapsed source diversity, and taxonomy
isolation.

**Remaining:** aliases are explicit rather than inferred.

### Phase 5 — Passive queue

**Implemented:** persisted job/query/results, deduplication, eligibility
constraints, run-start snapshot, retries, no-result cooldown, per-keyword
cooldown, leases, bounded job selection, and automated next-run integration
coverage.

**Remaining:** none required for this phase.

### Phase 6 — Unified pipeline

**Implemented:** run numbering, pass-through legacy collection, prior-job execution before
new discovery, source fetch/parse/enrichment, keyword scoring, next-run job
creation, metrics, idempotent repeated processing, and `--resume` of the newest
interrupted run.

**Remaining:** none required for this phase. Resume restores per-stage
checkpoints (migration `0002`): completed stages are skipped and interrupted
stages continue from their persisted cursor idempotently.

### Phase 7 — Workflows and operations

**Implemented:** daily sync, existing weekly/manual workflows, shared
concurrency, database/cache commit persistence, non-destructive manual rebuild,
JSON workflow summary, richer API/retry/budget reporting, backup/recovery
guidance, and automated backup/restore plus workflow configuration tests.

**Remaining:** a real cross-workflow Actions run is outside the unit suite.

## Release gate

The current verified checks and outstanding acceptance items are tracked in
[`docs/acceptance-criteria.md`](docs/acceptance-criteria.md). Do not mark the
expansion complete until every required gate is verified, including a persisted
two-run test in which a job created in run N executes only in run N+1 or later.
