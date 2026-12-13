"""Recoverable run orchestration for the Awesome intelligence pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from src.config import load_categories, load_config
from src.intelligence.keywords import extract_candidates, read_stopwords
from src.intelligence.markdown import ParsedDocument, parse_document
from src.intelligence.sources import (
    AwesomeSourceDiscoverer,
    MarkdownFetcher,
    SourceLimits,
    canonical_source_identity,
    classify_source,
)
from src.normalize.repository import create_repository_from_api, normalize_repository
from src.storage.sqlite import SqliteStore


class AwesomeIntelligencePipeline:
    def __init__(
        self,
        store: SqliteStore,
        client: Any,
        config_dir: str = "config",
        data_dir: str = "data",
    ):
        self.store = store
        self.client = client
        self.config_dir = config_dir
        self.data_dir = data_dir

    def run(
        self, trigger: str = "manual", dry_run: bool = False, resume: bool = False
    ) -> dict[str, Any]:
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "command": "sync",
                "summary": {
                    "sources_discovered": 0,
                    "sources_scanned": 0,
                    "documents_unchanged": 0,
                    "documents_changed": 0,
                    "entries": 0,
                    "repositories_enriched": 0,
                    "repositories_scored": 0,
                    "keyword_candidates": 0,
                    "queued_jobs": 0,
                    "processed_jobs": 0,
                    "api_calls": 0,
                    "retry_count": 0,
                    "job_retries": 0,
                    "rate_limit_remaining": None,
                    "budget_exhausted_sources": 0,
                    "budget_exhausted_jobs": 0,
                    "failures": 0,
                },
                "warnings": ["Dry run does not persist state or execute searches."],
            }

        source_cfg = load_config(self.config_dir, "source-discovery").get(
            "source_discovery", {}
        )
        keyword_cfg = load_config(self.config_dir, "keyword-discovery").get(
            "keyword_discovery", {}
        )
        source_limits = SourceLimits(**source_cfg.get("limits", {}))
        run = self.store.get_resumable_discovery_run() if resume else None
        resumed = run is not None
        if run is None:
            run = self.store.create_discovery_run(trigger)
        run_id = run["id"]
        run_number = run["run_number"]
        request_count = getattr(self.client, "request_count", None)
        retry_count = getattr(self.client, "retry_count", None)
        stats: dict[str, Any] = {
            "sources_discovered": 0,
            "sources_scanned": 0,
            "documents_changed": 0,
            "documents_unchanged": 0,
            "entries": 0,
            "repositories_enriched": 0,
            "repositories_scored": 0,
            "keyword_candidates": 0,
            "queued_jobs": 0,
            "processed_jobs": 0,
            "api_calls": 0,
            "retry_count": 0,
            "job_retries": 0,
            "rate_limit_remaining": getattr(
                self.client, "last_rate_limit_remaining", None
            ),
            "budget_exhausted_sources": 0,
            "budget_exhausted_jobs": 0,
            "failures": 0,
        }
        try:
            keyword_enabled = bool(keyword_cfg.get("enabled", True))
            eligible_jobs = (
                self.store.snapshot_eligible_keyword_jobs(
                    run_number,
                    int(keyword_cfg.get("search", {}).get("max_jobs_per_run", 100)),
                )
                if keyword_enabled
                else []
            )
            self._execute_jobs(eligible_jobs, run_id, stats)

            sources = []
            if source_cfg.get("enabled", True):
                discoverer = AwesomeSourceDiscoverer(
                    self.client, self.store, source_limits
                )
                sources = discoverer.discover(
                    run_id=run_id,
                    seeds=list(source_cfg.get("seeds", [])),
                    search_queries=list(source_cfg.get("search_queries", [])),
                    topics=list(source_cfg.get("topics", [])),
                )
            stats["sources_discovered"] = len(sources)
            source_ids = {source["id"] for source in sources}
            scan_limit = source_limits.max_sources_per_run
            queued_sources = (
                self.store.get_due_awesome_sources(limit=scan_limit)
                if source_cfg.get("enabled", True)
                else []
            )
            for queued_source in queued_sources:
                if queued_source["id"] in source_ids:
                    continue
                if len(sources) >= scan_limit:
                    break
                sources.append(queued_source)
                source_ids.add(queued_source["id"])

            fetcher = MarkdownFetcher(
                self.client,
                self.store,
                cache_root=f"{self.data_dir}/cache/markdown",
                limits=source_limits,
                include_paths=list(source_cfg.get("markdown_paths", [])) or None,
            )
            remaining_total_bytes = source_limits.max_total_bytes_per_run
            for source in sources:
                report = fetcher.scan(
                    source, run_id, remaining_total_bytes=remaining_total_bytes
                )
                remaining_total_bytes -= report["bytes_fetched"]
                stats["sources_scanned"] += 1
                stats["documents_changed"] += report["files_changed"]
                stats["documents_unchanged"] += report["files_unchanged"]
                stats["failures"] += report["failures"]
                stats["budget_exhausted_sources"] += int(
                    report.get("budget_exhausted", False)
                )
                stats.setdefault("errors", []).extend(report.get("errors", []))
                if report["status"] == "failed":
                    continue

            parsed_evidence = self._parse_pending(run_id, stats)
            if keyword_enabled:
                self._queue_qualified_keywords(
                    parsed_evidence,
                    run_id,
                    run_number,
                    keyword_cfg,
                    stats,
                )
            if request_count is not None:
                stats["api_calls"] = self.client.request_count - request_count
            if retry_count is not None:
                stats["retry_count"] = self.client.retry_count - retry_count
            stats["rate_limit_remaining"] = getattr(
                self.client, "last_rate_limit_remaining", None
            )
            status = "partial" if stats["failures"] else "succeeded"
            self.store.finish_discovery_run(run_id, status, stats)
            return {
                "ok": status != "failed",
                "command": "sync",
                "run_id": run_id,
                "run_number": run_number,
                "resumed": resumed,
                "summary": stats,
                "warnings": [],
            }
        except Exception as exc:
            stats["failures"] += 1
            if request_count is not None:
                stats["api_calls"] = self.client.request_count - request_count
            if retry_count is not None:
                stats["retry_count"] = self.client.retry_count - retry_count
            stats["rate_limit_remaining"] = getattr(
                self.client, "last_rate_limit_remaining", None
            )
            self.store.finish_discovery_run(run_id, "failed", stats, str(exc))
            raise

    def _execute_jobs(
        self, jobs: list[dict[str, Any]], run_id: str, stats: dict[str, Any]
    ) -> None:
        for job in jobs:
            if not self.store.start_keyword_job(job["id"]):
                continue
            try:
                response = self.client.search_repositories(
                    job["query_text"],
                    per_page=int(load_config(
                        self.config_dir, "keyword-discovery"
                    ).get("keyword_discovery", {}).get("search", {}).get(
                        "max_results_per_query", 30
                    )),
                )
            except (httpx.HTTPError, ValueError) as exc:
                self.store.retry_keyword_job(job, str(exc))
                stats["failures"] += 1
                stats["job_retries"] += 1
                stats.setdefault("errors", []).append(
                    f"Keyword search {job['id']}: {str(exc)[:300]}"
                )
                continue

            results = []
            seen: set[str] = set()
            items = response.get("items", [])
            if not isinstance(items, list):
                raise TypeError(f"GitHub search returned invalid items for job {job['id']}")
            for item in items:
                if not isinstance(item, dict):
                    continue
                identity = canonical_source_identity(item)
                if identity is None:
                    continue
                repo_id, metadata = identity
                if repo_id in seen:
                    continue
                seen.add(repo_id)
                confidence, evidence = classify_source(metadata)
                result_kind = (
                    "awesome_source_candidate"
                    if confidence >= 0.7
                    else "repository_candidate"
                )
                results.append({
                    "canonical_id": repo_id,
                    "url": metadata.get("html_url")
                    or f"https://github.com/{repo_id[len('github:'):]}",
                    "title": metadata.get("full_name")
                    or repo_id[len("github:"):],
                    "description": metadata.get("description"),
                    "confidence": confidence,
                    "result_kind": result_kind,
                    "source_id": job.get("origin_source_id"),
                    "result": metadata,
                })
                if result_kind == "awesome_source_candidate":
                    self.store.register_awesome_source(
                        source_id=repo_id,
                        discovery_method="keyword",
                        discovery_query=job["query_text"],
                        confidence=confidence,
                        evidence=evidence,
                        run_id=run_id,
                        default_branch=metadata.get("default_branch"),
                        status="queued",
                    )
            self.store.finish_keyword_job(job["id"], run_id, results)
            stats["processed_jobs"] += 1

    def _parse_pending(
        self,
        run_id: str,
        stats: dict[str, Any],
        source_id: str | None = None,
        revision_id: str | None = None,
        limit: int = 500,
        include_parsed: bool = False,
        mine_keywords: bool = True,
        min_score: float = 0.0,
    ) -> list[dict[str, Any]]:
        evidence_items: list[dict[str, Any]] = []
        rows = self.store.get_unparsed_revisions(
            limit=limit, include_parsed=include_parsed
        )
        if source_id:
            rows = [row for row in rows if row["source_id"] == source_id]
        if revision_id:
            rows = [row for row in rows if row["revision_id"] == revision_id]
        for row in rows:
            try:
                body = Path(row["content_path"]).read_bytes()
                if len(body) > 5_000_000:
                    raise ValueError("Cached Markdown exceeds parser size limit")
                document = ParsedDocument(
                    source_id=row["source_id"],
                    revision_id=row["revision_id"],
                    content_sha256=row["content_sha256"],
                    path=row["path"],
                    content=body.decode("utf-8", errors="replace"),
                )
                parsed = parse_document(document)
            except (OSError, UnicodeError, ValueError) as exc:
                self.store.mark_revision_parsed(row["revision_id"], "failed")
                stats["failures"] += 1
                stats.setdefault("errors", []).append(
                    f"{row['source_id']}/{row['path']}: {str(exc)[:300]}"
                )
                continue

            entries = []
            for entry in parsed.entries:
                entry["discovery_run_id"] = run_id
                entries.append(entry)
            stats["entries"] += self.store.save_source_entries(entries)
            self._persist_repository_entries(parsed.entries, run_id, stats)
            for item in parsed.evidence:
                item.update(
                    source_id=row["source_id"],
                    revision_id=row["revision_id"],
                )
                evidence_items.append(item)
            self.store.mark_revision_parsed(row["revision_id"])

        if not mine_keywords:
            return []

        output: list[dict[str, Any]] = []
        cfg = load_config(self.config_dir, "keyword-discovery").get(
            "keyword_discovery", {}
        )
        stop_path = cfg.get("stopwords_file", "config/keyword-stopwords.txt")
        stopwords = read_stopwords(stop_path)
        min_tokens = int(cfg.get("min_tokens", 1))
        max_tokens = int(cfg.get("max_tokens", 4))
        scoring = cfg.get("scoring", {})
        existing = {
            item["normalized_term"]
            for item in self.store.list_keyword_terms(limit=100_000)
        }
        for candidate in extract_candidates(
            evidence_items,
            stopwords,
            max_tokens,
            existing,
            min_tokens=min_tokens,
            weights=scoring.get("weights"),
            max_noise_penalty=float(scoring.get("noise_penalty_max", 0.25)),
        ):
            if candidate.score < min_score:
                continue
            stats["keyword_candidates"] += 1
            for evidence in candidate.evidence:
                self.store.save_keyword_evidence(
                    candidate.normalized_term,
                    candidate.display_term,
                    evidence,
                    run_id,
                    candidate.score,
                    candidate.score_breakdown,
                )
            output.append({
                "term": candidate.normalized_term,
                "score": candidate.score,
            })
        return output

    def _persist_repository_entries(
        self, entries: list[dict[str, Any]], run_id: str, stats: dict[str, Any]
    ) -> None:
        from src.storage.json_store import JsonStore, utc_now_iso

        sources_for_repo: dict[str, list[dict[str, str]]] = {}
        for entry in entries:
            repo_id = entry["canonical_target_id"]
            sources_for_repo.setdefault(repo_id, []).append({
                "repository": entry["source_id"],
                "section": " / ".join(entry.get("heading_path", [])),
            })

        taxonomy = load_categories(self.config_dir)
        json_store = JsonStore(self.data_dir)
        for repo_id, provenance in sources_for_repo.items():
            if self.store.get_repository(repo_id) is None and self.client is not None:
                owner, name = repo_id[len("github:"):].split("/", 1)
                try:
                    data = self.client.get_repository(owner, name)
                except (httpx.HTTPError, ValueError) as exc:
                    stats["failures"] += 1
                    stats.setdefault("errors", []).append(
                        f"Repository enrichment {repo_id}: {str(exc)[:300]}"
                    )
                    data = None
                if data:
                    repo = normalize_repository(
                        create_repository_from_api(data, utc_now_iso())
                    )
                    repo.sources = provenance
                    from src.parser.categories import category_parents, classify_repository

                    categories = classify_repository(repo, taxonomy)
                    repo.awesome = {
                        "is_awesome_list": False,
                        "categories": categories,
                    }
                    if categories:
                        self.store.save_categories(
                            repo.id, categories, category_parents(categories, taxonomy)
                        )
                    from src.scoring import ScoringEngine

                    scorer = ScoringEngine()
                    repo.score = scorer.score_repository(repo)
                    repo.health = scorer.classify_health(repo)
                    stats["repositories_enriched"] = (
                        stats.get("repositories_enriched", 0) + 1
                    )
                    stats["repositories_scored"] = (
                        stats.get("repositories_scored", 0) + 1
                    )
                    self.store.save_repository(repo)
                    json_store.save_repository(repo)
                    confidence, evidence = classify_source(data)
                    if confidence >= 0.7:
                        self.store.register_awesome_source(
                            source_id=repo_id,
                            discovery_method="recursive",
                            discovery_query=run_id,
                            confidence=confidence,
                            evidence=evidence,
                            run_id=run_id,
                            default_branch=data.get("default_branch"),
                            status="queued",
                        )
            self.store.save_sources(repo_id, provenance)

    def _queue_qualified_keywords(
        self,
        candidates: list[dict[str, Any]],
        run_id: str,
        run_number: int,
        config: dict[str, Any],
        stats: dict[str, Any],
    ) -> None:
        qualification = config.get("qualification", {})
        eligible = self.store.get_qualifying_keywords(
            min_sources=int(qualification.get("min_independent_sources", 2)),
            min_evidence=int(qualification.get("min_evidence_count", 3)),
            limit=100,
            cooldown_days=int(
                config.get("search", {}).get("no_result_cooldown_days", 14)
            ),
            keyword_cooldown_days=int(
                config.get("search", {}).get("keyword_cooldown_days", 0)
            ),
        )
        candidate_terms = {
            str(candidate.get("term") or candidate.get("normalized_term") or "")
            for candidate in candidates
        }
        qualified = [
            keyword for keyword in eligible
            if keyword["normalized_term"] in candidate_terms
        ]
        search_cfg = config.get("search", {})
        templates = list(search_cfg.get("templates", []))
        per_keyword = int(search_cfg.get("max_queries_per_keyword", 3))
        max_jobs = int(search_cfg.get("max_jobs_per_run", 100))
        queued = 0
        for keyword in qualified:
            for template in templates[:per_keyword]:
                if queued >= max_jobs:
                    stats["budget_exhausted_jobs"] = 1
                    break
                query = template.format(keyword=keyword["display_term"])
                created = self.store.queue_keyword_job(
                    keyword_id=keyword["id"],
                    query_text=query,
                    run_id=run_id,
                    run_number=run_number,
                    origin_source_id=keyword["source_id"],
                    max_attempts=int(search_cfg.get("max_retries", 4)),
                    no_result_cooldown_days=int(
                        search_cfg.get("no_result_cooldown_days", 14)
                    ),
                )
                queued += int(created)
            if queued >= max_jobs:
                break
        stats["queued_jobs"] = queued

