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
- Repository links are accepted only when they resolve to a two-segment
  `github.com` repository path. Absolute `github.com` URLs and
  scheme-less `//github.com/...` references are accepted directly.
  Relative links are resolved purely as strings against the synthetic
  base `github.com/{owner}/{repo}/{document_path}` (RFC 3986 dot-segment
  handling, percent-decoded per segment, escapes above the host root
  clamped): path-absolute `/owner/repo` links resolve from the host root,
  and `../` escapes from subdirectory list files (e.g.
  `../../../../other/project` in `docs/lists/ai.md`) resolve to the
  escaped repository. Resolution depends on document depth, so the same
  relative link can resolve differently in different paths. In-repo file
  links, same-page anchors, other hosts, non-http(s) schemes, backslash
  separators, and paths resolving to other than two segments are not
  emitted as repository entries. Nothing is fetched: resolution never
  performs I/O and never dereferences a link. Entries resolved this way
  are counted in `diagnostics["relative_entries"]`.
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

- No arbitrary link is fetched. Relative links are resolved only as
  strings against the document's repo-relative path (branch segments are
  not modelled), never followed.
- `line_start`/`line_end` use Markdown-It token maps; table-cell evidence uses
  the containing inline token's line map.
- The legacy `src.parser.markdown` API remains separate and unchanged for
  existing collection behavior; the new pipeline calls `parse_document`.
- Fixture coverage exercises headings, inline/reference links, tables, bare
  URLs, deeply nested lists with exact line boundaries, table-row descriptions,
  relative-link resolution by document depth, and fenced/inline code
  exclusion. See [`acceptance-criteria.md`](./acceptance-criteria.md).
