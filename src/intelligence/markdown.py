"""Pure Markdown-to-entry parsing for Awesome source documents."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlparse

from markdown_it import MarkdownIt

from src.normalize.urls import repository_id_from_url

_RAW_GITHUB_URL = re.compile(
    r"https?://(?:www\.)?github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?"
)
_PARSER = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class ParsedDocument:
    source_id: str
    revision_id: str
    content_sha256: str
    path: str
    content: str


@dataclass
class ParseResult:
    entries: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    sections: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: dict[str, int] = field(default_factory=dict)


def _plain_text(children: list[Any] | None) -> str:
    if not children:
        return ""
    pieces: list[str] = []
    for token in children:
        if token.type in {"code_inline", "image"}:
            continue
        if token.type == "text":
            pieces.append(token.content)
        elif token.type in {"softbreak", "hardbreak"}:
            pieces.append(" ")
    return re.sub(r"\s+", " ", "".join(pieces)).strip()


def _links(children: list[Any] | None) -> list[tuple[str, str]]:
    if not children:
        return []
    found: list[tuple[str, str]] = []
    label_parts: list[str] | None = None
    destination = ""
    for token in children:
        if token.type == "link_open":
            label_parts = []
            destination = token.attrGet("href") or ""
        elif token.type == "link_close" and label_parts is not None:
            found.append(("".join(label_parts).strip(), destination))
            label_parts = None
            destination = ""
        elif label_parts is not None and token.type == "text":
            label_parts.append(token.content)
        elif label_parts is not None and token.type in {"softbreak", "hardbreak"}:
            label_parts.append(" ")
    return found


def _two_segment_id(parts: list[str]) -> str | None:
    if len(parts) != 2:
        return None
    owner, name = parts
    name = name.removesuffix(".git")
    if owner in {".", ".."} or name in {"", ".", ".."}:
        return None
    if not _SEGMENT.match(owner) or not _SEGMENT.match(name):
        return None
    return repository_id_from_url(f"https://github.com/{owner}/{name}")


def _resolve_relative_parts(
    path: str, source_id: str | None, document_path: str
) -> list[str]:
    """Resolve a relative link path against the document's repo path.

    The synthetic base is ``github.com/{owner}/{repo}/{document_path}``
    (branch segments excluded): ``.`` segments are dropped, ``..`` pops
    one segment, and escapes above the host root are clamped, matching
    RFC 3986 reference resolution. Path-absolute links resolve from the
    host root and need no source identity.
    """
    if path.startswith("/"):
        stack: list[str] = []
    else:
        if not source_id or not source_id.startswith("github:"):
            return []
        owner_repo = source_id[len("github:"):].split("/")
        if len(owner_repo) != 2 or not all(owner_repo):
            return []
        doc_path = (document_path or "").strip("/")
        doc_dir = doc_path.rsplit("/", 1)[0] if "/" in doc_path else ""
        stack = [*owner_repo, *[s for s in doc_dir.split("/") if s]]
    for raw_segment in path.split("/"):
        segment = unquote(raw_segment)
        if segment in {"", "."}:
            continue
        if segment == "..":
            if stack:
                stack.pop()
            continue
        stack.append(segment)
    return stack


def _repository_id(
    url: str, source_id: str | None = None, document_path: str = "README.md"
) -> str | None:
    parsed = urlparse(url)
    if parsed.hostname is not None:
        # Absolute or protocol-relative URL: only http(s) github.com (or a
        # scheme-less //github.com reference) can name a repository.
        if parsed.hostname not in {"github.com", "www.github.com"}:
            return None
        if parsed.scheme not in {"http", "https", ""}:
            return None
        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) != 2:
            return None
        if parsed.scheme:
            return repository_id_from_url(url)
        return _two_segment_id([unquote(part) for part in parts])
    if parsed.scheme or not parsed.path:
        # mailto:, javascript:, ftp:, anchor-only, and empty destinations
        # never name a repository.
        return None
    parts = _resolve_relative_parts(parsed.path, source_id, document_path)
    return _two_segment_id(parts)


def _strip_link_labels(text: str, labels: set[str]) -> str:
    description = text
    for label in sorted(labels, key=len, reverse=True):
        description = description.replace(label, "", 1)
    return description.strip(" \t-—–:|")


def _raw_urls(text: str, linked_destinations: set[str]) -> list[tuple[str, str]]:
    return [
        (match.group(0), match.group(0))
        for match in _RAW_GITHUB_URL.finditer(text)
        if match.group(0) not in linked_destinations
    ]


def parse_document(document: ParsedDocument) -> ParseResult:
    """Parse Markdown without performing I/O or following any links."""
    tokens = _PARSER.parse(document.content)
    result = ParseResult()
    heading_path: list[str] = []
    pending_heading_level: int | None = None
    current_list_item = False
    in_table_cell = False
    table_row: list[dict[str, Any]] | None = None
    occurrence = 0
    relative_occurrence = 0

    def add_entry(
        label: str,
        url: str,
        description: str,
        entries_heading_path: list[str],
        line_start: int | None,
        line_end: int | None,
        raw_text: str,
    ) -> None:
        nonlocal occurrence, relative_occurrence
        target_id = _repository_id(url, document.source_id, document.path)
        if not target_id:
            return
        occurrence += 1
        if not urlparse(url).scheme:
            relative_occurrence += 1
        canonical_url = f"https://github.com/{target_id[len('github:'):]}"
        entry_key = hashlib.sha256(
            "\0".join((
                document.revision_id, target_id,
                "/".join(entries_heading_path), str(line_start), str(line_end),
                label, str(occurrence),
            )).encode("utf-8")
        ).hexdigest()
        result.entries.append({
            "entry_key": entry_key,
            "entry_type": "repository",
            "canonical_target_id": target_id,
            "canonical_url": canonical_url,
            "anchor_text": label,
            "description": description or None,
            "heading_path": list(entries_heading_path),
            "line_start": line_start,
            "line_end": line_end,
            "raw_text": raw_text,
            "source_id": document.source_id,
            "revision_id": document.revision_id,
        })

    def add_evidence(
        evidence_type: str,
        text: str,
        line_start: int | None,
        line_end: int | None,
    ) -> None:
        if text:
            result.evidence.append({
                "evidence_type": evidence_type,
                "evidence_text": text,
                "heading_path": list(heading_path),
                "line_start": line_start,
                "line_end": line_end,
            })

    def emit_table_row(cells: list[dict[str, Any]]) -> None:
        non_link_texts = [
            cell["text"] for cell in cells if cell["text"] and not cell["urls"]
        ]
        for cell in cells:
            labels = {label for label, _ in cell["urls"] if label}
            raw_urls = _raw_urls(cell["text"], {url for _, url in cell["urls"]})
            candidate_urls = list(cell["urls"]) + raw_urls
            for label, _ in cell["urls"]:
                add_evidence("link_label", label, cell["line_start"], cell["line_end"])
            remainder = _strip_link_labels(cell["text"], labels)
            description = " ".join(
                part for part in [remainder, *non_link_texts] if part
            ).strip(" \t-—–:|")
            for label, url in candidate_urls:
                add_entry(
                    label,
                    url,
                    description,
                    cell["heading_path"],
                    cell["line_start"],
                    cell["line_end"],
                    cell["text"],
                )

    for token in tokens:
        if token.type == "heading_open":
            pending_heading_level = int(token.tag[1:])
            continue
        if token.type == "heading_close":
            pending_heading_level = None
            continue
        if token.type == "list_item_open":
            current_list_item = True
        elif token.type == "list_item_close":
            current_list_item = False
        if token.type == "tr_open":
            table_row = []
        elif token.type == "tr_close":
            if table_row is not None:
                emit_table_row(table_row)
            table_row = None
        if token.type in {"th_open", "td_open"}:
            in_table_cell = True
        elif token.type in {"th_close", "td_close"}:
            in_table_cell = False
        if token.type != "inline":
            continue

        children = token.children or []
        text = _plain_text(children)
        line_start = (token.map[0] + 1) if token.map else None
        line_end = token.map[1] if token.map else line_start

        if pending_heading_level is not None:
            level = pending_heading_level
            heading_path = heading_path[: level - 1] + [text]
            result.sections.append({
                "title": text,
                "level": level,
                "heading_path": list(heading_path),
                "line_start": line_start,
                "line_end": line_end,
            })
            add_evidence("heading", text, line_start, line_end)
            pending_heading_level = None

        token_evidence = "table_cell" if in_table_cell else (
            "list_context" if current_list_item else None
        )
        if token_evidence:
            add_evidence(token_evidence, text, line_start, line_end)

        urls = _links(children)
        if in_table_cell:
            if table_row is not None:
                table_row.append({
                    "text": text,
                    "urls": urls,
                    "heading_path": list(heading_path),
                    "line_start": line_start,
                    "line_end": line_end,
                })
            continue

        for label, _ in urls:
            add_evidence("link_label", label, line_start, line_end)

        labels = {label for label, _ in urls if label}
        description = _strip_link_labels(text, labels)
        if description and urls:
            add_evidence("description", description, line_start, line_end)

        candidate_urls = list(urls) + _raw_urls(text, {url for _, url in urls})
        for label, url in candidate_urls:
            entry_description = text
            if label and label != url:
                entry_description = entry_description.replace(label, "", 1)
            add_entry(
                label,
                url,
                entry_description.strip(" \t-—–:|"),
                heading_path,
                line_start,
                line_end,
                text,
            )

    result.diagnostics = {
        "entries": len(result.entries),
        "evidence": len(result.evidence),
        "sections": len(result.sections),
        "relative_entries": relative_occurrence,
    }
    return result
