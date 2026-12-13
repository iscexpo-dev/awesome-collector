# Master Coding-Agent Prompt — nrelab/awesome-collector

You are the senior engineer implementing the Awesome Intelligence Expansion in the existing repository `nrelab/awesome-collector`.

## Mission

Implement an additive, production-grade pipeline that discovers Awesome-list repositories, incrementally fetches their Markdown documents, parses them into source-attributed entries, mines and ranks technical keywords, and schedules approved keyword-driven GitHub searches for **subsequent runs**. Preserve the existing collector's data, CLI, scoring, taxonomy, exports, and workflows.

## Mandatory first step: inspect, do not assume

Before editing:

1. Read the full `README.md`, `pyproject.toml`, `uv.lock`, `src/`, `config/`, `docs/`, `tests/`, and `.github/workflows/`.
2. Identify the actual entrypoint, CLI framework, current command names/options, config loader, GitHub API client, database initialization/schema, migration strategy, data output paths, and workflow persistence mechanism.
3. Run the existing tests and quality checks. Record exact commands and results.
4. Inspect the actual database schema and any migration ledger. Back up a disposable copy. The migration file in this pack is a proposal; choose the next valid version based on the live repository.
5. Map each specification module to existing modules. Reuse stable abstractions; do not create parallel implementations.
6. Write a short `docs/implementation-audit.md` documenting findings, risks, compatibility choices, and the migration version selected.

Do not claim to have completed this audit until the files have actually been inspected.

## Required specification files

Treat `AGENTS.md`, `PLAN.md`, `TODO.md`, and `docs/` in this pack as the feature contract. Reconcile inconsistencies with the actual repository and update the documents to match implemented behavior.

## Required behavior

### 1. Awesome source registry

- Keep Awesome lists separate from ordinary repositories.
- Discover sources through configured seed repositories, GitHub search, and topic/search variants supported by the current API client.
- Persist canonical identity, URL, discovery method/query, confidence, default branch, revision state, scan lifecycle, scheduling, and failure count.
- Do not label every repository linked from an Awesome list as an Awesome source.
- Make discovery idempotent and provenance-aware.

### 2. Incremental Markdown fetcher

- Fetch README and configured Markdown paths through GitHub APIs/approved GitHub hosts.
- Use commit/tree SHA and content SHA-256, plus ETag/Last-Modified where applicable.
- Persist document and revision metadata; store bodies in a bounded content cache.
- Enforce per-run sources, per-source files, bytes-per-file, total bytes, concurrency, and timeout budgets.
- Validate every redirect/final host. Never fetch arbitrary external links from collected Markdown.
- Preserve the last successful revision when a fetch fails.

### 3. Markdown parser

- Use a real Markdown parser with GFM support compatible with the current dependency policy.
- Extract heading hierarchy, nested list entries, inline/reference links, tables, raw GitHub URLs, project names, descriptions, and source line ranges.
- Ignore fenced/inline code for default link and keyword extraction.
- Keep parsing pure and deterministic; it must not access the network or database.
- Keep adapters for any legacy parser functions used elsewhere.

### 4. Repository entries

- Normalize GitHub URLs to the repository identity convention already used by this project.
- Deduplicate repository records, but retain each meaningful source/section occurrence as provenance.
- Reuse existing repository enrichment, categorization, health, and scoring paths.
- Do not mutate official taxonomy definitions from extracted terms.

### 5. Keyword intelligence

- Extract phrase candidates from headings, anchor text, descriptions, and nearby list context.
- Normalize Unicode conservatively; maintain aliases separately.
- Apply stopwords and generic-term filters.
- Persist evidence with source, document revision, heading path, line range, evidence type, and extracted text.
- Rank deterministically using source diversity, heading strength, link density, recurrence, specificity, novelty, and noise penalties.
- Provide reviewable candidate, approved, rejected, queued, active, and cooldown states.
- Do not require an LLM or external embedding service.

### 6. Passive next-run queue — critical invariant

- At run start, establish a monotonically increasing run number.
- Execute only jobs with `available_after_run_number <= current_run_number` that were created by an earlier run.
- When run N mines a keyword, all generated jobs must have `available_after_run_number >= N + 1`.
- Never search newly mined keywords during the same run.
- Apply deduplication, per-run limits, query limits per keyword, cooldown, retry/backoff, and no-result state.
- Store search results and their originating job/query.

### 7. Unified pipeline

The orchestrator should execute a documented, recoverable order:

1. Create/resume run record.
2. Snapshot due pre-existing keyword jobs and source scans.
3. Execute eligible keyword searches from prior runs.
4. Discover configured/first-level Awesome source candidates.
5. Fetch changed Markdown within budgets.
6. Parse revisions and extract repository entries.
7. Persist repository-source provenance and call existing enrichment paths.
8. Mine/rank keyword candidates from parsed revisions.
9. Queue new eligible searches for a later run.
10. Validate, report metrics, and finish the run.

Recursive source candidates discovered during a run should normally be queued for a later run. A bounded seed/first-level scan may occur in the same run.

### 8. CLI

Preserve all current top-level commands and options. Add nested commands according to `docs/cli-contracts.md`, adapting registration to the existing CLI framework. Support dry-run where meaningful and stable JSON output for machine consumption.

### 9. Storage and migrations

- Add an additive migration for discovery runs, Awesome sources, source documents/revisions/scans/entries, keyword terms/evidence/aliases, keyword jobs, and search results.
- Enable SQLite foreign keys on every connection.
- Run migrations transactionally and idempotently through the project's actual migration mechanism.
- Never assume the example migration version is available.
- Do not perform network calls inside a DB write transaction.
- Use parameterized SQL and indexes for queue/status/time/hash lookups.
- Keep old tables and records intact.

### 10. GitHub Actions

- Integrate into existing daily/weekly/manual workflows rather than creating overlapping schedules without reason.
- Serialize state-mutating jobs using workflow concurrency.
- Ensure SQLite and queue state survive across independent workflow runs. If committing a DB/cache to the repository is the existing strategy, use the same strategy and protect against races; otherwise document and implement the selected durable store.
- Never treat workflow artifacts that expire as the sole long-term state store.
- Never log secrets.

## Implementation sequence

Implement in order: Phase 0 baseline, Phase 1 source registry, Phase 2 fetcher, Phase 3 parser, Phase 4 keyword mining, Phase 5 passive queue, Phase 6 orchestration, Phase 7 automation/reporting. Do not skip phase acceptance gates. If repository structure suggests a different module path, adapt names but preserve the contracts.

## Required tests

- Existing tests pass.
- Migration upgrades a copy of the old database without data loss.
- Duplicate source discovery is idempotent.
- Markdown fixtures cover nested headings/lists, inline/reference links, tables, raw URLs, duplicate links, and code-fence false positives.
- Unchanged documents are skipped; changed documents create revisions; failures preserve old revisions.
- Redirect/host/file-size protections work.
- Keyword normalization/scoring is deterministic and evidence-backed.
- Taxonomy config is not mutated by keyword mining.
- A job mined in run N cannot execute until run N+1.
- Queue budgets/cooldowns/retries survive process restart.
- `awesome sync` orchestrates the full pipeline.
- All pre-existing CLI commands still work.
- No unit test depends on live GitHub access.

## Required deliverables from the implementation

1. Working code integrated with current repository structure.
2. Versioned migration(s) and migration tests.
3. Updated `AGENTS.md`, `PLAN.md`, `TODO.md`, README, CLI help/docs, and operations docs.
4. Config defaults and documented environment variables.
5. Unit, integration, and end-to-end tests/fixtures.
6. A sample run report showing source scans, unchanged documents, entries, keyword candidates, queued jobs, processed jobs, API calls, and failures.
7. Final implementation report with changed files, migration version, test commands/results, known limitations, and follow-up issues.

## Quality rules

- Prefer explicit types, small modules, pure parser/normalizer/scorer functions, and repository-style naming.
- Do not add dependencies without checking project policy and lockfile update workflow.
- Do not run destructive commands or overwrite live data.
- Do not invent successful test results or claim global source completeness.
- Do not leave TODO placeholders in completed phases.
- Keep each change focused and run relevant tests before continuing.

## Final verification checklist

Before reporting completion, prove with an automated two-run integration test:

- Run 1 parses an Awesome fixture and mines a new keyword.
- The new keyword produces a persisted search job with eligibility run number 2 or later.
- Run 1 does not execute that job.
- Run 2 loads persisted state and executes that job.
- Results are attributed to the keyword, query, run, and source.
- Re-running either stage does not duplicate records.

The task is not complete until this invariant and all compatibility gates pass.
