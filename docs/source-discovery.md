# Source Discovery and Scraping

## Discovery

Runtime settings are loaded from [`config/source-discovery.yml`](../config/source-discovery.yml).
The discoverer accepts configured canonical seeds, GitHub repository search
queries, and topic queries using the existing GitHub API client. Search results
are fetched over a bounded page window controlled by `max_search_pages` and are
classified by repository name, topics, description, and primary language. Fork
search results are collapsed to their upstream repository identity so a fork
does not inflate source diversity. Configured seeds are trusted inputs.

An ordinary project linked from a list is not automatically an Awesome source.
Recursive and keyword search results are registered only when metadata
classification reaches the configured confidence threshold. Recursive
candidates are queued and are selected for scanning on a later run.

### README validation

Metadata classification is necessary but not sufficient for search, topic,
keyword, and recursive candidates. After a candidate reaches
`min_confidence`, its README is fetched once through the GitHub API
(`readme_max_bytes` cap, `download_url` never followed) and scored by
`validate_readme()` in `src/intelligence/sources.py`: distinct outbound
repository links (excluding self-links), curated-list framing in the
title/intro, section count, entry-description density, and structured
list/table entries, reusing the pure Markdown parser so code content never
contributes links. A fetched README scoring below `readme_min_score`
(default 0.50) rejects the candidate: discovery does not register it,
keyword search demotes it to `repository_candidate`, and recursive
registration is withheld (the repository itself is still enriched).
Combined confidence is `0.4 * metadata + 0.6 * README` with
`readme_validated` plus the README evidence labels stored as classification
evidence. If no README can be read, validation fails open on the metadata
decision (`readme_unavailable` evidence). Configured seeds bypass the gate
as trusted operator input. Tune or disable via
`readme_validation_enabled`, `readme_min_score`, and `readme_max_bytes`
under `limits` in `config/source-discovery.yml`. Pipeline runs report
`readme_validated` / `readme_rejected` / `readme_unavailable` counters for
the discovery stage; validation outcomes are cached per run so repeat
sightings of the same candidate do not refetch its README.

## Markdown path and request policy

`markdown_paths` contains the allowed path patterns. Defaults include root
README Markdown, `docs/`, and `lists/` Markdown; generated, vendor, build, and
changelog directories are excluded. The fetcher reads the Git tree and GitHub
Contents API only. It never dereferences URLs found in a document.

GitHub API requests reject redirects and verify the final scheme and host.
Responses are capped at 20 MB, and request timeouts are configurable.
Source scanning is bounded-parallel via `MarkdownFetcher.scan_many()`:
effective workers are `min(max_concurrency, 16, source_count)`, so the
default `max_concurrency: 1` is exactly the legacy serial loop and raising
it (up to the hard cap of 16) overlaps the network-bound scans of
different sources while each source's files stay sequential. The run-wide
byte budget is enforced with a grant/refund allocator — a scan reserves
`min(per-source cap, remaining budget)` when it starts and refunds the
unused portion on completion — so concurrent scans can never exceed
`max_total_bytes_per_run` in aggregate. Reports are returned in input
order; the pipeline checkpoints each source as it completes, and on a
crash not-yet-started scans are cancelled. Cache writes are serialized
with a fetcher lock (network fetching is not), and the shared GitHub
client guards its counters/rate-limit state with a lock that is never
held during I/O or sleeps. Both `awesome sync` and `awesome sources scan`
use `scan_many()`.

Budgets include maximum sources and files per run/source, bytes per file,
bytes per source, bytes per run, and total cache bytes. When the cache is full,
unreferenced historical bodies are removed before a new body is stored. Current
revision bodies are preserved; if they leave insufficient room, the new
revision is not committed and the scan records the failure.

## Incremental state

The fetcher records the resolved default branch, latest commit SHA, per-path
Git blob SHA, content SHA-256, ETag, Last-Modified, canonical document URL,
byte count, and cache path. A matching blob SHA skips the Contents request. A
matching content SHA avoids a duplicate revision while updating observed
upstream metadata. A later fetch failure does not replace the last successful
revision.

GitHub API requests retry transient 429/5xx responses and rate-limited 403
responses up to three attempts, respecting `Retry-After` or the rate-limit
reset header where supplied. Search jobs also persist capped exponential retry
state. Failed or partial source scans enter `retry_wait` with a persisted
`next_scan_at`, increment `failure_count`, and are disabled after
`max_failure_count` consecutive failures. Successful scans set the next rescan
time from `rescan_interval_days`.

## Observed limitations

- Search is bounded by `max_search_pages`; it is not exhaustive.
- README validation is a heuristic score over the fetched README; a list
  whose README is mostly in linked sub-pages can score below threshold and
  be rejected until a later discovery sighting, and an unavailable README
  deliberately fails open on metadata.
- Parallel fetching is bounded across sources only (files within a source
  stay sequential), capped at 16 workers, and shares one GitHub client
  whose hourly request pacing therefore applies to all workers combined.

Coverage reports are observations, not claims that all public Awesome lists
were discovered.
