# Implementation Audit

## Repository baseline

- Entrypoint: `awesome = src.main:cli`; module execution is `python -m src.main`.
- CLI: Click; existing commands include `collect`, `collect-from`, `discover`,
  `sync`, `update`, `refresh`, `validate`, `score`, `generate`, `report`,
  `diff`, `export`, `trending`, `enrich`, `findings`, and `extract`.
- Configuration: `src.config` loads YAML from `config/`; the category taxonomy
  in `config/categories.yml` is validated and remains authoritative.
- GitHub access: `src.github.client.GitHubClient` wraps httpx and
  `search_repositories`/repository/content API calls. Search results use a
  configurable bounded page window (`max_search_pages`, default one page).
  Some legacy discovery methods swallow API errors.
- Existing parser: `src.parser.markdown` and `src.parser.categories`; their
  functions are called by legacy discovery and collection paths and must remain
  compatible.
- Storage: `src.storage.sqlite.SqliteStore` initializes six operational tables
  directly, opens short-lived SQLite connections, and has one inline
  compatibility migration for `categories.parent_id`. JSON output/cache data
  is written through `src.storage.json_store.JsonStore`.
- Existing data paths: SQLite at `data/database/awesome.sqlite`; JSON records,
  snapshots, and extracted repository content under `data/`; generated indexes
  under `docs/`.
- Automation: daily, weekly, and manual GitHub Actions workflows; the daily
  and weekly jobs commit `data/` and `docs/`, so the database is the cross-run
  state store. Existing workflows have no shared concurrency group.

## Baseline checks

- `uv run pytest -q`: **312 passed**, with an unknown `asyncio_mode` config
  warning and an un-awaited `AsyncClient.aclose()` runtime warning.
- `uv run ruff check .`: unavailable in the default environment (`ruff` not
  found). `uv run --extra dev ruff check .`: runs, reports existing lint
  findings (output exceeded the command preview limit).
- `uv run mypy src`: **15 existing errors** in six files. Re-running with
  `uv run --extra dev mypy src` reports the same 15 errors.
- `uv run python -m src.main --help`: confirmed the existing Click commands
  and command names above.

## Database audit and migration decision

- Inspected a disposable copy at `/tmp/awesome-collector-baseline.sqlite`;
  `PRAGMA integrity_check` returned `ok`.
- The current live database copy had `user_version=0`, no migration ledger, and
  tables `repositories`, `categories`, `repository_categories`, `sources`,
  `daily_metrics`, and `security_findings`, containing 559 repositories, 58
  categories, and 719 repository/category links. The earlier disposable
  baseline copy was empty.
- The only historical schema adjustment is the idempotent
  `categories.parent_id` addition in `SqliteStore`.
- **Selected migration version: `0001`**. There is no migration history to
  continue from at baseline. The additive migration was validated against a
  copy of the live database: row counts were unchanged,
  `PRAGMA integrity_check` returned `ok`, `PRAGMA foreign_key_check` returned
  no violations, and migration `0001` was recorded once. A later additive
  migration `0002` (`discovery_run_stages` resume checkpoints) follows the
  same ledger in version order; it was validated on disposable databases
  stopped at `0001` and on a copy of the live database (see below).

## Compatibility choices and risks

- Keep the Click root group and existing top-level commands/options; register
  the new pipeline as additive nested commands. `sync` now runs the intelligence
  pipeline before the legacy collection flow, preserving its existing
  `--github-token` and `--dry-run` options.
- Keep canonical repository IDs as `github:owner/name`, legacy parser
  functions, existing repository/category/source tables, scores, and exports.
- Store source/keyword state in new SQLite tables; keep fetched Markdown in a
  content-addressed cache beneath `data/cache/markdown`.
- Keep generated `data/` outputs committed, store the operational database in
  a GitHub Actions artifact to avoid Git's file-size limit, and serialize all
  state-mutating workflows with a shared concurrency group.
- Source discovery results are candidates, not confirmations. Recursive links
  are not promoted to Awesome sources without separate classification
  evidence.
- The new API fetch path rejects redirects and validates the GitHub API host;
  no Markdown destination URL is fetched. Existing API calls retain their
  established decoded-JSON interface.
- The working tree includes an uncommitted specification pack and a modified
  README. Those inputs are retained and integrated rather than reverted.

## Implementation verification

- Migrations `0001`–`0002` are packaged under `src/storage/migrations/`; the
  migration tests upgrade a disposable legacy database (pre-`0001`) and a
  database stopped at `0001`, verifying pre-existing rows/runs survive. The
  production database is not used as a migration test target.
- The pipeline persists run numbers, sources, document revisions, entries,
  keyword evidence, queue jobs, and attributed search results. Automated tests
  cover the two-run passive invariant across reopened SQLite, CLI-level
  `awesome sync` plus legacy collection, pagination/false-positive filtering,
  source retry caps, nested-list parsing, fork collapse, per-keyword cooldown,
  resume, and online backup/restore.
- Resume is checkpointed per stage (`discovery_run_stages`): crash-simulation
  tests interrupt the pipeline during parse (completed jobs/discovery/fetch
  stages are skipped, no extra tree/seed calls) and during fetch of the
  second source (the already-fetched source is not re-fetched), then resume
  the same run number to completion without duplicate entries or
  double-counted stage stats.
- Current sample run output was generated with the mocked `FixtureGithub`
  client and is saved in `sample-run-report.json`; it reports 20 API calls on
  run 1 (including repository enrichment) and 10 on run 2.
- Metadata-passing candidates (search/topic, keyword-search, recursive)
  are additionally README-validated: the fetched README is scored for
  curated-list structure and candidates below `readme_min_score` are
  rejected/demoted, with `readme_validated`/`readme_rejected`/
  `readme_unavailable` counters in pipeline stats. An unreadable README
  fails open; configured seeds bypass the gate.
- Source fetching is bounded-parallel across sources via
  `MarkdownFetcher.scan_many()` (workers =
  `min(max_concurrency, 16, source_count)`, default 1 = serial) with a
  grant/refund allocator enforcing the run byte budget across concurrent
  scans, serialized cache writes, and a lock-guarded shared GitHub
  client. The pipeline fetch stage and `awesome sources scan` use it.
- Remaining known limitations are tracked in `acceptance-criteria.md`:
  heuristic README validation, bounded search coverage, and
  explicit-only alias creation.

## Final validation record

- Relative repository links are now supported in the intelligence
  parser by pure string resolution against the document's repo-relative
  path (no fetching, no branch modelling); see `docs/markdown-parser.md`.
- `uv run pytest -q`: **357 passed**.
- `uv run --extra dev ruff check src/intelligence tests/test_intelligence.py src/storage/sqlite.py`:
  passed.
- `uv run --extra dev mypy src/intelligence src/storage/sqlite.py src/main.py src/github/client.py`:
  **11 errors in six legacy components** remain (`src/storage/markdown.py`,
  `src/parser/categories.py`, `src/github/client.py`, `src/scoring/activity.py`,
  `src/discovery/awesome_lists.py`, and `src/discovery/__init__.py`). No mypy
  errors were reported in `src/intelligence/`.
- `uv lock --check --offline`: passed.
- `uv build --offline --wheel`: passed; the wheel contains
  `src/storage/migrations/0001_awesome_intelligence.sql` and
  `src/storage/migrations/0002_resume_checkpoints.sql`.
- Migration `0001` against a temporary copy of the live 559-repository
  database: passed with unchanged row counts, `integrity_check=ok`, no
  foreign-key violations, and one ledger entry. A later CLI smoke check
  upgraded the local `data/database/awesome.sqlite` to `0001`;
  repository/category/link row counts remained 559/58/719 and all new
  pipeline tables were empty.
- Migration `0002` against a fresh temporary copy of that database: passed
  with unchanged 559/58/719 row counts, `integrity_check=ok`, no foreign-key
  violations, and ledger `[0001, 0002]`. The tracked live database itself was
  left at `0001`; `0002` applies automatically on the next real store open.
- Root/nested CLI help, all workflow YAML parsing, and sample JSON parsing:
  passed.
- The new pipeline has only mocked GitHub responses in unit/integration
  tests; no live GitHub request was made during validation.
