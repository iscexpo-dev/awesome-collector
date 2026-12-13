# Relative Links

Escaping links from a subdirectory list file (docs/lists/ai.md):

- [Other Project](../../../../other/project) — Resolves to other/project.
- [Self](../../../../example/awesome-ai) — Resolves back to this repository.
- [Encoded Dots](%2e%2e/%2e%2e/%2e%2e/%2e%2e/encoded/project) — Percent-encoded dot segments resolve the same way.

Site-absolute and protocol-relative links:

- [Site Absolute](/third/project) — Path-absolute repository link.
- [Protocol Relative](//github.com/fourth/project) — Scheme-less github.com link.

Reference-style relative link:

- [Reference Relative][ref-rel] — Resolves ref/project from docs/lists/.

[ref-rel]: ../../../../ref/project

| Project | Description |
| --- | --- |
| [Table Relative](../../../../table/project) | Table-cell relative link |

Links that must not become repository entries:

- [In Repo File](./docs/page.md) — Another file in this repository.
- [Sibling File](../other.md) — A file one directory up.
- [Anchor](#relative-links) — Same-page anchor.
- [External Host](https://example.com/a/b) — Non-GitHub host.
- [Wrong Depth](../../../../a/b/c) — Resolves to three segments.
- [Backslash](..\..\..\..\other\project) — Backslash separators are not URL segments.
- [Encoded Slash](..%2F..%2F..%2F..%2Fother%2Fproject) — An encoded slash stays one segment.

`[Inline Code](../../../../code/project)` must not become an entry.
