# Fixture contract

- `awesome_lists/README-complex.md` covers headings, nested heading paths, inline links, duplicate links, GFM tables, reference links, bare GitHub URLs, fenced code, inline code, and generic anchor labels.
- `github/search-awesome.json` covers two likely Awesome sources and one ordinary AI service false positive.
- `github/tree.json` covers allowed Markdown paths, a non-Markdown file, an excluded vendor path, and a non-`main` default branch case.
- `expected/parsed-document.json` defines expected repository identities and key parser behavior.
- `expected/keyword-evidence.json` defines representative keyword and noise expectations.

Tests must read these fixtures locally and mock network/API clients. They must not call GitHub.
