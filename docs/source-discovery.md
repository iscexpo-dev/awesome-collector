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

## Markdown path and request policy

`markdown_paths` contains the allowed path patterns. Defaults include root
README Markdown, `docs/`, and `lists/` Markdown; generated, vendor, build, and
changelog directories are excluded. The fetcher reads the Git tree and GitHub
Contents API only. It never dereferences URLs found in a document.

GitHub API requests reject redirects and verify the final scheme and host.
Responses are capped at 20 MB, and request timeouts are configurable. The
current fetcher is sequential (`max_concurrency: 1`); it does not create
parallel requests. Do not configure a higher value expecting parallelism.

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
- The source classifier uses metadata; it does not fetch README evidence to
  validate a candidate before registering it.
- The request executor is serial.

Coverage reports are observations, not claims that all public Awesome lists
were discovered.
