# Awesome Collector

Daily GitHub Actions Awesome Repository Collector for the NRE Lab knowledge-base ecosystem. It discovers and enriches repositories from curated Awesome lists while preserving source provenance, taxonomy, scores, and exports.

## Quick start

```bash
pip install -e .
awesome collect
awesome discover
awesome sync
awesome validate
awesome generate
```

`awesome sync` runs the Awesome intelligence pipeline and then the existing
repository collection flow. It preserves the command's existing invocation
and supports `--github-token` and `--dry-run`.

## Commands

| Command | Description |
|---|---|
| `awesome collect` | Collect repositories from GitHub |
| `awesome collect-from OWNER REPO` | Collect repositories referenced by one list |
| `awesome discover` | Discover Awesome lists using the legacy workflow |
| `awesome sync` | Run source intelligence, then collect repositories |
| `awesome update` | Update repository metadata |
| `awesome refresh` | Incrementally refresh due repository metadata |
| `awesome validate` | Validate data integrity |
| `awesome score` | Score all repositories |
| `awesome generate` | Generate indexes and documentation artifacts |
| `awesome report [--daily]` | Generate reports |
| `awesome diff DATE1 DATE2` | Compare daily snapshots |
| `awesome export --format json|sqlite` | Export data |
| `awesome trending` | Show trending repositories |
| `awesome sources discover\|list\|scan` | Manage Awesome source candidates and scans |
| `awesome parse` | Parse cached source documents without network access |
| `awesome keywords mine\|list\|show\|approve\|reject\|alias\|queue\|search` | Review terms and manage future searches |
| `awesome queue stats` | Show persisted keyword job counts |

Use `awesome --help` and nested `--help` for current options.

## Awesome intelligence

The additive pipeline keeps Awesome-list sources separate from ordinary
repositories. It fetches only configured Markdown paths through the GitHub API,
stores bounded content-addressed documents under `data/cache/markdown`, and
persists revision, occurrence, keyword, and search-job metadata in SQLite.
Markdown links are treated as data; arbitrary external URLs are never fetched.

Keyword mining is deterministic and local. Mined terms are not taxonomy
categories; `config/categories.yml` remains the sole authority for official
categories. Jobs created in run N are eligible no earlier than run N+1, and
the scheduler snapshots eligible jobs before parsing or mining.

Start-point and budget configuration is in
[`config/source-discovery.yml`](config/source-discovery.yml) and
[`config/keyword-discovery.yml`](config/keyword-discovery.yml). The
`GITHUB_TOKEN` environment variable is optional for public API access and
improves rate limits. Tokens are never stored in the database.

## Data, migrations, and Actions

The existing repository tables remain intact. Migration `0001` adds the
Awesome source, document revision, entry, keyword, queue, and search-result
tables; migration `0002` adds per-stage resume checkpoints so
`awesome sync --resume` skips completed stages. SQLite is the operational
source of truth at `data/database/awesome.sqlite`; Markdown cache bodies are
derived artifacts. The daily, weekly, and manual Actions workflows serialize
writes and preserve the database as a GitHub Actions artifact, avoiding
GitHub's 100 MB file limit. Each run restores the latest database artifact and
replaces older copies; generated data and docs remain committed to the
repository.

The manual `rebuild` mode is non-destructive: it runs sync, scoring, and index
generation without deleting the database or historical records.

## Development

```bash
uv sync --extra dev
uv run pytest -q
uv run ruff check .
uv run mypy src
```

Feature behavior and operational details:

- [Implementation audit](docs/implementation-audit.md)
- [Architecture](docs/architecture.md)
- [Source discovery](docs/source-discovery.md)
- [Markdown parser](docs/markdown-parser.md)
- [Keyword intelligence](docs/keyword-intelligence.md)
- [Passive discovery](docs/passive-discovery.md)
- [CLI contracts](docs/cli-contracts.md)
- [Operations](docs/operations.md)
- [Phase acceptance criteria](docs/acceptance-criteria.md)
- [Fixture-based two-run report](docs/sample-run-report.json)

The collector reports observed coverage only. GitHub Search is not exhaustive,
and inaccessible, private, deleted, or unindexed repositories are outside its
coverage.
