"""Awesome source discovery and bounded GitHub Markdown fetching."""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import os
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from src.intelligence.markdown import ParsedDocument, parse_document
from src.storage.sqlite import SqliteStore

#: Hard upper bound for parallel source scanning, regardless of the
#: configured ``max_concurrency`` value.
MAX_FETCH_CONCURRENCY = 16


@dataclass(frozen=True)
class SourceLimits:
    max_sources_per_run: int = 20
    max_files_per_source: int = 30
    max_file_bytes: int = 1_000_000
    max_total_bytes_per_source: int = 5_000_000
    max_total_bytes_per_run: int = 20_000_000
    max_cache_bytes: int = 100_000_000
    request_timeout_seconds: float = 30.0
    max_concurrency: int = 1
    min_confidence: float = 0.7
    max_search_pages: int = 1
    max_failure_count: int = 5
    rescan_interval_days: int = 7
    readme_validation_enabled: bool = True
    readme_min_score: float = 0.5
    readme_max_bytes: int = 1_000_000

    def __post_init__(self) -> None:
        for name in (
            "max_sources_per_run",
            "max_files_per_source",
            "max_file_bytes",
            "max_total_bytes_per_source",
            "max_total_bytes_per_run",
            "max_cache_bytes",
            "request_timeout_seconds",
            "max_concurrency",
            "max_search_pages",
            "max_failure_count",
            "readme_max_bytes",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.rescan_interval_days < 0:
            raise ValueError("rescan_interval_days cannot be negative")
        if not 0 <= self.min_confidence <= 1:
            raise ValueError("min_confidence must be between 0 and 1")
        if not 0 <= self.readme_min_score <= 1:
            raise ValueError("readme_min_score must be between 0 and 1")


def classify_source(repository: dict[str, Any]) -> tuple[float, list[str]]:
    """Score only source-specific metadata signals; linked projects are not sources."""
    name = str(repository.get("name") or "").casefold()
    description = str(repository.get("description") or "").casefold()
    topics = {str(topic).casefold() for topic in repository.get("topics") or []}
    evidence: list[str] = []
    confidence = 0.0
    if name.startswith("awesome") or "-awesome" in name:
        confidence += 0.65
        evidence.append("repository_name")
    if topics.intersection({"awesome", "awesome-list", "awesome-lists"}):
        confidence += 0.3
        evidence.append("awesome_topic")
    if re.search(r"\b(curated|awesome)\b.{0,30}\b(list|collection|resources?)\b", description):
        confidence += 0.25
        evidence.append("curated_description")
    if str(repository.get("language") or "").casefold() == "markdown":
        confidence += 0.1
        evidence.append("markdown_primary_language")
    return min(confidence, 1.0), evidence


@dataclass(frozen=True)
class ReadmeValidation:
    """Result of validating fetched README content as an Awesome list."""

    score: float
    evidence: tuple[str, ...]
    distinct_repository_links: int
    sections: int
    entries: int


def validate_readme(content: str, source_id: str | None = None) -> ReadmeValidation:
    """Score README content as a curated Awesome list. Pure; performs no I/O.

    Reuses the Markdown parser, so code fences/inline code never contribute
    links. Links to the candidate repository itself do not count.
    """
    parsed = parse_document(ParsedDocument(
        source_id=source_id or "github:unknown/readme-validation",
        revision_id="readme-validation",
        content_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        path="README.md",
        content=content,
    ))
    targets = {entry["canonical_target_id"] for entry in parsed.entries}
    if source_id:
        targets.discard(source_id)
    headings = [s for s in parsed.sections if s["level"] <= 3]
    title = str(headings[0]["title"]).casefold() if headings else ""
    heading_text = " ".join(str(s["title"]) for s in headings[:3]).casefold()
    intro = content[:4000]

    evidence: list[str] = []
    score = 0.0
    distinct = len(targets)
    if distinct >= 20:
        score += 0.35
        evidence.append("readme_many_repository_links")
    elif distinct >= 10:
        score += 0.28
        evidence.append("readme_many_repository_links")
    elif distinct >= 5:
        score += 0.18
        evidence.append("readme_repository_links")
    elif distinct >= 3:
        score += 0.10
        evidence.append("readme_repository_links")

    framing = f"{title} {heading_text}"
    if re.search(r"\b(awesome|curated)\b", title) and re.search(
        r"\b(list|collection|resources?|roundup)\b", f"{framing} {intro.casefold()}"
    ):
        score += 0.25
        evidence.append("readme_curated_title")
    elif re.search(
        r"\bcurated\b.{0,40}\b(list|collection|resources?|set of|roundup)\b",
        intro,
        re.IGNORECASE | re.DOTALL,
    ):
        score += 0.15
        evidence.append("readme_curated_intro")
    elif "awesome" in title:
        score += 0.08
        evidence.append("readme_awesome_title")

    if len(headings) >= 6:
        score += 0.20
        evidence.append("readme_many_sections")
    elif len(headings) >= 4:
        score += 0.14
        evidence.append("readme_sections")
    elif len(headings) >= 2:
        score += 0.07
        evidence.append("readme_sections")

    if len(parsed.entries) >= 3:
        described = sum(
            1 for entry in parsed.entries
            if len(str(entry.get("description") or "").strip()) >= 15
        )
        if described / len(parsed.entries) >= 0.5:
            score += 0.10
            evidence.append("readme_entry_descriptions")
        structured = sum(
            1 for item in parsed.evidence
            if item["evidence_type"] in {"list_context", "table_cell"}
        )
        if structured >= 5:
            score += 0.10
            evidence.append("readme_structured_entries")

    return ReadmeValidation(
        score=min(score, 1.0),
        evidence=tuple(evidence),
        distinct_repository_links=distinct,
        sections=len(headings),
        entries=len(parsed.entries),
    )


def _decode_readme_payload(payload: Any) -> bytes | None:
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload.encode("utf-8")
    if not isinstance(payload, dict):
        return None
    content = payload.get("content")
    if not isinstance(content, str) or not content:
        return None
    if str(payload.get("encoding") or "").casefold() == "base64":
        try:
            return base64.b64decode(re.sub(r"\s+", "", content), validate=True)
        except ValueError:
            return None
    return content.encode("utf-8")


def fetch_readme_validation(
    client: Any,
    owner: str,
    name: str,
    source_id: str | None = None,
    max_bytes: int = 1_000_000,
) -> ReadmeValidation | None:
    """Fetch a repository README via the GitHub API and validate it.

    Returns ``None`` when no usable README content is available (missing,
    oversized-decoding failure, or transport error); callers treat that as
    unavailable rather than as evidence against the candidate. Only the
    configured GitHub API client is used; no Markdown URL is dereferenced
    and ``download_url`` values are never followed here.
    """
    try:
        getter = getattr(client, "get_readme", None)
        if callable(getter):
            payload = getter(owner, name)
        else:
            payload = client.get(f"/repos/{owner}/{name}/readme")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None
    raw = _decode_readme_payload(payload)
    if not raw:
        return None
    if len(raw) > max_bytes:
        raw = raw[:max_bytes]
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        return None
    return validate_readme(text, source_id)


def apply_readme_validation(
    client: Any,
    source_id: str,
    confidence: float,
    evidence: list[str],
    limits: SourceLimits,
    cache: dict[str, tuple[bool, float, tuple[str, ...], str]] | None = None,
) -> tuple[bool, float, list[str], str]:
    """Combine metadata classification with README validation.

    Returns ``(accepted, combined_confidence, evidence, outcome)`` where
    outcome is ``validated``, ``rejected``, ``unavailable``, or
    ``disabled``. A fetched README scoring below
    ``limits.readme_min_score`` rejects the candidate; an unavailable
    README fails open on the metadata decision.
    """
    if not limits.readme_validation_enabled:
        return True, confidence, list(evidence), "disabled"
    if cache is not None and source_id in cache:
        accepted, final, cached_evidence, outcome = cache[source_id]
        return accepted, final, list(cached_evidence), outcome
    owner, name = source_id[len("github:"):].split("/", 1)
    validation = fetch_readme_validation(
        client, owner, name, source_id, limits.readme_max_bytes
    )
    if validation is None:
        result = (True, confidence, [*evidence, "readme_unavailable"], "unavailable")
    elif validation.score >= limits.readme_min_score:
        combined = round(min(1.0, 0.4 * confidence + 0.6 * validation.score), 4)
        result = (
            True,
            combined,
            [*evidence, "readme_validated", *validation.evidence],
            "validated",
        )
    else:
        result = (
            False,
            confidence,
            [*evidence, "readme_rejected", *validation.evidence],
            "rejected",
        )
    if cache is not None:
        cache[source_id] = (
            result[0], result[1], tuple(result[2]), result[3],
        )
    return result[0], result[1], list(result[2]), result[3]


def canonical_source_identity(repository: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Return a fork-collapsed identity and the metadata that best describes it."""
    if repository.get("fork"):
        parent = repository.get("parent") or {}
        parent_full_name = str(parent.get("full_name") or "")
        if "/" in parent_full_name:
            owner, name = parent_full_name.split("/", 1)
            if owner and name:
                metadata = {**repository, **parent}
                metadata["owner"] = {"login": owner}
                metadata["name"] = name
                metadata["fork"] = False
                metadata.setdefault("default_branch", parent.get("default_branch"))
                return f"github:{owner.lower()}/{name.lower()}", metadata
    owner_data = repository.get("owner") or {}
    owner = owner_data.get("login") or str(repository.get("full_name", "")).split("/", 1)[0]
    name = repository.get("name") or ""
    if not owner or not name:
        return None
    return f"github:{owner.lower()}/{name.lower()}", repository


class AwesomeSourceDiscoverer:
    def __init__(self, client: Any, store: SqliteStore, limits: SourceLimits | None = None):
        self.client = client
        self.store = store
        self.limits = limits or SourceLimits()
        self.readme_validation_stats: dict[str, int] = {
            "readme_validated": 0,
            "readme_rejected": 0,
            "readme_unavailable": 0,
        }

    def discover(
        self,
        run_id: str,
        seeds: list[str],
        search_queries: list[str],
        topics: list[str],
        method: str = "all",
    ) -> list[dict[str, Any]]:
        candidates: dict[str, dict[str, Any]] = {}
        self.readme_validation_stats = {
            "readme_validated": 0,
            "readme_rejected": 0,
            "readme_unavailable": 0,
        }
        validation_cache: dict[str, tuple[bool, float, tuple[str, ...], str]] = {}
        validated_ids: set[str] = set()
        methods = {"seed", "search", "topic"} if method == "all" else {method}
        if "seed" in methods:
            for source_id in seeds[: self.limits.max_sources_per_run]:
                if not source_id.startswith("github:") or source_id.count("/") != 1:
                    raise ValueError(f"Invalid Awesome source seed: {source_id}")
                owner, name = source_id[len("github:"):].split("/", 1)
                repo = self.client.get_repository(owner, name)
                candidates[source_id] = {
                    "repository": repo,
                    "method": "seed",
                    "query": source_id,
                    "confidence": 1.0,
                    "evidence": ["configured_seed"],
                    "is_seed": True,
                }

        if "search" in methods or "topic" in methods:
            queries = [(q, "topic" if q.startswith("topic:") else "search")
                       for q in search_queries]
            queries.extend((f"topic:{topic}", "topic") for topic in topics)
            for query, source_method in queries:
                if source_method not in methods:
                    continue
                for repo in self._search_pages(query):
                    identity = canonical_source_identity(repo)
                    if identity is None:
                        continue
                    source_id, metadata = identity
                    confidence, evidence = classify_source(metadata)
                    if confidence < self.limits.min_confidence:
                        continue
                    # Configured seeds bypass this gate; search/topic
                    # candidates must also look like a curated list in
                    # their README, not just in repository metadata.
                    accepted, confidence, evidence, outcome = (
                        apply_readme_validation(
                            self.client,
                            source_id,
                            confidence,
                            evidence,
                            self.limits,
                            validation_cache,
                        )
                    )
                    if source_id not in validated_ids:
                        validated_ids.add(source_id)
                        outcome_key = f"readme_{outcome}"
                        if outcome_key in self.readme_validation_stats:
                            self.readme_validation_stats[outcome_key] += 1
                    if not accepted:
                        continue
                    candidate = candidates.setdefault(source_id, {
                        "repository": metadata,
                        "method": source_method,
                        "query": query,
                        "confidence": confidence,
                        "evidence": evidence,
                        "is_seed": False,
                    })
                    if confidence > candidate["confidence"]:
                        candidate.update(
                            method=source_method, query=query,
                            confidence=confidence, evidence=evidence,
                        )

        output = []
        for source_id, item in sorted(candidates.items()):
            repo = item["repository"]
            branch = repo.get("default_branch")
            self.store.register_awesome_source(
                source_id=source_id,
                discovery_method=item["method"],
                discovery_query=item["query"],
                confidence=item["confidence"],
                evidence=item["evidence"],
                run_id=run_id,
                default_branch=branch,
                is_seed=item["is_seed"],
                status="discovered",
            )
            output.append({"id": source_id, **item})
            if len(output) >= self.limits.max_sources_per_run:
                break
        return output

    def _search_pages(self, query: str) -> list[dict[str, Any]]:
        """Return at most one bounded page window for a search query."""
        page_size = min(self.limits.max_sources_per_run, 100)
        items: list[dict[str, Any]] = []
        for page in range(1, self.limits.max_search_pages + 1):
            data = self.client.search_repositories(
                query, per_page=page_size, page=page
            )
            page_items = data.get("items", [])
            if not isinstance(page_items, list):
                raise TypeError(f"GitHub search returned invalid items for {query}")
            items.extend(
                item for item in page_items if isinstance(item, dict)
            )
            if len(page_items) < page_size:
                break
        return items


class MarkdownFetcher:
    """Fetches only GitHub API content; Markdown links are never dereferenced."""

    def __init__(
        self,
        client: Any,
        store: SqliteStore,
        cache_root: str = "data/cache/markdown",
        limits: SourceLimits | None = None,
        include_paths: list[str] | None = None,
    ):
        self.client = client
        self.store = store
        self.cache_root = Path(cache_root)
        self.limits = limits or SourceLimits()
        if hasattr(client, "set_timeout"):
            client.set_timeout(self.limits.request_timeout_seconds)
        self.include_paths = include_paths or [
            "README*.md", "docs/*.md", "lists/*.md"
        ]
        # Serializes cache writes/eviction when scan_many() runs source
        # scans concurrently; network fetching stays parallel.
        self._cache_lock = threading.Lock()

    def scan(
        self,
        source: dict[str, Any],
        run_id: str,
        force: bool = False,
        remaining_total_bytes: int | None = None,
    ) -> dict[str, Any]:
        source_id = source["id"]
        owner, name = source_id[len("github:"):].split("/", 1)
        scan_id = self.store.start_source_scan(source_id, run_id)
        seen = changed = unchanged = bytes_fetched = failures = 0
        errors: list[str] = []
        budget_exhausted = False
        total_limit = self.limits.max_total_bytes_per_source
        if remaining_total_bytes is not None:
            total_limit = min(total_limit, max(0, remaining_total_bytes))
        try:
            metadata = self.client.get_repository(owner, name)
            branch = metadata.get("default_branch") or source.get("default_branch")
            if not branch:
                raise ValueError(f"GitHub repository has no default branch: {source_id}")
            tree = self.client.get(
                f"/repos/{owner}/{name}/git/trees/{quote(branch, safe='')}",
                params={"recursive": "1"},
            )
            commit = self.client.get(
                f"/repos/{owner}/{name}/commits/{quote(branch, safe='')}"
            )
            commit_sha = str(commit.get("sha") or "")
            if commit_sha:
                self.store.update_source_revision(source_id, branch, commit_sha)
            tree_nodes = tree.get("tree", [])
            if tree.get("truncated"):
                tree_nodes = self._fallback_paths(owner, name, branch)
            blobs = [
                node for node in tree_nodes
                if node.get("type") == "blob" and self._eligible_path(node.get("path", ""))
            ]
            blobs.sort(key=lambda item: (item["path"].casefold() != "readme.md", item["path"]))
            if len(blobs) > self.limits.max_files_per_source:
                budget_exhausted = True
                blobs = blobs[: self.limits.max_files_per_source]

            for blob in blobs:
                path = blob["path"]
                size = int(blob.get("size") or 0)
                seen += 1
                if size > self.limits.max_file_bytes:
                    failures += 1
                    errors.append(f"{path}: exceeds the per-file byte limit")
                    continue
                if bytes_fetched + size > total_limit:
                    budget_exhausted = True
                    break
                blob_sha = blob.get("sha")
                if (
                    not force
                    and blob_sha
                    and self.store.get_current_blob_sha(source_id, path) == blob_sha
                ):
                    unchanged += 1
                    continue
                try:
                    encoded_path = quote(path, safe="/")
                    previous = self.store.get_current_revision_metadata(source_id, path)
                    headers: dict[str, str] = {}
                    if not force and previous and previous.get("etag"):
                        headers["If-None-Match"] = previous["etag"]
                    if not force and previous and previous.get("last_modified"):
                        headers["If-Modified-Since"] = previous["last_modified"]
                    if hasattr(self.client, "get_with_metadata"):
                        payload, response_metadata = self.client.get_with_metadata(
                            f"/repos/{owner}/{name}/contents/{encoded_path}",
                            params={"ref": branch},
                            headers=headers,
                        )
                        if response_metadata.get("status_code") == 304:
                            self.store.mark_document_checked(source_id, path)
                            unchanged += 1
                            continue
                    else:
                        payload = self.client.get(
                            f"/repos/{owner}/{name}/contents/{encoded_path}",
                            params={"ref": branch},
                        )
                        response_metadata = {}
                    if not payload:
                        raise ValueError(f"GitHub returned no content for {source_id}/{path}")
                    encoded_content = re.sub(r"\s+", "", payload.get("content", ""))
                    content = base64.b64decode(encoded_content, validate=True)
                    if len(content) > self.limits.max_file_bytes:
                        failures += 1
                        errors.append(f"{path}: response exceeds the per-file byte limit")
                        continue
                    if bytes_fetched + len(content) > total_limit:
                        budget_exhausted = True
                        break
                    content_hash = hashlib.sha256(content).hexdigest()
                    cache_path = self._cache_body(content_hash, content)
                    _, did_change = self.store.save_document_revision(
                        source_id=source_id,
                        path=path,
                        content_sha256=content_hash,
                        content_path=str(cache_path),
                        byte_count=len(content),
                        commit_sha=commit_sha or None,
                        blob_sha=blob_sha,
                        etag=response_metadata.get("etag"),
                        last_modified=response_metadata.get("last_modified"),
                        document_kind="readme" if path.casefold().startswith("readme.") else "markdown",
                        canonical_url=(
                            f"https://github.com/{owner}/{name}/blob/"
                            f"{quote(branch, safe='')}/{quote(path, safe='/')}"
                        ),
                    )
                    changed += int(did_change)
                    unchanged += int(not did_change)
                    bytes_fetched += len(content)
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    failures += 1
                    errors.append(f"{path}: {str(exc)[:200]}")
            status = "partial" if failures else "succeeded"
            self.store.finish_source_scan(
                scan_id, status, seen, changed, unchanged, bytes_fetched,
                f"{failures} document(s) could not be fetched" if failures else None,
                max_failures=self.limits.max_failure_count,
                rescan_interval_days=self.limits.rescan_interval_days,
            )
            return {
                "source_id": source_id,
                "scan_id": scan_id,
                "files_seen": seen,
                "files_changed": changed,
                "files_unchanged": unchanged,
                "bytes_fetched": bytes_fetched,
                "failures": failures,
                "errors": errors,
                "budget_exhausted": budget_exhausted,
                "status": status,
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            self.store.finish_source_scan(
                scan_id, "failed", seen, changed, unchanged, bytes_fetched, str(exc),
                max_failures=self.limits.max_failure_count,
                rescan_interval_days=self.limits.rescan_interval_days,
            )
            return {
                "source_id": source_id,
                "scan_id": scan_id,
                "files_seen": seen,
                "files_changed": changed,
                "files_unchanged": unchanged,
                "bytes_fetched": bytes_fetched,
                "failures": failures + 1,
                "status": "failed",
                "errors": [str(exc)[:300]],
                "budget_exhausted": budget_exhausted,
                "error": str(exc)[:300],
            }

    def scan_many(
        self,
        sources: list[dict[str, Any]],
        run_id: str,
        *,
        force: bool = False,
        remaining_total_bytes: int | None = None,
        on_report: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Scan sources with bounded concurrency, preserving input order.

        Effective workers are ``min(max_concurrency, MAX_FETCH_CONCURRENCY,
        len(sources))``. With one worker this is exactly the legacy serial
        loop. In parallel mode each scan reserves a byte grant
        (per-source cap bounded by the remaining run budget) and refunds
        the unused portion when it finishes, so the run-wide byte budget
        is never exceeded by concurrent scans; unused budget becomes
        available to scans that start later. ``on_report`` is invoked from
        the calling thread as each scan completes (used by the pipeline
        to checkpoint progress); reports are returned in input order. If
        a scan or the callback raises, not-yet-started scans are
        cancelled and the exception propagates.
        """
        pending = list(sources)
        if not pending:
            return []
        workers = max(
            1,
            min(
                self.limits.max_concurrency,
                MAX_FETCH_CONCURRENCY,
                len(pending),
            ),
        )
        if workers == 1:
            reports: list[dict[str, Any]] = []
            remaining = remaining_total_bytes
            for source in pending:
                report = self.scan(
                    source,
                    run_id,
                    force=force,
                    remaining_total_bytes=remaining,
                )
                if remaining is not None:
                    remaining -= report["bytes_fetched"]
                reports.append(report)
                if on_report is not None:
                    on_report(source, report)
            return reports

        budget_lock = threading.Lock()
        remaining_value = remaining_total_bytes

        def allocate() -> int:
            nonlocal remaining_value
            with budget_lock:
                if remaining_value is None:
                    return self.limits.max_total_bytes_per_source
                grant = min(
                    self.limits.max_total_bytes_per_source,
                    max(0, remaining_value),
                )
                remaining_value -= grant
                return grant

        def refund(grant: int, actual: int) -> None:
            nonlocal remaining_value
            if remaining_value is None:
                return
            with budget_lock:
                remaining_value += max(0, grant - actual)

        def scan_one(source: dict[str, Any]) -> dict[str, Any]:
            grant = allocate()
            try:
                report = self.scan(
                    source,
                    run_id,
                    force=force,
                    remaining_total_bytes=grant,
                )
            except BaseException:
                refund(grant, 0)
                raise
            refund(grant, int(report["bytes_fetched"]))
            return report

        executor = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="awesome-fetch"
        )
        futures: dict[Any, tuple[int, dict[str, Any]]] = {}
        try:
            for index, source in enumerate(pending):
                futures[executor.submit(scan_one, source)] = (index, source)
            ordered: list[dict[str, Any] | None] = [None] * len(pending)
            for future in as_completed(futures):
                index, source = futures[future]
                report = future.result()
                ordered[index] = report
                if on_report is not None:
                    on_report(source, report)
            return [report for report in ordered if report is not None]
        except BaseException:
            for future in futures:
                future.cancel()
            raise
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

    def _eligible_path(self, path: str) -> bool:
        normalized = path.replace("\\", "/").casefold()
        parts = normalized.split("/")
        if any(part in {"vendor", "node_modules", "dist", "build", ".github", "changelog"}
               for part in parts):
            return False
        return normalized.endswith((".md", ".mdx")) and any(
            fnmatch.fnmatchcase(normalized, pattern.casefold())
            for pattern in self.include_paths
        )

    def _fallback_paths(self, owner: str, name: str, branch: str) -> list[dict[str, Any]]:
        directories = [""]
        found: list[dict[str, Any]] = []
        requests = 0
        while directories and requests < 16 and len(found) < self.limits.max_files_per_source:
            directory = directories.pop(0)
            suffix = f"/{quote(directory, safe='/')}" if directory else ""
            listing = self.client.get(
                f"/repos/{owner}/{name}/contents{suffix}",
                params={"ref": branch},
            )
            requests += 1
            if not isinstance(listing, list):
                continue
            for item in listing:
                path = item.get("path", "")
                if item.get("type") == "dir":
                    if path.casefold() in {"docs", "lists"} or path.casefold().startswith(
                        ("docs/", "lists/")
                    ):
                        directories.append(path)
                elif item.get("type") == "file" and self._eligible_path(path):
                    found.append({
                        "path": path,
                        "sha": item.get("sha"),
                        "size": item.get("size", 0),
                        "type": "blob",
                    })
                    if len(found) >= self.limits.max_files_per_source:
                        break
        return found

    def _cache_body(self, content_hash: str, content: bytes) -> Path:
        with self._cache_lock:
            return self._cache_body_locked(content_hash, content)

    def _cache_body_locked(self, content_hash: str, content: bytes) -> Path:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        target = self.cache_root / f"{content_hash}.md"
        if not target.exists():
            for temporary in self.cache_root.glob("*.tmp"):
                temporary.unlink()
            cache_files = list(self.cache_root.glob("*.md"))
            used = sum(path.stat().st_size for path in cache_files)
            current = {
                Path(path).resolve() for path in self.store.get_current_cache_paths()
            }
            removable = sorted(
                (path for path in cache_files if path.resolve() not in current),
                key=lambda path: path.stat().st_mtime,
            )
            for path in removable:
                if used + len(content) <= self.limits.max_cache_bytes:
                    break
                used -= path.stat().st_size
                path.unlink()
            if used + len(content) > self.limits.max_cache_bytes:
                raise ValueError("Markdown cache byte budget is exhausted")
            temporary = target.with_suffix(".tmp")
            temporary.write_bytes(content)
            os.replace(temporary, target)
        return target
