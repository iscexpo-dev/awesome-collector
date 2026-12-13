# Passive Next-Run Discovery Queue

## Core invariant

A keyword mined in run N is never searched in run N. Jobs created by run N have
`available_after_run_number >= N + 1`. The SQLite constraint enforces the
minimum eligibility number, and the scheduler also requires
`created_run_number < current_run_number`.

## Run and scheduling behavior

Each invocation creates a monotonically increasing run number under a SQLite
`BEGIN IMMEDIATE` transaction. At startup the pipeline snapshots eligible
queued/retry jobs before discovery, parsing, or keyword mining. Only jobs from
that snapshot are executed during that invocation.

Interrupted runs can be resumed with `awesome sync --resume` / the pipeline
`resume` flag. Resume reuses the interrupted run's number only when it is still
the newest run, then re-executes stages idempotently; there are no per-stage
checkpoints. A normal invocation always gets a new run number, and stale
`running` keyword jobs with expired leases are returned to retry state. This
preserves the passive gate.

## Query generation and budgets

Configured templates use normalized query hashes and enforce query-count and
per-run job limits. Query jobs store their keyword, source, originating run,
eligibility run, provider, attempt count, maximum attempts, and retry time.
Concurrent open queries are deduplicated. No-result queries are held by a
configurable cooldown; transient failures use persisted capped exponential
backoff. Keywords in cooldown are additionally held for
`keyword_cooldown_days` since their last status update.

## Job and term lifecycle

Jobs use `queued`, `running`, `succeeded`, `no_results`, `retry_wait`, `failed`,
`cancelled`, and `cooldown` states. Keywords support candidate, approved,
queued, active, rejected, merged, insufficient-evidence, and cooldown states.
Searches do not begin immediately from `keywords.queue` or `keywords.approve`;
the next run must take a fresh eligibility snapshot.

## Result provenance

Each result row references the job, discovery run, originating Awesome source
when known, canonical repository ID, query text through the job, and result
classification. Reprocessing the same job/result pair is idempotent.

## Boundaries and limitations

- Search results are candidates; repository metadata classification is
  separate from ordinary project discovery.
- Newly registered recursive and keyword-derived sources are queued for a
  later scan. Configured seeds and first-level search results can be processed
  in the current run.
- Queue scheduling is bounded by the configured source/query/job limits; there
  is no claim of exhaustive GitHub search coverage.

The persisted two-run invariant is exercised by
[`tests/test_intelligence.py`](../tests/test_intelligence.py).
