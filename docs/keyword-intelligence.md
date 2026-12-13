# Keyword Intelligence

Keywords are deterministic discovery vocabulary, not official taxonomy values.
The only source of official category names remains `config/categories.yml`.

## Evidence and extraction

The parser emits evidence from headings, inline/reference link labels,
descriptions, list context, and table cells. Fenced and inline code are excluded.
Evidence is persisted with Awesome source ID, document revision ID, evidence
type/text, heading path, line range, extractor version, and run ID. The
corresponding revision provides document path, URL, commit/blob/content hashes,
and cache location.

The normalizer uses Unicode NFKC, casefolding, whitespace normalization, and
conservative punctuation trimming. It does not stem terms. Contiguous phrases
between configured `min_tokens` and `max_tokens` are considered; configurable
stopwords and built-in generic terms are removed. Explicit aliases are stored
separately and can be added with `awesome keywords alias`.

## Ranking

Candidates aggregate evidence across all parsed revisions in a run before
scoring. Source diversity is based on distinct canonical upstream source IDs;
fork search results collapse to the upstream identity, and duplicate occurrences
increase recurrence without increasing source diversity.

`config/keyword-discovery.yml` configures normalized weights for source
diversity, heading strength, linked-project density, recurrence, specificity,
and novelty. The implementation normalizes configured weights to sum to one.
Short single-token and generic-token signals incur a capped noise penalty:

```text
score = clamp(weighted_signals - noise_penalty, 0, 1)
```

The saved score breakdown makes the signal values and penalty reviewable.
Qualification additionally requires the configured minimum independent source
and evidence counts. Terms are never inserted into category tables by mining.
`search.no_result_cooldown_days` controls requalification after a query returns
no results, while `search.keyword_cooldown_days` gates keywords moved to the
`cooldown` lifecycle state.

## Review lifecycle

Terms can be listed, inspected, approved, rejected, or given an explicit alias.
Approval records a timestamp and optional reason. It does not execute a
search. Qualified terms create bounded query jobs with next-run eligibility.
The CLI's `--min-confidence` option for `keywords mine` is a minimum score
filter for persisted candidates.

## Current limitations

- Alias creation is explicit; aliases are not inferred or automatically merged.
- Source diversity counts canonical upstream source repositories; fork search
  results are collapsed to the upstream identity during discovery.
- Scoring weights and noise caps are configurable; individual signal formulas
  are fixed in the implementation.
