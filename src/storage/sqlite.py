import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from src.models import Repository

RUN_STAGES = ("jobs", "discovery", "fetch", "parse", "queue")
COMPLETED_RUN_STAGES = {"succeeded", "partial", "skipped"}


class SqliteStore:
    def __init__(self, db_path: str = "data/database/awesome.sqlite"):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS repositories (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    description TEXT,
                    stars INTEGER,
                    forks INTEGER,
                    language TEXT,
                    license TEXT,
                    archived BOOLEAN DEFAULT 0,
                    created_at TEXT,
                    updated_at TEXT,
                    pushed_at TEXT,
                    collected_at TEXT,
                    health_status TEXT DEFAULT 'UNKNOWN',
                    score_overall REAL DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE,
                    parent_id INTEGER REFERENCES categories(id)
                )
            """)
            self._ensure_category_parent_column(conn)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS repository_categories (
                    repository_id TEXT,
                    category_id INTEGER,
                    PRIMARY KEY(repository_id, category_id),
                    FOREIGN KEY(category_id) REFERENCES categories(id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sources (
                    repository_id TEXT,
                    source_repository TEXT,
                    source_section TEXT,
                    PRIMARY KEY(repository_id, source_repository, source_section)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_metrics (
                    repository_id TEXT,
                    date TEXT,
                    stars INTEGER,
                    forks INTEGER,
                    issues INTEGER,
                    PRIMARY KEY(repository_id, date)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS security_findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repository_id TEXT,
                    source TEXT NOT NULL,
                    advisory_id TEXT NOT NULL,
                    package TEXT,
                    ecosystem TEXT,
                    severity TEXT,
                    summary TEXT,
                    url TEXT,
                    cve_ids TEXT,
                    observed_at TEXT,
                    UNIQUE(source, advisory_id, package, repository_id)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_repos_stars ON repositories(stars)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_repos_collected ON repositories(collected_at)
            """)
            self._apply_migrations(conn)
            conn.commit()

    @staticmethod
    def _apply_migrations(conn: sqlite3.Connection) -> None:
        migration_dir = Path(__file__).resolve().parent / "migrations"
        if not migration_dir.is_dir():
            return

        for path in sorted(migration_dir.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            version = path.name.split("_", 1)[0]
            has_ledger = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'awesome_collector_migrations'"
            ).fetchone()
            if has_ledger and conn.execute(
                "SELECT 1 FROM awesome_collector_migrations WHERE version = ?",
                (version,),
            ).fetchone():
                continue

            conn.execute("BEGIN IMMEDIATE")
            try:
                pending = ""
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not pending and (not line.strip() or line.lstrip().startswith("--")):
                        continue
                    pending += line + "\n"
                    if sqlite3.complete_statement(pending):
                        statement = pending.strip()
                        if statement and not statement.startswith("--"):
                            conn.execute(statement)
                        pending = ""
                if pending.strip():
                    raise RuntimeError(f"Incomplete SQL statement in migration {path.name}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def create_discovery_run(self, trigger: str = "manual") -> dict[str, Any]:
        started = self._now()
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run_number = conn.execute(
                "SELECT COALESCE(MAX(run_number), 0) + 1 FROM discovery_runs"
            ).fetchone()[0]
            run_id = f"run-{run_number:06d}"
            conn.execute(
                """INSERT INTO discovery_runs
                   (id, run_number, trigger, status, started_at, stats_json)
                   VALUES (?, ?, ?, 'running', ?, '{}')""",
                (run_id, run_number, trigger, started),
            )
            conn.commit()
        return {"id": run_id, "run_number": run_number, "started_at": started}

    def finish_discovery_run(
        self, run_id: str, status: str, stats: dict[str, Any], error: str | None = None
    ) -> None:
        if status not in {"succeeded", "partial", "failed", "cancelled"}:
            raise ValueError(f"Invalid discovery run status: {status}")
        import json

        with self._lock, self._get_connection() as conn:
            conn.execute(
                """UPDATE discovery_runs
                   SET status = ?, finished_at = ?, stats_json = ?, error_summary = ?
                   WHERE id = ?""",
                (status, self._now(), json.dumps(stats, sort_keys=True), error, run_id),
            )
            conn.commit()

    def get_discovery_run(self, run_id: str) -> dict[str, Any] | None:
        import json

        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_runs WHERE id = ?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["stats"] = json.loads(data.pop("stats_json") or "{}")
        return data

    def get_resumable_discovery_run(self) -> dict[str, Any] | None:
        """Return the newest run when it is interrupted or failed.

        Only the most recent run is resumable; reusing an older run number after
        a newer run exists would break monotonic ordering. Runs finished with
        ``succeeded``, ``partial``, or ``cancelled`` are not resumed implicitly.
        """
        import json

        with self._get_connection() as conn:
            row = conn.execute(
                """SELECT * FROM discovery_runs
                   ORDER BY run_number DESC LIMIT 1"""
            ).fetchone()
        if row is None or row["status"] not in {"running", "failed"}:
            return None
        data = dict(row)
        data["stats"] = json.loads(data.pop("stats_json") or "{}")
        return data

    def mark_discovery_run_running(self, run_id: str) -> None:
        """Reopen a failed run before executing its remaining checkpoints."""
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """UPDATE discovery_runs
                   SET status = 'running', finished_at = NULL, error_summary = NULL
                   WHERE id = ?""",
                (run_id,),
            )
            conn.commit()

    def get_run_stages(self, run_id: str) -> dict[str, dict[str, Any]]:
        """Return persisted checkpoints keyed by stage name."""
        import json

        with self._get_connection() as conn:
            rows = conn.execute(
                """SELECT * FROM discovery_run_stages
                   WHERE run_id = ? ORDER BY stage""",
                (run_id,),
            ).fetchall()
        stages: dict[str, dict[str, Any]] = {}
        for row in rows:
            data = dict(row)
            data["cursor"] = json.loads(data.pop("cursor_json") or "{}")
            data["stats"] = json.loads(data.pop("stats_json") or "{}")
            stages[data["stage"]] = data
        return stages

    def start_run_stage(self, run_id: str, stage: str) -> dict[str, Any]:
        """Mark a stage as running and return its prior checkpoint state."""
        import json

        if stage not in RUN_STAGES:
            raise ValueError(f"Invalid discovery run stage: {stage}")
        now = self._now()
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO discovery_run_stages
                   (run_id, stage, status, started_at, updated_at)
                   VALUES (?, ?, 'running', ?, ?)""",
                (run_id, stage, now, now),
            )
            conn.execute(
                """UPDATE discovery_run_stages
                   SET status = 'running', finished_at = NULL,
                       error_summary = NULL, updated_at = ?
                   WHERE run_id = ? AND stage = ?
                     AND status NOT IN ('succeeded', 'partial', 'skipped')""",
                (now, run_id, stage),
            )
            row = conn.execute(
                """SELECT * FROM discovery_run_stages
                   WHERE run_id = ? AND stage = ?""",
                (run_id, stage),
            ).fetchone()
            conn.commit()
        data = dict(row)
        data["cursor"] = json.loads(data.pop("cursor_json") or "{}")
        data["stats"] = json.loads(data.pop("stats_json") or "{}")
        return data

    def checkpoint_run_stage(
        self,
        run_id: str,
        stage: str,
        stats: dict[str, Any],
        run_stats: dict[str, Any],
        cursor: dict[str, Any] | None = None,
    ) -> None:
        """Persist work completed inside a long-running stage."""
        import json

        now = self._now()
        with self._lock, self._get_connection() as conn:
            if cursor is None:
                conn.execute(
                    """UPDATE discovery_run_stages
                       SET stats_json = ?, updated_at = ?
                       WHERE run_id = ? AND stage = ?""",
                    (json.dumps(stats, sort_keys=True), now, run_id, stage),
                )
            else:
                conn.execute(
                    """UPDATE discovery_run_stages
                       SET stats_json = ?, cursor_json = ?, updated_at = ?
                       WHERE run_id = ? AND stage = ?""",
                    (
                        json.dumps(stats, sort_keys=True),
                        json.dumps(cursor, sort_keys=True),
                        now,
                        run_id,
                        stage,
                    ),
                )
            conn.execute(
                "UPDATE discovery_runs SET stats_json = ? WHERE id = ?",
                (json.dumps(run_stats, sort_keys=True), run_id),
            )
            conn.commit()

    def finish_run_stage(
        self,
        run_id: str,
        stage: str,
        status: str,
        stats: dict[str, Any],
        run_stats: dict[str, Any],
        cursor: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        """Record a completed stage and its resumable output."""
        import json

        if stage not in RUN_STAGES:
            raise ValueError(f"Invalid discovery run stage: {stage}")
        if status not in {"succeeded", "partial", "failed", "skipped"}:
            raise ValueError(f"Invalid discovery run stage status: {status}")
        now = self._now()
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """UPDATE discovery_run_stages
                   SET status = ?, cursor_json = ?, stats_json = ?,
                       finished_at = ?, updated_at = ?, error_summary = ?
                   WHERE run_id = ? AND stage = ?""",
                (
                    status,
                    json.dumps(cursor or {}, sort_keys=True),
                    json.dumps(stats, sort_keys=True),
                    now,
                    now,
                    error,
                    run_id,
                    stage,
                ),
            )
            conn.execute(
                "UPDATE discovery_runs SET stats_json = ? WHERE id = ?",
                (json.dumps(run_stats, sort_keys=True), run_id),
            )
            conn.commit()

    def register_awesome_source(
        self,
        source_id: str,
        discovery_method: str,
        discovery_query: str | None,
        confidence: float,
        evidence: list[str],
        run_id: str | None,
        default_branch: str | None = None,
        is_seed: bool = False,
        status: str = "discovered",
    ) -> bool:
        import json

        if not 0 <= confidence <= 1:
            raise ValueError("Source confidence must be between 0 and 1")
        if not source_id.startswith("github:") or source_id.count("/") != 1:
            raise ValueError(f"Invalid canonical source ID: {source_id}")
        owner, name = source_id[len("github:"):].split("/", 1)
        now = self._now()
        with self._lock, self._get_connection() as conn:
            cursor = conn.execute(
                """INSERT INTO awesome_sources
                   (id, owner, name, url, discovery_method, discovery_query,
                    discovered_run_id, confidence, classification_evidence_json,
                    status, default_branch, is_seed, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                    confidence = MAX(awesome_sources.confidence, excluded.confidence),
                    classification_evidence_json = excluded.classification_evidence_json,
                    default_branch = COALESCE(excluded.default_branch, awesome_sources.default_branch),
                    is_seed = MAX(awesome_sources.is_seed, excluded.is_seed),
                    updated_at = excluded.updated_at""",
                (
                    source_id, owner, name, f"https://github.com/{owner}/{name}",
                    discovery_method, discovery_query, run_id, confidence,
                    json.dumps(sorted(set(evidence))), status, default_branch,
                    int(is_seed), now, now,
                ),
            )
            conn.commit()
            return cursor.rowcount > 0

    def list_awesome_sources(
        self, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        if limit < 1:
            raise ValueError("limit must be positive")
        with self._get_connection() as conn:
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM awesome_sources ORDER BY priority DESC, id LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM awesome_sources WHERE status = ?
                       ORDER BY priority DESC, id LIMIT ?""",
                    (status, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def get_due_awesome_sources(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                """SELECT * FROM awesome_sources
                   WHERE status IN (
                     'discovered', 'queued', 'retry_wait', 'fetched', 'parsed'
                   )
                     AND (next_scan_at IS NULL OR next_scan_at <= ?)
                   ORDER BY priority DESC, updated_at, id LIMIT ?""",
                (self._now(), limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_awesome_sources_by_ids(
        self, source_ids: list[str]
    ) -> list[dict[str, Any]]:
        """Load sources in the exact order recorded by a discovery run."""
        if not source_ids:
            return []
        placeholders = ",".join("?" for _ in source_ids)
        with self._get_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM awesome_sources WHERE id IN ({placeholders})",
                tuple(source_ids),
            ).fetchall()
        by_id = {row["id"]: dict(row) for row in rows}
        return [by_id[source_id] for source_id in source_ids if source_id in by_id]

    def save_document_revision(
        self,
        source_id: str,
        path: str,
        content_sha256: str,
        content_path: str,
        byte_count: int,
        commit_sha: str | None = None,
        blob_sha: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        document_kind: str = "markdown",
        canonical_url: str | None = None,
    ) -> tuple[str, bool]:
        import hashlib

        if byte_count < 0:
            raise ValueError("byte_count cannot be negative")
        doc_id = hashlib.sha256(f"{source_id}\0{path}".encode()).hexdigest()
        revision_id = hashlib.sha256(
            f"{doc_id}\0{content_sha256}".encode()
        ).hexdigest()
        now = self._now()
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """INSERT INTO source_documents
                   (id, source_id, path, canonical_url, document_kind,
                    last_checked_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(source_id, path) DO UPDATE SET
                     canonical_url = excluded.canonical_url,
                     document_kind = excluded.document_kind,
                     last_checked_at = excluded.last_checked_at,
                     updated_at = excluded.updated_at""",
                (
                    doc_id, source_id, path,
                    canonical_url or f"https://github.com/{source_id[len('github:'):]}",
                    document_kind, now, now, now,
                ),
            )
            existing = conn.execute(
                """SELECT id FROM source_document_revisions
                   WHERE document_id = ? AND content_sha256 = ?""",
                (doc_id, content_sha256),
            ).fetchone()
            changed = existing is None
            if changed:
                conn.execute(
                    """INSERT INTO source_document_revisions
                       (id, document_id, commit_sha, blob_sha, content_sha256,
                        content_path, etag, last_modified, byte_count, fetched_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        revision_id, doc_id, commit_sha, blob_sha, content_sha256,
                        content_path, etag, last_modified, byte_count, now,
                    ),
                )
            else:
                revision_id = existing["id"]
                conn.execute(
                    """UPDATE source_document_revisions
                       SET commit_sha = COALESCE(?, commit_sha),
                           blob_sha = COALESCE(?, blob_sha),
                           etag = COALESCE(?, etag),
                           last_modified = COALESCE(?, last_modified),
                           fetched_at = ?
                       WHERE id = ?""",
                    (
                        commit_sha, blob_sha, etag, last_modified,
                        now, revision_id,
                    ),
                )
            conn.execute(
                """UPDATE source_documents SET current_revision_id = ?,
                   parse_status = CASE WHEN ? THEN 'pending' ELSE parse_status END,
                   updated_at = ? WHERE id = ?""",
                (revision_id, int(changed), now, doc_id),
            )
            conn.commit()
        return revision_id, changed

    def get_current_blob_sha(self, source_id: str, path: str) -> str | None:
        with self._get_connection() as conn:
            row = conn.execute(
                """SELECT r.blob_sha FROM source_documents d
                   JOIN source_document_revisions r ON r.id = d.current_revision_id
                   WHERE d.source_id = ? AND d.path = ?""",
                (source_id, path),
            ).fetchone()
        return row["blob_sha"] if row else None

    def get_current_revision_metadata(
        self, source_id: str, path: str
    ) -> dict[str, Any] | None:
        with self._get_connection() as conn:
            row = conn.execute(
                """SELECT r.id, r.blob_sha, r.etag, r.last_modified,
                          r.content_sha256, r.content_path
                   FROM source_documents d
                   JOIN source_document_revisions r ON r.id = d.current_revision_id
                   WHERE d.source_id = ? AND d.path = ?""",
                (source_id, path),
            ).fetchone()
        return dict(row) if row else None

    def get_current_cache_paths(self) -> set[str]:
        with self._get_connection() as conn:
            rows = conn.execute(
                """SELECT r.content_path FROM source_documents d
                   JOIN source_document_revisions r ON r.id = d.current_revision_id"""
            ).fetchall()
        return {row["content_path"] for row in rows}

    def mark_document_checked(self, source_id: str, path: str) -> None:
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """UPDATE source_documents SET last_checked_at = ?, updated_at = ?
                   WHERE source_id = ? AND path = ?""",
                (self._now(), self._now(), source_id, path),
            )
            conn.commit()

    def update_source_revision(
        self, source_id: str, default_branch: str, latest_commit_sha: str
    ) -> None:
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """UPDATE awesome_sources SET default_branch = ?,
                   latest_commit_sha = ?, updated_at = ? WHERE id = ?""",
                (default_branch, latest_commit_sha, self._now(), source_id),
            )
            conn.commit()

    def get_unparsed_revisions(
        self,
        limit: int = 100,
        include_parsed: bool = False,
        source_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        parse_filter = (
            "d.parse_status IN ('pending', 'parsed') "
            "AND r.parse_status IN ('pending', 'parsed')"
            if include_parsed
            else "d.parse_status = 'pending' AND r.parse_status = 'pending'"
        )
        source_filter = ""
        params: list[Any] = []
        if source_ids is not None:
            if not source_ids:
                return []
            placeholders = ",".join("?" for _ in source_ids)
            source_filter = f" AND d.source_id IN ({placeholders})"
            params.extend(source_ids)
        params.append(limit)
        with self._get_connection() as conn:
            rows = conn.execute(
                f"""SELECT d.source_id, d.path, r.id AS revision_id,
                          r.content_sha256, r.content_path, r.commit_sha
                   FROM source_documents d
                   JOIN source_document_revisions r ON r.id = d.current_revision_id
                   WHERE {parse_filter}{source_filter}
                   ORDER BY r.fetched_at, d.source_id, d.path LIMIT ?""",
                tuple(params),
            ).fetchall()
        return [dict(row) for row in rows]

    def count_source_entries_for_run(self, run_id: str) -> int:
        with self._get_connection() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM source_entries WHERE discovery_run_id = ?",
                (run_id,),
            ).fetchone()[0])

    def count_run_keyword_candidates(self, run_id: str) -> int:
        with self._get_connection() as conn:
            return int(conn.execute(
                """SELECT COUNT(DISTINCT keyword_id) FROM keyword_evidence
                   WHERE discovery_run_id = ?""",
                (run_id,),
            ).fetchone()[0])

    def get_run_keyword_terms(self, run_id: str) -> list[str]:
        """Return distinct mined terms attributed to a discovery run."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """SELECT DISTINCT k.normalized_term
                   FROM keyword_terms k
                   JOIN keyword_evidence e ON e.keyword_id = k.id
                   WHERE e.discovery_run_id = ?
                   ORDER BY k.normalized_term""",
                (run_id,),
            ).fetchall()
        return [row["normalized_term"] for row in rows]

    def count_created_keyword_jobs_for_run(self, run_id: str) -> int:
        with self._get_connection() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM keyword_search_jobs WHERE created_run_id = ?",
                (run_id,),
            ).fetchone()[0])

    def mark_revision_parsed(self, revision_id: str, status: str = "parsed") -> None:
        if status not in {"parsed", "failed", "skipped"}:
            raise ValueError(f"Invalid revision parse status: {status}")
        with self._lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE source_document_revisions SET parse_status = ? WHERE id = ?",
                (status, revision_id),
            )
            conn.execute(
                """UPDATE source_documents SET parse_status = ?, updated_at = ?
                   WHERE current_revision_id = ?""",
                (status, self._now(), revision_id),
            )
            if status == "parsed":
                document = conn.execute(
                    """SELECT source_id FROM source_documents
                       WHERE current_revision_id = ?""",
                    (revision_id,),
                ).fetchone()
                if document is not None:
                    pending = conn.execute(
                        """SELECT COUNT(*) FROM source_documents
                           WHERE source_id = ? AND parse_status = 'pending'""",
                        (document["source_id"],),
                    ).fetchone()[0]
                    if pending == 0:
                        conn.execute(
                            """UPDATE awesome_sources SET status = 'parsed',
                               updated_at = ? WHERE id = ?
                               AND status IN ('fetched', 'parsed')""",
                            (self._now(), document["source_id"]),
                        )
            conn.commit()

    def start_source_scan(self, source_id: str, run_id: str) -> str:
        import hashlib

        scan_id = hashlib.sha256(
            f"{source_id}\0{run_id}".encode()
        ).hexdigest()
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO source_scans
                   (id, source_id, discovery_run_id, status, started_at)
                   VALUES (?, ?, ?, 'running', ?)""",
                (scan_id, source_id, run_id, self._now()),
            )
            conn.commit()
        return scan_id

    def finish_source_scan(
        self,
        scan_id: str,
        status: str,
        files_seen: int,
        files_changed: int,
        files_unchanged: int,
        bytes_fetched: int,
        error: str | None = None,
        *,
        max_failures: int | None = None,
        rescan_interval_days: int | None = None,
    ) -> None:
        if status not in {"succeeded", "partial", "retry_wait", "failed", "skipped"}:
            raise ValueError(f"Invalid source scan status: {status}")
        if max_failures is not None and max_failures < 1:
            raise ValueError("max_failures must be positive")
        if rescan_interval_days is not None and rescan_interval_days < 0:
            raise ValueError("rescan_interval_days cannot be negative")
        now = datetime.now(UTC)
        finished_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock, self._get_connection() as conn:
            scan = conn.execute(
                """SELECT source_id FROM source_scans WHERE id = ?""", (scan_id,)
            ).fetchone()
            if scan is None:
                raise ValueError(f"Unknown source scan: {scan_id}")
            source = conn.execute(
                "SELECT failure_count FROM awesome_sources WHERE id = ?",
                (scan["source_id"],),
            ).fetchone()
            if status in {"failed", "retry_wait", "partial"}:
                failures = int(source["failure_count"]) + 1
                if max_failures is not None and failures >= max_failures:
                    source_status = "disabled"
                    next_scan_at = None
                else:
                    retry_delay = min(60 * (2 ** min(failures - 1, 10)), 86_400)
                    next_scan_at = datetime.fromtimestamp(
                        now.timestamp() + retry_delay, UTC
                    ).replace(microsecond=0).isoformat()
                    source_status = "retry_wait"
            else:
                failures = 0
                next_scan_at = (
                    datetime.fromtimestamp(
                        now.timestamp() + rescan_interval_days * 86_400, UTC
                    ).replace(microsecond=0).isoformat()
                    if rescan_interval_days is not None
                    else None
                )
                source_status = "fetched"
            conn.execute(
                """UPDATE source_scans SET status = ?, finished_at = ?,
                   files_seen = ?, files_changed = ?, files_unchanged = ?,
                   bytes_fetched = ?, error_count = ?, error_summary = ?
                   WHERE id = ?""",
                (
                    status, finished_at, files_seen, files_changed,
                    files_unchanged, bytes_fetched, int(error is not None),
                    error[:500] if error else None, scan_id,
                ),
            )
            conn.execute(
                """UPDATE awesome_sources SET status = ?, last_scanned_at = ?,
                   next_scan_at = ?, failure_count = ?, updated_at = ?
                   WHERE id = ?""",
                (
                    source_status,
                    now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    next_scan_at,
                    failures,
                    now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    scan["source_id"],
                ),
            )
            conn.commit()

    def save_source_entries(self, entries: list[dict[str, Any]]) -> int:
        import json

        inserted = 0
        with self._lock, self._get_connection() as conn:
            for entry in entries:
                cursor = conn.execute(
                    """INSERT OR IGNORE INTO source_entries
                       (entry_key, revision_id, source_id, entry_type,
                        canonical_target_id, canonical_url, anchor_text, description,
                        heading_path_json, line_start, line_end, raw_text,
                        extractor_version, discovery_run_id, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        entry["entry_key"], entry["revision_id"], entry["source_id"],
                        entry.get("entry_type", "repository"),
                        entry.get("canonical_target_id"), entry.get("canonical_url"),
                        entry.get("anchor_text"), entry.get("description"),
                        json.dumps(entry.get("heading_path", [])),
                        entry.get("line_start"), entry.get("line_end"),
                        entry.get("raw_text"), entry.get("extractor_version", "1"),
                        entry.get("discovery_run_id"), entry.get("created_at", self._now()),
                    ),
                )
                inserted += cursor.rowcount
            conn.commit()
        return inserted

    def save_keyword_evidence(
        self,
        term: str,
        display_term: str,
        evidence: dict[str, Any],
        run_id: str,
        score: float,
        breakdown: dict[str, float],
    ) -> str:
        import hashlib
        import json

        if not 0 <= score <= 1:
            raise ValueError("Keyword score must be between 0 and 1")
        keyword_id = hashlib.sha256(term.encode("utf-8")).hexdigest()
        now = self._now()
        key_source = "\0".join(str(evidence.get(k, "")) for k in (
            "source_id", "revision_id", "evidence_type", "evidence_text",
            "line_start", "line_end",
        ))
        evidence_key = hashlib.sha256(
            f"{keyword_id}\0{key_source}".encode()
        ).hexdigest()
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """INSERT INTO keyword_terms
                   (id, normalized_term, display_term, score, confidence,
                    score_breakdown_json, first_seen_at, last_seen_at,
                    discovered_run_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(normalized_term) DO UPDATE SET
                     score = MAX(keyword_terms.score, excluded.score),
                     confidence = MAX(keyword_terms.confidence, excluded.confidence),
                     score_breakdown_json = excluded.score_breakdown_json,
                     last_seen_at = excluded.last_seen_at,
                     updated_at = excluded.updated_at""",
                (
                    keyword_id, term, display_term, score, score,
                    json.dumps(breakdown, sort_keys=True), now, now, run_id, now, now,
                ),
            )
            term_row = conn.execute(
                "SELECT id FROM keyword_terms WHERE normalized_term = ?", (term,)
            ).fetchone()
            keyword_id = term_row["id"]
            conn.execute(
                """INSERT OR IGNORE INTO keyword_evidence
                   (evidence_key, keyword_id, source_id, revision_id,
                    discovery_run_id, evidence_type, evidence_text,
                    heading_path_json, line_start, line_end, evidence_weight,
                    extractor_version, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    evidence_key, keyword_id, evidence["source_id"],
                    evidence["revision_id"], run_id, evidence["evidence_type"],
                    evidence["evidence_text"],
                    json.dumps(evidence.get("heading_path", [])),
                    evidence.get("line_start"), evidence.get("line_end"),
                    evidence.get("evidence_weight", 1.0), "1", now,
                ),
            )
            conn.commit()
        return keyword_id

    def list_keyword_terms(
        self, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        import json

        if limit < 1:
            raise ValueError("limit must be positive")
        with self._get_connection() as conn:
            if status is None:
                rows = conn.execute(
                    """SELECT * FROM keyword_terms
                       ORDER BY score DESC, normalized_term LIMIT ?""",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM keyword_terms WHERE status = ?
                       ORDER BY score DESC, normalized_term LIMIT ?""",
                    (status, limit),
                ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            item["score_breakdown"] = json.loads(item.pop("score_breakdown_json") or "{}")
            results.append(item)
        return results

    def get_keyword_detail(self, term: str, evidence_limit: int = 20) -> dict[str, Any] | None:
        import json

        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM keyword_terms WHERE normalized_term = ?", (term,)
            ).fetchone()
            if row is None:
                return None
            data = dict(row)
            data["score_breakdown"] = json.loads(
                data.pop("score_breakdown_json") or "{}"
            )
            evidence_stats = conn.execute(
                """SELECT COUNT(*) AS evidence_count,
                          COUNT(DISTINCT source_id) AS source_count
                   FROM keyword_evidence WHERE keyword_id = ?""",
                (data["id"],),
            ).fetchone()
            data["evidence_count"] = evidence_stats["evidence_count"]
            data["source_count"] = evidence_stats["source_count"]
            data["evidence"] = [
                dict(item) for item in conn.execute(
                    """SELECT source_id, revision_id, evidence_type, evidence_text,
                              heading_path_json, line_start, line_end
                       FROM keyword_evidence WHERE keyword_id = ?
                       ORDER BY evidence_weight DESC, created_at LIMIT ?""",
                    (data["id"], evidence_limit),
                ).fetchall()
            ]
            for item in data["evidence"]:
                item["heading_path"] = json.loads(item.pop("heading_path_json") or "[]")
            data["aliases"] = [
                dict(alias) for alias in conn.execute(
                    "SELECT alias, alias_type FROM keyword_aliases WHERE keyword_id = ?",
                    (data["id"],),
                ).fetchall()
            ]
            data["jobs"] = [
                dict(job) for job in conn.execute(
                    """SELECT id, query_text, status, created_run_number,
                              available_after_run_number
                       FROM keyword_search_jobs WHERE keyword_id = ?
                       ORDER BY created_at DESC""",
                    (data["id"],),
                ).fetchall()
            ]
        return data

    def get_qualifying_keywords(
        self,
        min_sources: int = 2,
        min_evidence: int = 3,
        limit: int = 100,
        cooldown_days: int = 14,
        keyword_cooldown_days: int = 0,
    ) -> list[dict[str, Any]]:
        if cooldown_days < 0:
            raise ValueError("cooldown_days cannot be negative")
        if keyword_cooldown_days < 0:
            raise ValueError("keyword_cooldown_days cannot be negative")
        with self._get_connection() as conn:
            rows = conn.execute(
                """SELECT k.id, k.normalized_term, k.display_term, k.score,
                          MIN(e.source_id) AS source_id
                   FROM keyword_terms k
                   JOIN keyword_evidence e ON e.keyword_id = k.id
                   WHERE (k.status IN ('candidate', 'approved') OR (
                     k.status = 'cooldown'
                     AND julianday('now') - julianday(k.updated_at) >= ?
                     AND NOT EXISTS (
                       SELECT 1 FROM keyword_search_jobs j
                       WHERE j.keyword_id = k.id AND j.status = 'no_results'
                         AND julianday('now') - julianday(j.updated_at) < ?
                     )
                   ))
                   GROUP BY k.id
                   HAVING COUNT(e.evidence_key) >= ?
                     AND COUNT(DISTINCT e.source_id) >= ?
                   ORDER BY k.score DESC, k.normalized_term LIMIT ?""",
                (keyword_cooldown_days, cooldown_days, min_evidence, min_sources, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_keyword_status(self, term: str, status: str, reason: str | None = None) -> bool:
        allowed = {
            "candidate", "insufficient_evidence", "approved", "queued",
            "active", "rejected", "merged", "cooldown",
        }
        if status not in allowed:
            raise ValueError(f"Invalid keyword status: {status}")
        now = self._now()
        with self._lock, self._get_connection() as conn:
            cursor = conn.execute(
                """UPDATE keyword_terms SET status = ?, review_reason = ?,
                   approved_at = CASE WHEN ? = 'approved' THEN ? ELSE approved_at END,
                   rejected_at = CASE WHEN ? = 'rejected' THEN ? ELSE rejected_at END,
                   updated_at = ? WHERE normalized_term = ?""",
                (status, reason, status, now, status, now, now, term),
            )
            conn.commit()
            return cursor.rowcount == 1

    def add_keyword_alias(
        self, term: str, alias: str, alias_type: str = "manual"
    ) -> bool:
        import hashlib
        import re
        import unicodedata

        if alias_type not in {"variant", "acronym", "spelling", "plural", "manual"}:
            raise ValueError(f"Invalid keyword alias type: {alias_type}")
        normalized_alias = unicodedata.normalize("NFKC", alias).casefold()
        normalized_alias = re.sub(r"\s+", " ", normalized_alias).strip()
        normalized_alias = re.sub(r"^[\W_]+|[\W_]+$", "", normalized_alias)
        if not normalized_alias:
            raise ValueError("Keyword alias cannot be empty")
        alias_id = hashlib.sha256(f"{term}\0{normalized_alias}".encode()).hexdigest()
        with self._lock, self._get_connection() as conn:
            keyword = conn.execute(
                "SELECT id, normalized_term FROM keyword_terms WHERE normalized_term = ?",
                (term,),
            ).fetchone()
            if keyword is None:
                raise ValueError(f"Unknown keyword: {term}")
            if normalized_alias == keyword["normalized_term"]:
                raise ValueError("Alias normalizes to the canonical keyword")
            cursor = conn.execute(
                """INSERT OR IGNORE INTO keyword_aliases
                   (id, keyword_id, alias, normalized_alias, alias_type, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    alias_id, keyword["id"], alias, normalized_alias,
                    alias_type, self._now(),
                ),
            )
            conn.commit()
            return cursor.rowcount == 1

    def queue_keyword_job(
        self,
        keyword_id: str,
        query_text: str,
        run_id: str,
        run_number: int,
        available_after_run_number: int | None = None,
        origin_source_id: str | None = None,
        max_attempts: int = 4,
        no_result_cooldown_days: int = 14,
    ) -> bool:
        import hashlib

        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        if no_result_cooldown_days < 0:
            raise ValueError("no_result_cooldown_days cannot be negative")
        normalized_query = " ".join(query_text.casefold().split())
        query_hash = hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()
        eligible = max(available_after_run_number or run_number + 1, run_number + 1)
        job_id = hashlib.sha256(
            f"github\0{query_hash}\0{run_number}".encode()
        ).hexdigest()
        now = self._now()
        with self._lock, self._get_connection() as conn:
            cooldown = conn.execute(
                """SELECT id FROM keyword_search_jobs
                   WHERE provider = 'github' AND query_hash = ?
                     AND status = 'no_results'
                     AND julianday('now') - julianday(updated_at) < ?
                   ORDER BY updated_at DESC LIMIT 1""",
                (query_hash, no_result_cooldown_days),
            ).fetchone()
            if cooldown:
                conn.commit()
                return False
            cursor = conn.execute(
                """INSERT OR IGNORE INTO keyword_search_jobs
                   (id, keyword_id, origin_source_id, provider, query_text, query_hash, created_run_id,
                    created_run_number, available_after_run_number, status,
                    max_attempts, created_at, updated_at)
                   VALUES (?, ?, ?, 'github', ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
                (
                    job_id, keyword_id, origin_source_id, query_text, query_hash, run_id,
                    run_number, eligible, max_attempts, now, now,
                ),
            )
            conn.execute(
                """UPDATE keyword_terms SET status = 'queued', updated_at = ?
                   WHERE id = ? AND status IN ('candidate', 'approved', 'cooldown')""",
                (now, keyword_id),
            )
            conn.commit()
        return cursor.rowcount == 1

    def snapshot_eligible_keyword_jobs(
        self, run_number: int, limit: int = 100
    ) -> list[dict[str, Any]]:
        now = self._now()
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """UPDATE keyword_search_jobs SET status = 'retry_wait',
                   next_attempt_at = ?, lease_expires_at = NULL, updated_at = ?
                   WHERE status = 'running' AND lease_expires_at IS NOT NULL
                     AND lease_expires_at <= ?""",
                (now, now, now),
            )
            rows = conn.execute(
                """SELECT * FROM keyword_search_jobs
                   WHERE status IN ('queued', 'retry_wait')
                     AND available_after_run_number <= ?
                     AND created_run_number < ?
                     AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                   ORDER BY priority DESC, created_at, id LIMIT ?""",
                (run_number, run_number, now, limit),
            ).fetchall()
            conn.commit()
        return [dict(row) for row in rows]

    def start_keyword_job(self, job_id: str) -> bool:
        now = self._now()
        lease = (datetime.now(UTC) + timedelta(minutes=10)).replace(
            microsecond=0
        ).isoformat()
        with self._lock, self._get_connection() as conn:
            cursor = conn.execute(
                """UPDATE keyword_search_jobs SET status = 'running',
                   attempt_count = attempt_count + 1, updated_at = ?,
                   lease_expires_at = ?
                   WHERE id = ? AND status IN ('queued', 'retry_wait')""",
                (now, lease, job_id),
            )
            if cursor.rowcount:
                conn.execute(
                    """UPDATE keyword_terms SET status = 'active', updated_at = ?
                       WHERE id = (
                         SELECT keyword_id FROM keyword_search_jobs WHERE id = ?
                       ) AND status IN ('queued', 'approved')""",
                    (now, job_id),
                )
            conn.commit()
            return cursor.rowcount == 1

    def retry_keyword_job(self, job: dict[str, Any], error: str) -> None:
        now = datetime.now(UTC)
        attempts = int(job.get("attempt_count") or 0) + 1
        max_attempts = int(job.get("max_attempts") or 4)
        status = "retry_wait" if attempts < max_attempts else "failed"
        delay = min(60 * (2 ** max(attempts - 1, 0)), 86_400)
        next_attempt = datetime.fromtimestamp(
            now.timestamp() + (delay if status == "retry_wait" else 0), UTC
        ).replace(microsecond=0).isoformat()
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """UPDATE keyword_search_jobs SET status = ?, next_attempt_at = ?,
                   last_error = ?, lease_expires_at = NULL, updated_at = ?
                   WHERE id = ? AND status = 'running'""",
                (status, next_attempt, error[:500], self._now(), job["id"]),
            )
            if status == "failed":
                keyword_id = conn.execute(
                    "SELECT keyword_id FROM keyword_search_jobs WHERE id = ?",
                    (job["id"],),
                ).fetchone()["keyword_id"]
                pending = conn.execute(
                    """SELECT COUNT(*) FROM keyword_search_jobs
                       WHERE keyword_id = ? AND status IN
                         ('queued', 'running', 'retry_wait', 'cooldown')""",
                    (keyword_id,),
                ).fetchone()[0]
                if not pending:
                    conn.execute(
                        """UPDATE keyword_terms SET status = 'candidate', updated_at = ?
                           WHERE id = ? AND status != 'rejected'""",
                        (self._now(), keyword_id),
                    )
            conn.commit()

    def finish_keyword_job(
        self,
        job_id: str,
        run_id: str,
        results: list[dict[str, Any]],
    ) -> None:
        import json

        now = self._now()
        with self._lock, self._get_connection() as conn:
            origin = conn.execute(
                "SELECT origin_source_id FROM keyword_search_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            origin_source_id = origin["origin_source_id"] if origin else None
            for result in results:
                conn.execute(
                    """INSERT OR IGNORE INTO search_results
                       (id, job_id, discovery_run_id, source_id, provider, canonical_id,
                        result_kind, url, title, description, confidence,
                        result_json, observed_at)
                       VALUES (?, ?, ?, ?, 'github', ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        __import__("hashlib").sha256(
                            f"{job_id}\0{result['canonical_id']}".encode()
                        ).hexdigest(),
                        job_id, run_id, result.get("source_id") or origin_source_id,
                        result["canonical_id"],
                        result.get("result_kind", "repository_candidate"),
                        result["url"], result.get("title"),
                        result.get("description"), result.get("confidence", 0.5),
                        json.dumps(result.get("result", {}), sort_keys=True), now,
                    ),
                )
            status = "succeeded" if results else "no_results"
            conn.execute(
                """UPDATE keyword_search_jobs SET status = ?, result_count = ?,
                   updated_at = ?, last_error = NULL WHERE id = ?""",
                (status, len(results), now, job_id),
            )
            keyword_id = conn.execute(
                "SELECT keyword_id FROM keyword_search_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()["keyword_id"]
            pending = conn.execute(
                """SELECT COUNT(*) FROM keyword_search_jobs
                   WHERE keyword_id = ? AND status IN
                     ('queued', 'running', 'retry_wait', 'cooldown')""",
                (keyword_id,),
            ).fetchone()[0]
            succeeded = conn.execute(
                """SELECT COUNT(*) FROM keyword_search_jobs
                   WHERE keyword_id = ? AND status = 'succeeded'""",
                (keyword_id,),
            ).fetchone()[0]
            keyword_status = "queued" if pending else (
                "active" if succeeded else "cooldown"
            )
            conn.execute(
                """UPDATE keyword_terms SET status = ?, updated_at = ?
                   WHERE id = ? AND status != 'rejected'""",
                (keyword_status, now, keyword_id),
            )
            conn.commit()

    def get_queue_stats(self) -> dict[str, int]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) FROM keyword_search_jobs GROUP BY status"
            ).fetchall()
        return {row[0]: row[1] for row in rows}

    def get_intelligence_report(self) -> dict[str, Any]:
        import json

        with self._get_connection() as conn:
            source_rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM awesome_sources GROUP BY status"
            ).fetchall()
            scan = conn.execute(
                """SELECT COUNT(*) AS total,
                          COALESCE(SUM(files_changed), 0) AS files_changed,
                          COALESCE(SUM(files_unchanged), 0) AS files_unchanged,
                          COALESCE(SUM(bytes_fetched), 0) AS bytes_fetched,
                          COALESCE(SUM(error_count), 0) AS failures
                   FROM source_scans"""
            ).fetchone()
            documents = conn.execute(
                """SELECT COUNT(*) AS total,
                          (SELECT COUNT(*) FROM source_document_revisions) AS revisions
                   FROM source_documents"""
            ).fetchone()
            keyword_rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM keyword_terms GROUP BY status"
            ).fetchall()
            latest = conn.execute(
                """SELECT id, run_number, trigger, status, started_at, finished_at,
                          stats_json, error_summary
                   FROM discovery_runs ORDER BY run_number DESC LIMIT 1"""
            ).fetchone()
        latest_run = dict(latest) if latest else None
        if latest_run:
            latest_run["stats"] = json.loads(latest_run.pop("stats_json") or "{}")
        return {
            "latest_run": latest_run,
            "sources": {
                "total": sum(row["count"] for row in source_rows),
                "statuses": {row["status"]: row["count"] for row in source_rows},
            },
            "scans": dict(scan),
            "documents": dict(documents),
            "keywords": {
                "total": sum(row["count"] for row in keyword_rows),
                "statuses": {row["status"]: row["count"] for row in keyword_rows},
            },
            "queue": self.get_queue_stats(),
        }

    @staticmethod
    def _ensure_category_parent_column(conn: sqlite3.Connection) -> None:
        """Add ``categories.parent_id`` to databases created before it existed."""
        columns = {row[1] for row in conn.execute("PRAGMA table_info(categories)")}
        if "parent_id" in columns:
            return
        conn.execute("ALTER TABLE categories ADD COLUMN parent_id INTEGER REFERENCES categories(id)")

    def save_repository(self, repo: Repository) -> None:
        with self._lock, self._get_connection() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO repositories
                (id, owner, name, url, description, stars, forks, language, license,
                 archived, created_at, updated_at, pushed_at, collected_at, health_status, score_overall)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                repo.id, repo.owner, repo.name, repo.url, repo.description,
                repo.stars, repo.forks, repo.language, repo.license,
                repo.archived, repo.created_at, repo.updated_at, repo.pushed_at,
                repo.collected_at,
                repo.health.get("status", "UNKNOWN") if repo.health else "UNKNOWN",
                repo.score.get("overall", 0) if repo.score else 0,
            ))
            conn.commit()

    def save_categories(
        self,
        repo_id: str,
        categories: list[str],
        parents: dict[str, str] | None = None,
    ) -> None:
        """Attach leaf categories to a repository.

        ``parents`` maps a leaf name to its parent name; parents are persisted as
        their own rows so the two-level taxonomy survives a round-trip.
        """
        parent_names = parents or {}
        with self._lock, self._get_connection() as conn:
            parent_ids: dict[str, int] = {}
            for parent_name in dict.fromkeys(parent_names.values()):
                parent_ids[parent_name] = self._upsert_category(conn, parent_name)

            for cat_name in categories:
                cat_id = self._upsert_category(conn, cat_name, parent_names.get(cat_name))
                conn.execute(
                    "INSERT OR IGNORE INTO repository_categories (repository_id, category_id) VALUES (?, ?)",
                    (repo_id, cat_id),
                )
            conn.commit()

    @staticmethod
    def _upsert_category(
        conn: sqlite3.Connection, name: str, parent_name: str | None = None
    ) -> int:
        parent_id = None
        if parent_name and parent_name != name:
            conn.execute(
                "INSERT OR IGNORE INTO categories (name, parent_id) VALUES (?, NULL)",
                (parent_name,),
            )
            parent_id = conn.execute(
                "SELECT id FROM categories WHERE name = ?", (parent_name,)
            ).fetchone()[0]

        conn.execute(
            "INSERT OR IGNORE INTO categories (name, parent_id) VALUES (?, ?)",
            (name, parent_id),
        )
        row = conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"Failed to persist category: {name}")
        return row[0]

    def save_sources(self, repo_id: str, sources: list[dict]) -> None:
        with self._lock, self._get_connection() as conn:
            for source in sources:
                conn.execute(
                    "INSERT OR IGNORE INTO sources (repository_id, source_repository, source_section) VALUES (?, ?, ?)",
                    (repo_id, source.get("repository", ""), source.get("section", "")),
                )
            conn.commit()

    def save_daily_metric(self, repo_id: str, date: str, stars: int, forks: int, issues: int) -> None:
        with self._lock, self._get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO daily_metrics (repository_id, date, stars, forks, issues) VALUES (?, ?, ?, ?, ?)",
                (repo_id, date, stars, forks, issues),
            )
            conn.commit()

    def get_repository(self, repo_id: str) -> dict | None:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM repositories WHERE id = ?", (repo_id,)).fetchone()
            if row:
                return dict(row)
        return None

    def get_all_repositories(self, limit: int | None = None) -> list[dict]:
        query = "SELECT * FROM repositories"
        if limit:
            query += f" LIMIT {limit}"
        with self._get_connection() as conn:
            return [dict(row) for row in conn.execute(query).fetchall()]

    def get_by_health(self, status: str) -> list[dict]:
        with self._get_connection() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM repositories WHERE health_status = ?", (status,)
            ).fetchall()]

    def get_by_category(self, category_name: str) -> list[dict]:
        with self._get_connection() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT r.* FROM repositories r
                JOIN repository_categories rc ON r.id = rc.repository_id
                JOIN categories c ON rc.category_id = c.id
                WHERE c.name = ?
            """, (category_name,)).fetchall()]

    def get_all_categories(self) -> dict[str, list[str]]:
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT rc.repository_id, c.name FROM repository_categories rc
                JOIN categories c ON rc.category_id = c.id
            """).fetchall()
        categories: dict[str, list[str]] = {}
        for repo_id, name in rows:
            categories.setdefault(repo_id, []).append(name)
        for names in categories.values():
            names.sort()
        return categories

    def get_category_parents(self) -> dict[str, str | None]:
        """Map every known category name to its parent name, or ``None`` for parents."""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT child.name, parent.name FROM categories child
                LEFT JOIN categories parent ON child.parent_id = parent.id
            """).fetchall()
        return {child: parent for child, parent in rows}

    def get_category_tree(self) -> dict[str, list[str]]:
        """Return ``{parent: [leaf, ...]}`` for every category that has a parent."""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT parent.name, child.name FROM categories child
                JOIN categories parent ON child.parent_id = parent.id
                ORDER BY parent.name, child.name
            """).fetchall()
        tree: dict[str, list[str]] = {}
        for parent, child in rows:
            tree.setdefault(parent, []).append(child)
        return tree

    def get_all_sources(self) -> dict[str, list[dict]]:
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT repository_id, source_repository, source_section FROM sources
            """).fetchall()
        sources: dict[str, list[dict]] = {}
        for repo_id, source_repo, section in rows:
            sources.setdefault(repo_id, []).append({
                "repository": source_repo,
                "section": section,
            })
        return sources

    def save_security_findings(self, findings: list[dict]) -> int:
        """Upsert enrichment findings; returns the number of rows written."""
        import json as _json

        written = 0
        with self._lock, self._get_connection() as conn:
            for f in findings:
                conn.execute("""
                    INSERT INTO security_findings
                    (repository_id, source, advisory_id, package, ecosystem,
                     severity, summary, url, cve_ids, observed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source, advisory_id, package, repository_id)
                    DO UPDATE SET severity = excluded.severity,
                                  summary = excluded.summary,
                                  observed_at = excluded.observed_at
                """, (
                    f.get("repository_id") or "",
                    f.get("source", ""),
                    f.get("advisory_id", ""),
                    f.get("package", ""),
                    f.get("ecosystem", ""),
                    f.get("severity", ""),
                    f.get("summary", ""),
                    f.get("url", ""),
                    _json.dumps(f.get("cve_ids") or []),
                    f.get("observed_at", ""),
                ))
                written += 1
            conn.commit()
        return written

    def get_security_findings(
        self, repository_id: str | None = None
    ) -> list[dict]:
        import json as _json

        with self._get_connection() as conn:
            if repository_id:
                rows = conn.execute(
                    "SELECT * FROM security_findings WHERE repository_id = ?",
                    (repository_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM security_findings ORDER BY source, advisory_id"
                ).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            try:
                d["cve_ids"] = _json.loads(d.get("cve_ids") or "[]")
            except (TypeError, ValueError):
                d["cve_ids"] = []
            out.append(d)
        return out

    def get_stale_repos(self, max_days: int = 180) -> list[dict]:
        with self._get_connection() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT * FROM repositories
                WHERE archived = 0 AND health_status != 'ARCHIVED'
                AND (pushed_at IS NULL OR julianday('now') - julianday(pushed_at) > ?)
            """, (max_days,)).fetchall()]

    def get_total_count(self) -> int:
        with self._get_connection() as conn:
            return conn.execute("SELECT COUNT(*) FROM repositories").fetchone()[0]

    def vacuum(self) -> None:
        with self._lock, self._get_connection() as conn:
            conn.execute("VACUUM")

    def get_stats(self) -> dict:
        with self._get_connection() as conn:
            total = conn.execute("SELECT COUNT(*) FROM repositories").fetchone()[0]
            by_health = dict(conn.execute("""
                SELECT health_status, COUNT(*) FROM repositories GROUP BY health_status
            """).fetchall())
            by_language = dict(conn.execute("""
                SELECT language, COUNT(*) FROM repositories WHERE language IS NOT NULL GROUP BY language
            """).fetchall())
            total_stars = conn.execute("SELECT COALESCE(SUM(stars), 0) FROM repositories").fetchone()[0]
            return {
                "total": total,
                "by_health": by_health,
                "by_language": by_language,
                "total_stars": total_stars,
            }