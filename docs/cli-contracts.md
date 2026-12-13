# CLI Contracts

## Compatibility

Preserve the existing Click root and commands: `collect`, `collect-from`,
`discover`, `sync`, `update`, `refresh`, `validate`, `score`, `generate`,
`report`, `diff`, `export`, `trending`, `enrich`, `findings`, and `extract`.
Do not change current defaults/options without regression tests and a
documented compatibility decision. The options below describe additive Click
commands; use `awesome <group> --help` for the installed version.

## Global conventions

- Configuration and database paths currently use the project defaults
  (`config/` and `data/database/awesome.sqlite`); global `--config` and `--db`
  options are not implemented.
- JSON output is available on commands exposing `--format json`; it is stable
  for the current response shape.
- `--dry-run` is available on mutating commands where it can report planned
  work; it does not persist state or execute searches.
- `--limit N` uses positive integer validation on the new nested commands.
- Click handles invalid arguments and operational errors using its standard
  exit codes; there are no separate rate-limit/migration exit codes yet.

## New command contracts

### `awesome sync`

```text
awesome sync [--github-token TOKEN] [--dry-run] [--resume]
```

Runs prior eligible keyword jobs, source discovery/fetch/parse/mining, and then
the legacy collection flow. `--dry-run` performs no persistence or searches.
`--resume` reuses the newest interrupted (`running`/`failed`) discovery run
number and restores its per-stage checkpoints: completed stages are skipped
and interrupted stages continue from their persisted cursor idempotently.

### `awesome sources discover`

```text
awesome sources discover [--method seed|search|topic|all]
                         [--query QUERY ...]
                         [--limit N]
                         [--min-confidence FLOAT]
                         [--dry-run]
                         [--format text|json]
```

Discovers candidate Awesome sources and stores provenance/confidence. Does not mark all search results as confirmed sources.

### `awesome sources list`

```text
awesome sources list [--status STATUS] [--due] [--limit N]
                     [--format text|json]
```

Read-only registry query.

### `awesome sources scan`

```text
awesome sources scan [--source github:OWNER/REPO]
                      [--due-only] [--force] [--limit N]
                      [--max-files N] [--dry-run]
                      [--format text|json]
```

Fetches configured Markdown documents and creates document revisions. Without
`--due-only`, `scan` considers all registered sources; `--due-only` selects
sources eligible by lifecycle and retry time. `--force` bypasses content-SHA
skip where safe but does not delete history.

### `awesome parse`

```text
awesome parse [--source github:OWNER/REPO] [--changed-only]
              [--revision REVISION_ID] [--limit N]
              [--dry-run] [--format text|json]
```

Parses already fetched/cached documents only; performs no HTTP requests.

### `awesome keywords mine`

```text
awesome keywords mine [--run-id RUN_ID] [--source github:OWNER/REPO]
                      [--min-confidence FLOAT] [--dry-run]
                      [--format text|json]
```

Mines terms from cached parsed revisions and persists evidence/candidates. It
never runs GitHub searches. `--min-confidence` is the minimum deterministic
candidate score.

### `awesome keywords list`

```text
awesome keywords list [--status STATUS] [--min-score FLOAT]
                      [--limit N] [--format text|json]
```

### `awesome keywords show`

```text
awesome keywords show TERM [--evidence-limit N] [--format text|json]
```

Shows aliases, lifecycle, source diversity, evidence, score breakdown, and future jobs.

### `awesome keywords approve|reject`

```text
awesome keywords approve TERM [--reason TEXT]
awesome keywords reject TERM [--reason TEXT]
awesome keywords alias TERM ALIAS [--type variant|acronym|spelling|plural|manual]
```

Mutates review state and records timestamp plus optional reason. Actor identity
is not currently recorded. These commands do not execute searches immediately.

### `awesome keywords queue`

```text
awesome keywords queue [--min-confidence FLOAT] [--limit N]
                       [--dry-run] [--format text|json]
```

Creates future query jobs. Every job created by run N is eligible no earlier than N+1.

### `awesome keywords search`

```text
awesome keywords search [--due-only] [--limit N]
                         [--dry-run] [--format text|json]
```

Executes previously queued eligible jobs only. Due-only selection is the
default; the current command does not offer a switch to execute not-yet-due
jobs.

### `awesome queue stats`

```text
awesome queue stats [--format text|json]
```

Currently reports counts by job status. Oldest-due age and per-provider budget
metrics are not yet exposed by this command.

### `awesome report --discovery` / `--keywords`

The current additive options are `awesome report --discovery`,
`awesome report --keywords`, and `--format text|json`. Existing report output
is unchanged when those options are omitted.

## Exit codes and JSON shape

The CLI currently relies on Click's standard exit behavior; it does not have
separate rate-limit, migration, or validation exit codes. Commands that support
JSON return their command-specific data shape. There is not yet a shared,
versioned JSON envelope.
