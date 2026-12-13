# Awesome Intelligence Expansion — Remaining Work

This is the follow-up list, not a phase completion claim. Verified phase status
and acceptance gates are in [`docs/acceptance-criteria.md`](docs/acceptance-criteria.md).

## Optional enhancements

- [ ] Add README-based validation after metadata source classification.
- [ ] If parallel fetch is needed, implement bounded concurrency rather than
  setting `max_concurrency` above the current serial executor.
- [ ] Decide whether relative repository links should be supported; the current
  parser intentionally accepts only direct GitHub repository URLs.
- [ ] Add automatic alias suggestions (without silently merging canonical
  terms); aliases are currently explicit.
- [ ] Expose oldest-due age and per-provider budget metrics in
  `awesome queue stats` if operations need them.

## Compatibility decisions

- [ ] Decide whether command-specific JSON should become a versioned shared
  envelope; current output shapes are command-specific.

## Verification commands recorded

- Baseline: `uv run pytest -q` — 312 passed.
- Current implementation: `uv run pytest -q` — see the final validation
  record in `docs/implementation-audit.md`; rerun before release.
- Current targeted Ruff: `uv run --extra dev ruff check src/intelligence tests/test_intelligence.py`.
- Lock: `uv lock --check --offline`.
- Wheel: `uv build --offline --wheel`.
- Baseline/current mypy reports existing legacy errors; see the audit.
