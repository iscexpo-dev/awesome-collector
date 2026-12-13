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
    apply_readme_validation,
    canonical_source_identity,
    classify_source,
)
from src.normalize.repository import create_repository_from_api, normalize_repository
from src.storage.sqlite import COMPLETED_RUN_STAGES, SqliteStore

_DEFAULT_STATS: dict[str, Any] = {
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
    "rate_limit_remaining": None,
    "budget_exhausted_sources": 0,
    "budget_exhausted_jobs": 0,
    "readme_validated": 0,
    "readme_rejected": 0,
    "readme_unavailable": 0,
    "failures": 0,
}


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
        self._cached_source_limits: SourceLimits | None = None

    def _source_limits(self) -> SourceLimits:
        """Return cached source limits, falling back to defaults.

        ``run()`` populates the cache from config (raising on invalid
        config there); standalone entry points such as ``keywords search``
        reuse it and fall back to defaults when config is unavailable.
        """
        if self._cached_source_limits is None:
            try:
                cfg = load_config(self.config_dir, "source-discovery").get(
                    "source_discovery", {}
                )
                self._cached_source_limits = SourceLimits(
                    **cfg.get("limits", {})
                )
            except (RuntimeError, TypeError, ValueError):
                self._cached_source_limits = SourceLimits()
        return self._cached_source_limits

    def run(
        self, trigger: str = "manual", dry_run: bool = False, resume: bool = False
    ) -> dict[str, Any]:
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "command": "sync",
                "summary": dict(_DEFAULT_STATS),
                "warnings": ["Dry run does not persist state or execute searches."],
            }

        source_cfg = load_config(self.config_dir, "source-discovery").get(
            "source_discovery", {}
        )
        keyword_cfg = load_config(self.config_dir, "keyword-discovery").get(
            "keyword_discovery", {}
        )
        source_limits = SourceLimits(**source_cfg.get("limits", {}))
        self._cached_source_limits = source_limits
        run = self.store.get_resumable_discovery_run() if resume else None
        resumed = run is not None
        if run is None:
            run = self.store.create_discovery_run(trigger)
        else:
            self.store.mark_discovery_run_running(run["id"])
        run_id = run["id"]
        run_number = run["run_number"]
        stage_states = self.store.get_run_stages(run_id)
        request_count = getattr(self.client, "request_count", None)
        retry_count = getattr(self.client, "retry_count", None)
        stats = dict(_DEFAULT_STATS)
        if resumed:
            self._rebuild_resumed_stats(
                stats, stage_states, run.get("stats") or {}, run_id
            )
        stats["rate_limit_remaining"] = getattr(
            self.client, "last_rate_limit_remaining", None
        )
        api_base = int(stats.get("api_calls") or 0)
        retry_base = int(stats.get("retry_count") or 0)

        def sync_counters() -> None:
            if request_count is not None:
                stats["api_calls"] = api_base + (
                    self.client.request_count - request_count
                )
            if retry_count is not None:
                stats["retry_count"] = retry_base + (
                    self.client.retry_count - retry_count
                )
            stats["rate_limit_remaining"] = getattr(
                self.client, "last_rate_limit_remaining", None
            )

        try:
            keyword_enabled = bool(keyword_cfg.get("enabled", True))
            sync_counters()

            if not self._stage_complete(stage_states, "jobs"):
                stage_states["jobs"] = self.store.start_run_stage(run_id, "jobs")
                job_stage = self._stage_metrics(
                    stage_states["jobs"],
                    {
                        "processed_jobs": 0,
                        "job_retries": 0,
                        "failures": 0,
                        "errors": [],
                    },
                )
                eligible_jobs = (
                    self.store.snapshot_eligible_keyword_jobs(
                        run_number,
                        int(
                            keyword_cfg.get("search", {}).get(
                                "max_jobs_per_run", 100
                            )
                        ),
                    )
                    if keyword_enabled
                    else []
                )
                self._execute_jobs(
                    eligible_jobs, run_id, stats, stage_stats=job_stage
                )
                sync_counters()
                self.store.finish_run_stage(
                    run_id,
                    "jobs",
                    "partial" if job_stage["failures"] else "succeeded",
                    job_stage,
                    stats,
                )
                stage_states = self.store.get_run_stages(run_id)

            if not self._stage_complete(stage_states, "discovery"):
                stage_states["discovery"] = self.store.start_run_stage(
                    run_id, "discovery"
                )
                discovered: list[dict[str, Any]] = []
                validation_stats = {
                    "readme_validated": 0,
                    "readme_rejected": 0,
                    "readme_unavailable": 0,
                }
                if source_cfg.get("enabled", True):
                    discoverer = AwesomeSourceDiscoverer(
                        self.client, self.store, source_limits
                    )
                    discovered = discoverer.discover(
                        run_id=run_id,
                        seeds=list(source_cfg.get("seeds", [])),
                        search_queries=list(source_cfg.get("search_queries", [])),
                        topics=list(source_cfg.get("topics", [])),
                    )
                    validation_stats.update(
                        discoverer.readme_validation_stats
                    )
                source_ids = [source["id"] for source in discovered]
                scan_limit = source_limits.max_sources_per_run
                if source_cfg.get("enabled", True):
                    for queued_source in self.store.get_due_awesome_sources(
                        limit=scan_limit
                    ):
                        if queued_source["id"] in source_ids:
                            continue
                        if len(source_ids) >= scan_limit:
                            break
                        source_ids.append(queued_source["id"])
                stats["sources_discovered"] = len(discovered)
                for key, value in validation_stats.items():
                    stats[key] = int(value)
                sync_counters()
                self.store.finish_run_stage(
                    run_id,
                    "discovery",
                    "succeeded",
                    {
                        "sources_discovered": len(discovered),
                        **validation_stats,
                    },
                    stats,
                    cursor={"source_ids": source_ids},
                )
                stage_states = self.store.get_run_stages(run_id)

            discovery_cursor = stage_states.get("discovery", {}).get("cursor", {})
            source_ids = [
                str(source_id)
                for source_id in discovery_cursor.get("source_ids", [])
            ]

            if not self._stage_complete(stage_states, "fetch"):
                stage_states["fetch"] = self.store.start_run_stage(run_id, "fetch")
                fetch_stage = self._stage_metrics(
                    stage_states["fetch"],
                    {
                        "sources_scanned": 0,
                        "documents_changed": 0,
                        "documents_unchanged": 0,
                        "failures": 0,
                        "budget_exhausted_sources": 0,
                        "bytes_fetched": 0,
                        "errors": [],
                    },
                )
                completed_source_ids = [
                    str(s)
                    for s in (
                        stage_states["fetch"].get("cursor", {}).get(
                            "completed_source_ids", []
                        )
                    )
                ]
                fetcher = MarkdownFetcher(
                    self.client,
                    self.store,
                    cache_root=f"{self.data_dir}/cache/markdown",
                    limits=source_limits,
                    include_paths=list(source_cfg.get("markdown_paths", []))
                    or None,
                )
                remaining_total_bytes = max(
                    0,
                    source_limits.max_total_bytes_per_run
                    - int(fetch_stage.get("bytes_fetched") or 0),
                )
                completed_set = set(completed_source_ids)
                pending_sources = [
                    source
                    for source in self.store.get_awesome_sources_by_ids(
                        source_ids
                    )
                    if source["id"] not in completed_set
                ]

                def record_fetch(
                    source: dict[str, Any], report: dict[str, Any]
                ) -> None:
                    fetch_stage["sources_scanned"] += 1
                    fetch_stage["documents_changed"] += report["files_changed"]
                    fetch_stage["documents_unchanged"] += report["files_unchanged"]
                    fetch_stage["failures"] += report["failures"]
                    fetch_stage["budget_exhausted_sources"] += int(
                        report.get("budget_exhausted", False)
                    )
                    fetch_stage["bytes_fetched"] = int(
                        fetch_stage.get("bytes_fetched") or 0
                    ) + int(report["bytes_fetched"])
                    fetch_stage.setdefault("errors", []).extend(
                        report.get("errors", [])
                    )
                    completed_source_ids.append(source["id"])
                    sync_counters()
                    self.store.checkpoint_run_stage(
                        run_id,
                        "fetch",
                        fetch_stage,
                        stats,
                        cursor={
                            "source_ids": source_ids,
                            "completed_source_ids": completed_source_ids,
                        },
                    )

                fetcher.scan_many(
                    pending_sources,
                    run_id,
                    remaining_total_bytes=remaining_total_bytes,
                    on_report=record_fetch,
                )
                for key in (
                    "sources_scanned",
                    "documents_changed",
                    "documents_unchanged",
                    "failures",
                    "budget_exhausted_sources",
                ):
                    stats[key] += fetch_stage[key]
                stats.setdefault("errors", []).extend(
                    fetch_stage.get("errors", [])
                )
                sync_counters()
                self.store.finish_run_stage(
                    run_id,
                    "fetch",
                    "partial" if fetch_stage["failures"] else "succeeded",
                    fetch_stage,
                    stats,
                    cursor={
                        "source_ids": source_ids,
                        "completed_source_ids": completed_source_ids,
                    },
                )
                stage_states = self.store.get_run_stages(run_id)

            if not self._stage_complete(stage_states, "parse"):
                previously_started = "parse" in stage_states
                stage_states["parse"] = self.store.start_run_stage(run_id, "parse")
                parse_stage = self._stage_metrics(
                    stage_states["parse"],
                    {
                        "entries": 0,
                        "keyword_candidates": 0,
                        "repositories_enriched": 0,
                        "repositories_scored": 0,
                        "failures": 0,
                        "errors": [],
                    },
                )
                # On a mid-parse resume, re-parse only this run's sources so
                # already-parsed documents regenerate keyword evidence
                # without re-attributing unrelated documents to this run.
                # A first parse attempt keeps the legacy global behavior.
                self._parse_pending(
                    run_id,
                    stats,
                    source_ids=source_ids if previously_started else None,
                    include_parsed=previously_started,
                    stage_stats=parse_stage,
                )
                # Absolute counts are safe to recompute after a retry.
                stats["entries"] = self.store.count_source_entries_for_run(run_id)
                stats["keyword_candidates"] = (
                    self.store.count_run_keyword_candidates(run_id)
                )
                for key in (
                    "repositories_enriched",
                    "repositories_scored",
                    "failures",
                ):
                    stats[key] += parse_stage[key]
                stats.setdefault("errors", []).extend(
                    parse_stage.get("errors", [])
                )
                sync_counters()
                self.store.finish_run_stage(
                    run_id,
                    "parse",
                    "partial" if parse_stage["failures"] else "succeeded",
                    parse_stage,
                    stats,
                )
                stage_states = self.store.get_run_stages(run_id)

            if not self._stage_complete(stage_states, "queue"):
                stage_states["queue"] = self.store.start_run_stage(run_id, "queue")
                queue_stage = self._stage_metrics(
                    stage_states["queue"],
                    {
                        "queued_jobs": 0,
                        "budget_exhausted_jobs": 0,
                        "failures": 0,
                        "errors": [],
                    },
                )
                if keyword_enabled:
                    self._queue_qualified_keywords(
                        None,
                        run_id,
                        run_number,
                        keyword_cfg,
                        stats,
                        stage_stats=queue_stage,
                    )
                stats["queued_jobs"] = (
                    self.store.count_created_keyword_jobs_for_run(run_id)
                )
                stats["budget_exhausted_jobs"] = max(
                    int(stats.get("budget_exhausted_jobs") or 0),
                    int(queue_stage.get("budget_exhausted_jobs") or 0),
                )
                stats["failures"] += queue_stage["failures"]
                stats.setdefault("errors", []).extend(
                    queue_stage.get("errors", [])
                )
                sync_counters()
                self.store.finish_run_stage(
                    run_id,
                    "queue",
                    "partial" if queue_stage["failures"] else "succeeded",
                    queue_stage,
                    stats,
                )
                stage_states = self.store.get_run_stages(run_id)

            sync_counters()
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
            sync_counters()
            self.store.finish_discovery_run(run_id, "failed", stats, str(exc))
            raise

    def _rebuild_resumed_stats(
        self,
        stats: dict[str, Any],
        stages: dict[str, dict[str, Any]],
        persisted: dict[str, Any],
        run_id: str,
    ) -> None:
        """Rebuild cumulative counters from persisted stage checkpoints.

        Stage records are the source of truth: trusting the run-level stats
        blob and then re-merging a resumed stage would double-count it.
        Incomplete stages (except ``jobs``, whose per-job checkpoints bump
        the cumulative stats directly) contribute nothing here; their
        cumulative stage track is merged exactly once when they finish.
        API counters cannot be derived from stage records, so their
        cumulative base is carried over from the interrupted run.
        """
        stats["api_calls"] = int(persisted.get("api_calls") or 0)
        stats["retry_count"] = int(persisted.get("retry_count") or 0)
        errors: list[Any] = []

        jobs = stages.get("jobs", {}).get("stats") or {}
        for key in ("processed_jobs", "job_retries", "failures"):
            stats[key] = int(jobs.get(key) or 0)
        errors.extend(jobs.get("errors") or [])

        if self._stage_complete(stages, "discovery"):
            discovery = stages["discovery"].get("stats") or {}
            stats["sources_discovered"] = int(
                discovery.get("sources_discovered") or 0
            )
            for key in (
                "readme_validated",
                "readme_rejected",
                "readme_unavailable",
            ):
                stats[key] = int(discovery.get(key) or 0)

        if self._stage_complete(stages, "fetch"):
            fetch = stages["fetch"].get("stats") or {}
            for key in (
                "sources_scanned",
                "documents_changed",
                "documents_unchanged",
                "budget_exhausted_sources",
            ):
                stats[key] = int(fetch.get(key) or 0)
            stats["failures"] += int(fetch.get("failures") or 0)
            errors.extend(fetch.get("errors") or [])

        if self._stage_complete(stages, "parse"):
            parse = stages["parse"].get("stats") or {}
            stats["entries"] = self.store.count_source_entries_for_run(run_id)
            stats["keyword_candidates"] = (
                self.store.count_run_keyword_candidates(run_id)
            )
            for key in ("repositories_enriched", "repositories_scored"):
                stats[key] = int(parse.get(key) or 0)
            stats["failures"] += int(parse.get("failures") or 0)
            errors.extend(parse.get("errors") or [])

        if self._stage_complete(stages, "queue"):
            queue = stages["queue"].get("stats") or {}
            stats["queued_jobs"] = (
                self.store.count_created_keyword_jobs_for_run(run_id)
            )
            stats["budget_exhausted_jobs"] = int(
                queue.get("budget_exhausted_jobs") or 0
            )
            stats["failures"] += int(queue.get("failures") or 0)
            errors.extend(queue.get("errors") or [])

        if errors:
            stats["errors"] = errors

    @staticmethod
    def _stage_complete(
        stages: dict[str, dict[str, Any]], stage: str
    ) -> bool:
        record = stages.get(stage)
        return bool(record and record["status"] in COMPLETED_RUN_STAGES)

    @staticmethod
    def _stage_metrics(
        record: dict[str, Any], defaults: dict[str, Any]
    ) -> dict[str, Any]:
        metrics = dict(defaults)
        for key, value in (record.get("stats") or {}).items():
            if key == "errors":
                metrics["errors"] = list(value)
            else:
                metrics[key] = value
        return metrics

    def _execute_jobs(
        self,
        jobs: list[dict[str, Any]],
        run_id: str,
        stats: dict[str, Any],
        stage_stats: dict[str, Any] | None = None,
    ) -> None:
        track = stage_stats if stage_stats is not None else stats
        checkpoint = stage_stats is not None

        def bump(key: str, amount: int = 1) -> None:
            stats[key] = int(stats.get(key) or 0) + amount
            if track is not stats:
                track[key] = int(track.get(key) or 0) + amount

        def record_error(message: str) -> None:
            stats.setdefault("errors", []).append(message)
            if track is not stats:
                track.setdefault("errors", []).append(message)

        validation_cache: dict[
            str, tuple[bool, float, tuple[str, ...], str]
        ] = {}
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
                bump("failures")
                bump("job_retries")
                record_error(
                    f"Keyword search {job['id']}: {str(exc)[:300]}"
                )
                if checkpoint:
                    self.store.checkpoint_run_stage(
                        run_id, "jobs", track, stats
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
                if result_kind == "awesome_source_candidate":
                    accepted, confidence, evidence, _outcome = (
                        apply_readme_validation(
                            self.client,
                            repo_id,
                            confidence,
                            evidence,
                            self._source_limits(),
                            validation_cache,
                        )
                    )
                    if not accepted:
                        result_kind = "repository_candidate"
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
            bump("processed_jobs")
            if checkpoint:
                self.store.checkpoint_run_stage(run_id, "jobs", track, stats)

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
        source_ids: list[str] | None = None,
        stage_stats: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        track = stage_stats if stage_stats is not None else stats

        def checkpoint_parse() -> None:
            if stage_stats is not None:
                self.store.checkpoint_run_stage(run_id, "parse", track, stats)

        evidence_items: list[dict[str, Any]] = []
        rows = self.store.get_unparsed_revisions(
            limit=limit,
            include_parsed=include_parsed,
            source_ids=source_ids,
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
                track["failures"] += 1
                track.setdefault("errors", []).append(
                    f"{row['source_id']}/{row['path']}: {str(exc)[:300]}"
                )
                checkpoint_parse()
                continue

            entries = []
            for entry in parsed.entries:
                entry["discovery_run_id"] = run_id
                entries.append(entry)
            track["entries"] += self.store.save_source_entries(entries)
            self._persist_repository_entries(parsed.entries, run_id, track)
            for item in parsed.evidence:
                item.update(
                    source_id=row["source_id"],
                    revision_id=row["revision_id"],
                )
                evidence_items.append(item)
            self.store.mark_revision_parsed(row["revision_id"])
            checkpoint_parse()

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
            track["keyword_candidates"] += 1
            for evidence in candidate.evidence:
                self.store.save_keyword_evidence(
                    candidate.normalized_term,
                    candidate.display_term,
                    evidence,
                    run_id,
                    candidate.score,
                    candidate.score_breakdown,
                )
            checkpoint_parse()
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
        validation_cache: dict[
            str, tuple[bool, float, tuple[str, ...], str]
        ] = {}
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
                    accepted = False
                    if confidence >= 0.7:
                        accepted, confidence, evidence, _outcome = (
                            apply_readme_validation(
                                self.client,
                                repo_id,
                                confidence,
                                evidence,
                                self._source_limits(),
                                validation_cache,
                            )
                        )
                    if accepted:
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
        candidates: list[dict[str, Any]] | None,
        run_id: str,
        run_number: int,
        config: dict[str, Any],
        stats: dict[str, Any],
        stage_stats: dict[str, Any] | None = None,
    ) -> None:
        track = stage_stats if stage_stats is not None else stats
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
        if candidates is None:
            candidate_terms = set(self.store.get_run_keyword_terms(run_id))
        else:
            candidate_terms = {
                str(
                    candidate.get("term")
                    or candidate.get("normalized_term")
                    or ""
                )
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
                    track["budget_exhausted_jobs"] = 1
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
        track["queued_jobs"] = queued

