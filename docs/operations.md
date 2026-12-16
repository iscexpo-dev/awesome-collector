# Operations and GitHub Actions

## Durable state

The operational database is `data/database/awesome.sqlite`; fetched bodies are
under `data/cache/markdown`. The three Actions workflows restore the latest
`awesome-sqlite` artifact before collection and upload the updated database
after validation. Older database artifacts are deleted after the replacement
is uploaded, so the latest database remains the durable queue state without
accumulating copies or exceeding GitHub's 100 MB Git file limit. The current
artifact is retained for up to 90 days. The first run uses the checked-in
database as a bootstrap if no artifact exists.

Generated data and documentation continue to be committed with
`git add data docs`; the ignored operational database is explicitly removed
from the Git index before each workflow commit.

All three state-mutating workflows use the shared
`awesome-collector-state` concurrency group with `cancel-in-progress: false`.
The workflows commit after the run and rebase against `main` before pushing.
Do not run an external writer concurrently with Actions.

## Workflow behavior

- Daily: `awesome sync`, validation, and generated indexes; the JSON sync
  summary is appended to the GitHub Actions job summary.
- Weekly: legacy Awesome-list discovery, score/report maintenance, then commit.
- Manual: legacy discovery/update/full sync modes; the `rebuild` option now
  performs sync, score, and generation without deleting the database or
  historical records.

The workflow schedules remain daily and weekly; shared concurrency serializes
overlapping work rather than creating duplicate schedules.

## Secrets and rate limits

Actions uses its configured `GITHUB_TOKEN` secret. Public API access can work
without a token but has lower rate limits. The client never logs authorization
headers or tokens, rejects redirects, checks final API host/scheme, caps
responses, and retries transient/rate-limited responses a bounded number of
times. Job and source retry timestamps persist in SQLite.

## Current reporting

`awesome report --discovery --keywords --format json` reports source counts,
scan/document totals, keyword totals, queue statuses, and the latest run
summary. The summary includes API calls, transport retries, keyword-job
retries, remaining rate limit when GitHub supplies it, and budget-exhausted
source/job counts. Daily Actions appends the pipeline JSON to the step summary.

## Backup and validation

Before manually applying changes to production state, make a copy with SQLite's
online backup API:

```python
import sqlite3

source = sqlite3.connect("data/database/awesome.sqlite")
backup = sqlite3.connect("/safe/path/awesome-backup.sqlite")
source.backup(backup)
backup.close()
source.close()
```

Check a backup with `PRAGMA integrity_check` and `PRAGMA foreign_key_check`.
Exercise restores and migrations on the copy, never on the only database.
The test suite exercises this online backup/restore flow and confirms queued
jobs remain eligible on the restored copy. The latest Actions database artifact
is the durable workflow state, not a historical backup.

## Coverage

Report observed coverage and scan freshness, not “all Awesome repositories.”
GitHub Search is not exhaustive, and private, deleted, or unindexed
repositories are outside this collector's coverage.
