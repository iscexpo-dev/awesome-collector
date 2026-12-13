# Markdown Parser

## Implementation

`src/intelligence/markdown.py` uses `markdown-it-py` in CommonMark mode with
tables and strikethrough enabled and raw HTML disabled. Parsing is a pure
function over Markdown text and document metadata; it makes no network, storage,
or filesystem calls.

The parser returns a `ParseResult` containing repository `entries`, keyword
`evidence`, heading `sections`, and simple count diagnostics. Fenced code is
emitted as code tokens, not inline text; inline code and image tokens are
excluded from extracted text. Bare `github.com/owner/repo` URLs are detected
in non-code inline text.

## Extracted data

- Heading sections retain title, level, heading path, and parser-provided
  one-based line bounds.
- Evidence is emitted for headings, link labels, descriptions, list context,
  and table cells, with heading path and line bounds.
- Repository links are accepted only for two-segment `github.com` repository
  URLs. Other hosts, relative links, and non-repository GitHub paths are not
  followed or emitted as repository entries.
- Entries retain canonical `github:owner/name`, canonical HTTPS URL, anchor,
  description, heading path, line bounds, raw inline text, source ID, and
  revision ID. Their stable key includes occurrence position, so repeated
  links remain separate provenance occurrences.
- Document path, commit/blob/content hashes, and source URL are available
  through the associated persisted source document/revision records.

Reference links are resolved by Markdown-It before token traversal. Table
support covers GFM-style pipe tables; this parser does not claim the complete
GFM extension set.

## Boundaries and limitations

- No arbitrary link is fetched, and relative links are not resolved.
- `line_start`/`line_end` use Markdown-It token maps; table-cell evidence uses
  the containing inline token's line map.
- The legacy `src.parser.markdown` API remains separate and unchanged for
  existing collection behavior; the new pipeline calls `parse_document`.
- Fixture coverage exercises headings, inline/reference links, tables, bare
  URLs, deeply nested lists with exact line boundaries, table-row descriptions,
  and fenced/inline code exclusion. See [`acceptance-criteria.md`](./acceptance-criteria.md).
