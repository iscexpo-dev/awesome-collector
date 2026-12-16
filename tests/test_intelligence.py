import base64
import hashlib
import json
import shutil
import sqlite3
import threading
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from src.github.client import GitHubClient
from src.intelligence.keywords import extract_candidates, normalize_keyword
from src.intelligence.markdown import ParsedDocument, parse_document
from src.intelligence.pipeline import AwesomeIntelligencePipeline
from src.intelligence.sources import (
    AwesomeSourceDiscoverer,
    MarkdownFetcher,
    SourceLimits,
    classify_source,
    validate_readme,
)
from src.main import cli
from src.storage.sqlite import SqliteStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = PROJECT_ROOT / "tests/fixtures/awesome_lists/README-complex.md"


class FixtureGithub:
    def __init__(self):
        self.searches = []
        self.content = FIXTURE.read_bytes()
        self.blob_sha = "blob-1"
        self.fail_content = False
        self.content_requests = 0
        self.request_count = 0
        self.readme_requests = []
        self.readme_overrides = {}

    def get_readme(self, owner, name):
        self.request_count += 1
        self.readme_requests.append((owner, name))
        if (owner, name) in self.readme_overrides:
            override = self.readme_overrides[(owner, name)]
            if override is None or isinstance(override, str):
                return override
            return {
                "name": "README.md",
                "encoding": "base64",
                "content": base64.b64encode(override).decode("ascii"),
            }
        return {
            "name": "README.md",
            "encoding": "base64",
            "content": base64.b64encode(self.content).decode("ascii"),
        }

    def get_repository(self, owner, name):
        self.request_count += 1
        return {
            "owner": {"login": owner},
            "name": name,
            "full_name": f"{owner}/{name}",
            "html_url": f"https://github.com/{owner}/{name}",
            "description": "A test repository",
            "default_branch": "main",
            "language": "Markdown" if name.startswith("awesome") else "Python",
            "topics": [],
        }

    def get(self, path, **kwargs):
        self.request_count += 1
        if "/git/trees/" in path:
            return {
                "sha": "tree-sha",
                "tree": [{
                    "path": "README.md",
                    "type": "blob",
                    "sha": self.blob_sha,
                    "size": len(self.content),
                }],
            }
        if "/commits/" in path:
            return {"sha": "commit-sha"}
        if "/contents/" in path:
            self.content_requests += 1
            if self.fail_content:
                raise ValueError("fixture content failure")
            return {"content": base64.b64encode(self.content).decode("ascii")}
        raise AssertionError(f"Unexpected GitHub API path: {path}")

    def search_repositories(self, query, per_page=100, page=1):
        self.request_count += 1
        self.searches.append(query)
        return {
            "items": [{
                "owner": {"login": "search-result"},
                "name": "found-project",
                "full_name": "search-result/found-project",
                "html_url": "https://github.com/search-result/found-project",
                "description": "A search result",
                "language": "Python",
                "topics": [],
            }]
        }


def _register_source(store, run_id, source_id="github:example/awesome-ai"):
    store.register_awesome_source(
        source_id=source_id,
        discovery_method="seed",
        discovery_query=source_id,
        confidence=1.0,
        evidence=["configured_seed"],
        run_id=run_id,
        default_branch="main",
        is_seed=True,
    )
    return {"id": source_id, "default_branch": "main"}


def test_migration_upgrades_legacy_database_without_losing_rows(tmp_path):
    database = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(database)
    conn.execute(
        """CREATE TABLE repositories (
           id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
           url TEXT NOT NULL, description TEXT, stars INTEGER, forks INTEGER,
           language TEXT, license TEXT, archived BOOLEAN DEFAULT 0,
           created_at TEXT, updated_at TEXT, pushed_at TEXT, collected_at TEXT,
           health_status TEXT DEFAULT 'UNKNOWN', score_overall REAL DEFAULT 0
        )"""
    )
    conn.execute(
        "INSERT INTO repositories (id, owner, name, url) VALUES (?, ?, ?, ?)",
        ("github:legacy/project", "legacy", "project", "https://github.com/legacy/project"),
    )
    conn.commit()
    conn.close()

    SqliteStore(str(database))
    with sqlite3.connect(database) as upgraded:
        assert upgraded.execute(
            "SELECT id FROM repositories"
        ).fetchone() == ("github:legacy/project",)
        assert upgraded.execute("PRAGMA foreign_keys").fetchone() == (0,)
        assert upgraded.execute(
            "SELECT version FROM awesome_collector_migrations ORDER BY version"
        ).fetchall() == [("0001",), ("0002",)]
        assert upgraded.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='discovery_run_stages'"
        ).fetchone() == ("discovery_run_stages",)

    SqliteStore(str(database))
    with sqlite3.connect(database) as reopened:
        assert reopened.execute(
            "SELECT COUNT(*) FROM awesome_collector_migrations"
        ).fetchone() == (2,)


def test_migration_0002_upgrades_database_at_0001_without_touching_runs(tmp_path):
    database = tmp_path / "at-0001.sqlite"
    store = SqliteStore(str(database))
    run = store.create_discovery_run("cli")
    store.finish_discovery_run(run["id"], "succeeded", {"processed_jobs": 3})

    # Simulate a database that stopped at migration 0001.
    conn = sqlite3.connect(database)
    conn.execute("DROP TABLE discovery_run_stages")
    conn.execute(
        "DELETE FROM awesome_collector_migrations WHERE version = '0002'"
    )
    conn.commit()
    conn.close()

    reopened = SqliteStore(str(database))
    with sqlite3.connect(database) as upgraded:
        assert upgraded.execute(
            "SELECT version FROM awesome_collector_migrations ORDER BY version"
        ).fetchall() == [("0001",), ("0002",)]
    preserved = reopened.get_discovery_run(run["id"])
    assert preserved["status"] == "succeeded"
    assert preserved["stats"] == {"processed_jobs": 3}
    assert reopened.get_run_stages(run["id"]) == {}


def test_migration_connection_enables_foreign_keys(tmp_path):
    store = SqliteStore(str(tmp_path / "fk.sqlite"))
    with store._get_connection() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_cli_keeps_legacy_commands_and_registers_nested_groups():
    result = CliRunner().invoke(cli, ["--help"])

    assert result.exit_code == 0
    for command in (
        "collect", "collect-from", "discover", "sync", "update", "validate",
        "score", "generate", "report", "diff", "export", "trending",
        "sources", "parse", "keywords", "queue",
    ):
        assert command in result.output


def test_intelligence_report_json_is_machine_readable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli, ["report", "--discovery", "--keywords", "--format", "json"]
    )

    assert result.exit_code == 0
    data = json.loads(result.output)
    assert set(data) == {"latest_run", "sources", "scans", "documents", "keywords", "queue"}


def test_markdown_parser_preserves_occurrences_and_ignores_code():
    content = FIXTURE.read_text(encoding="utf-8")
    document = ParsedDocument(
        source_id="github:source/awesome-ai",
        revision_id="revision",
        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
        path="README.md",
        content=content,
    )
    parsed = parse_document(document)

    assert len(parsed.entries) == 11
    assert len({entry["canonical_target_id"] for entry in parsed.entries}) == 10
    assert all("awesome-injected" not in entry["canonical_url"] for entry in parsed.entries)
    assert any(entry["anchor_text"] == "Knowledge Graph Toolkit" for entry in parsed.entries)
    assert any(entry["heading_path"] == ["Awesome AI and Data Infrastructure",
                                        "Machine Learning", "Vector Databases"]
               for entry in parsed.entries)
    assert not any("fake term extractor" in item["evidence_text"]
                   for item in parsed.evidence)
    assert parse_document(document).entries == parsed.entries


def test_source_discovery_is_idempotent_and_does_not_promote_projects(tmp_path):
    store = SqliteStore(str(tmp_path / "sources.sqlite"))
    client = FixtureGithub()
    repo = client.get_repository("example", "awesome-ai")
    for _ in range(2):
        run = store.create_discovery_run()
        discoverer = AwesomeSourceDiscoverer(client, store)
        discoverer.discover(run["id"], ["github:example/awesome-ai"], [], [])

    confidence, _ = classify_source({
        "name": "regular-project",
        "description": "Useful project",
        "topics": [],
    })
    assert confidence == 0
    awesome_confidence, _ = classify_source({
        "name": "awesome-ai",
        "language": "Markdown",
        "description": "A curated collection of AI projects",
        "topics": [],
    })
    assert awesome_confidence >= 0.7
    with store._get_connection() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM awesome_sources WHERE id = 'github:example/awesome-ai'"
        ).fetchone()[0] == 1
    assert repo["name"] == "awesome-ai"


PROJECT_README = b"""# Awesome Foo

An awesome little project for doing foo very well.

## Installation

Run the installer and then read the manual.

## Usage

Call the foo function from your own code.

## License

MIT. See the project repository for details: https://github.com/example/awesome-foo
"""


class ReadmeGateSearchClient(FixtureGithub):
    def __init__(self):
        super().__init__()
        self.readme_overrides[("example", "awesome-foo")] = PROJECT_README
        self.readme_overrides[("example", "awesome-missing")] = None

    def search_repositories(self, query, per_page=100, page=1):
        if page != 1:
            return {"items": []}
        base = {
            "description": "A curated list of resources",
            "language": "Markdown",
            "topics": ["awesome-list"],
            "default_branch": "main",
        }
        return {"items": [
            {**base, "owner": {"login": "example"}, "name": "awesome-list",
             "full_name": "example/awesome-list", "fork": False},
            {**base, "owner": {"login": "example"}, "name": "awesome-foo",
             "full_name": "example/awesome-foo", "fork": False},
            {**base, "owner": {"login": "example"}, "name": "awesome-missing",
             "full_name": "example/awesome-missing", "fork": False},
        ]}


def test_readme_validation_scores_curated_list_above_project_readme():
    curated = validate_readme(
        FIXTURE.read_text(encoding="utf-8"), "github:example/awesome-ai"
    )
    project = validate_readme(
        PROJECT_README.decode("utf-8"), "github:example/awesome-foo"
    )

    assert curated.score >= 0.5
    assert curated.distinct_repository_links >= 10
    assert curated.sections >= 6
    assert "readme_many_repository_links" in curated.evidence
    assert project.score < 0.5
    assert project.distinct_repository_links == 0


def test_discovery_rejects_metadata_passing_candidate_with_project_readme(tmp_path):
    store = SqliteStore(str(tmp_path / "readme-gate.sqlite"))
    client = ReadmeGateSearchClient()
    run = store.create_discovery_run()
    discoverer = AwesomeSourceDiscoverer(client, store)

    sources = discoverer.discover(run["id"], [], ["awesome in:name"], [])

    # awesome-foo looks like a source in metadata but its README is a
    # plain project README and is rejected; awesome-missing has no
    # readable README and fails open on its metadata classification.
    assert {source["id"] for source in sources} == {
        "github:example/awesome-list",
        "github:example/awesome-missing",
    }
    assert discoverer.readme_validation_stats == {
        "readme_validated": 1,
        "readme_rejected": 1,
        "readme_unavailable": 1,
    }
    by_id = {source["id"]: source for source in sources}
    assert "readme_validated" in by_id["github:example/awesome-list"]["evidence"]
    assert (
        "readme_unavailable"
        in by_id["github:example/awesome-missing"]["evidence"]
    )
    assert not any(
        row["id"] == "github:example/awesome-foo"
        for row in store.list_awesome_sources(limit=10)
    )
    # Each candidate README was fetched exactly once despite the gate.
    assert sorted(client.readme_requests) == [
        ("example", "awesome-foo"),
        ("example", "awesome-list"),
        ("example", "awesome-missing"),
    ]


def test_discovery_readme_validation_can_be_disabled(tmp_path):
    store = SqliteStore(str(tmp_path / "readme-gate-off.sqlite"))
    client = ReadmeGateSearchClient()
    run = store.create_discovery_run()
    discoverer = AwesomeSourceDiscoverer(
        client, store, SourceLimits(readme_validation_enabled=False)
    )

    sources = discoverer.discover(run["id"], [], ["awesome in:name"], [])

    assert {source["id"] for source in sources} == {
        "github:example/awesome-list",
        "github:example/awesome-foo",
        "github:example/awesome-missing",
    }
    assert client.readme_requests == []


def test_keyword_job_demotes_candidate_failing_readme_validation(tmp_path):
    config_dir = _write_pipeline_config(tmp_path)
    store = SqliteStore(str(tmp_path / "keyword-readme.sqlite"))
    run1 = store.create_discovery_run()
    source = _register_source(store, run1["id"])
    revision_id, _ = store.save_document_revision(
        source_id=source["id"],
        path="README.md",
        content_sha256="keyword-readme-content",
        content_path=str(tmp_path / "README.md"),
        byte_count=0,
    )
    keyword_id = store.save_keyword_evidence(
        "readme keyword",
        "Readme Keyword",
        {
            "source_id": source["id"],
            "revision_id": revision_id,
            "evidence_type": "heading",
            "evidence_text": "Readme Keyword",
        },
        run1["id"],
        0.8,
        {},
    )
    assert store.queue_keyword_job(
        keyword_id, '"readme keyword" in:name', run1["id"], run1["run_number"]
    )
    run2 = store.create_discovery_run()
    job = store.snapshot_eligible_keyword_jobs(run2["run_number"])[0]
    client = ReadmeGateSearchClient()
    pipeline = AwesomeIntelligencePipeline(
        store, client, str(config_dir), str(tmp_path / "data")
    )

    pipeline._execute_jobs(
        [job], run2["id"], {"failures": 0, "processed_jobs": 0}
    )

    with store._get_connection() as conn:
        kinds = {
            row["canonical_id"]: row["result_kind"]
            for row in conn.execute(
                "SELECT canonical_id, result_kind FROM search_results "
                "WHERE job_id = ?",
                (job["id"],),
            )
        }
    assert kinds["github:example/awesome-list"] == "awesome_source_candidate"
    assert kinds["github:example/awesome-foo"] == "repository_candidate"
    assert kinds["github:example/awesome-missing"] == "awesome_source_candidate"
    registered = {row["id"] for row in store.list_awesome_sources(limit=10)}
    assert "github:example/awesome-foo" not in registered
    assert "github:example/awesome-list" in registered


def test_recursive_candidate_failing_readme_validation_is_not_registered(tmp_path):
    config_dir = _write_pipeline_config(tmp_path)
    store = SqliteStore(str(tmp_path / "recursive-readme.sqlite"))
    run = store.create_discovery_run()
    client = FixtureGithub()
    client.readme_overrides[("example", "awesome-foo")] = PROJECT_README
    pipeline = AwesomeIntelligencePipeline(
        store, client, str(config_dir), str(tmp_path / "data")
    )
    stats: dict[str, object] = {
        "failures": 0,
        "repositories_enriched": 0,
        "repositories_scored": 0,
    }
    entries = [{
        "canonical_target_id": "github:example/awesome-foo",
        "source_id": "github:example/awesome-ai",
        "heading_path": ["Tools"],
    }]

    pipeline._persist_repository_entries(entries, run["id"], stats)

    # The repository itself is still enriched and saved; only the
    # Awesome-source registration is withheld.
    assert store.get_repository("github:example/awesome-foo") is not None
    assert store.list_awesome_sources(limit=10) == []
    assert ("example", "awesome-foo") in client.readme_requests


class ForkSearchClient(FixtureGithub):
    def search_repositories(self, query, per_page=100, page=1):
        if page != 1:
            return {"items": []}
        metadata = {
            "name": "awesome-ai",
            "description": "A curated list of AI projects",
            "language": "Markdown",
            "topics": ["awesome-list"],
            "default_branch": "main",
        }
        return {"items": [
            {
                **metadata,
                "owner": {"login": "forker"},
                "full_name": "forker/awesome-ai",
                "fork": True,
                "parent": {
                    **metadata,
                    "owner": {"login": "upstream"},
                    "full_name": "upstream/awesome-ai",
                },
            },
            {
                **metadata,
                "owner": {"login": "upstream"},
                "full_name": "upstream/awesome-ai",
                "fork": False,
            },
        ]}


def test_source_discovery_collapses_forks_into_upstream_identity(tmp_path):
    store = SqliteStore(str(tmp_path / "forks.sqlite"))
    run = store.create_discovery_run()
    discoverer = AwesomeSourceDiscoverer(
        ForkSearchClient(), store, SourceLimits(max_sources_per_run=10)
    )

    sources = discoverer.discover(run["id"], [], ["awesome in:name"], [])

    assert [source["id"] for source in sources] == ["github:upstream/awesome-ai"]
    assert sources[0]["repository"]["name"] == "awesome-ai"
    assert sources[0]["repository"]["default_branch"] == "main"
    assert [row["id"] for row in store.list_awesome_sources(limit=10)] == [
        "github:upstream/awesome-ai"
    ]


def test_keyword_search_collapses_forks_and_deduplicates_results(tmp_path):
    config_dir = _write_pipeline_config(tmp_path)
    store = SqliteStore(str(tmp_path / "keyword-forks.sqlite"))
    run1 = store.create_discovery_run()
    source = _register_source(store, run1["id"])
    revision_id, _ = store.save_document_revision(
        source_id=source["id"],
        path="README.md",
        content_sha256="keyword-fork-content",
        content_path=str(tmp_path / "README.md"),
        byte_count=0,
    )
    keyword_id = store.save_keyword_evidence(
        "forked keyword",
        "Forked Keyword",
        {
            "source_id": source["id"],
            "revision_id": revision_id,
            "evidence_type": "heading",
            "evidence_text": "Forked Keyword",
        },
        run1["id"],
        0.8,
        {},
    )
    query = '"forked keyword" in:name'
    assert store.queue_keyword_job(
        keyword_id, query, run1["id"], run1["run_number"]
    )
    run2 = store.create_discovery_run()
    job = store.snapshot_eligible_keyword_jobs(run2["run_number"])[0]
    pipeline = AwesomeIntelligencePipeline(
        store,
        ForkSearchClient(),
        str(config_dir),
        str(tmp_path / "data"),
    )

    pipeline._execute_jobs(
        [job], run2["id"], {"failures": 0, "processed_jobs": 0}
    )

    with store._get_connection() as conn:
        rows = conn.execute(
            "SELECT canonical_id FROM search_results WHERE job_id = ?",
            (job["id"],),
        ).fetchall()
        persisted_job = conn.execute(
            "SELECT status, result_count FROM keyword_search_jobs WHERE id = ?",
            (job["id"],),
        ).fetchone()
    assert [row["canonical_id"] for row in rows] == ["github:upstream/awesome-ai"]
    assert persisted_job["status"] == "succeeded"
    assert persisted_job["result_count"] == 1


def test_fetch_incremental_change_and_failure_preserves_last_revision(tmp_path):
    store = SqliteStore(str(tmp_path / "fetch.sqlite"))
    client = FixtureGithub()
    run1 = store.create_discovery_run()
    source = _register_source(store, run1["id"])
    fetcher = MarkdownFetcher(
        client,
        store,
        str(tmp_path / "cache"),
        SourceLimits(max_file_bytes=1_000_000),
    )

    first = fetcher.scan(source, run1["id"])
    first_revision = store.get_current_revision_metadata(source["id"], "README.md")
    assert first["files_changed"] == 1
    assert first_revision

    run2 = store.create_discovery_run()
    client.blob_sha = "blob-1b"
    unchanged = fetcher.scan(source, run2["id"])
    assert unchanged["files_unchanged"] == 1
    assert store.get_current_revision_metadata(source["id"], "README.md")["id"] == (
        first_revision["id"]
    )
    assert store.get_current_blob_sha(source["id"], "README.md") == "blob-1b"
    assert client.content_requests == 2

    run3 = store.create_discovery_run()
    skipped = fetcher.scan(source, run3["id"])
    assert skipped["files_unchanged"] == 1
    assert client.content_requests == 2

    client.blob_sha = "blob-2"
    client.content += b"\nNew revision.\n"
    run4 = store.create_discovery_run()
    changed = fetcher.scan(source, run4["id"])
    second_revision = store.get_current_revision_metadata(source["id"], "README.md")
    assert changed["files_changed"] == 1
    assert second_revision["id"] != first_revision["id"]

    client.blob_sha = "blob-3"
    client.fail_content = True
    run5 = store.create_discovery_run()
    failed = fetcher.scan(source, run5["id"])
    assert failed["failures"] == 1
    assert store.get_current_revision_metadata(source["id"], "README.md")["id"] == (
        second_revision["id"]
    )
    persisted_source = store.list_awesome_sources(limit=1)[0]
    assert persisted_source["status"] == "retry_wait"
    assert persisted_source["failure_count"] == 1
    assert persisted_source["next_scan_at"]


def test_source_file_size_limit_is_enforced(tmp_path):
    store = SqliteStore(str(tmp_path / "limit.sqlite"))
    client = FixtureGithub()
    run = store.create_discovery_run()
    source = _register_source(store, run["id"])
    fetcher = MarkdownFetcher(
        client, store, str(tmp_path / "cache"), SourceLimits(max_file_bytes=10)
    )

    report = fetcher.scan(source, run["id"])

    assert report["failures"] == 1
    assert client.content_requests == 0


def test_cache_budget_rejects_new_revision_without_persisting_it(tmp_path):
    store = SqliteStore(str(tmp_path / "cache-limit.sqlite"))
    client = FixtureGithub()
    run = store.create_discovery_run()
    source = _register_source(store, run["id"])
    fetcher = MarkdownFetcher(
        client,
        store,
        str(tmp_path / "cache"),
        SourceLimits(max_file_bytes=1_000_000, max_cache_bytes=10),
    )

    report = fetcher.scan(source, run["id"])

    assert report["failures"] == 1
    assert "cache byte budget" in report["errors"][0]
    assert store.get_current_revision_metadata(source["id"], "README.md") is None


def test_github_api_redirect_is_not_followed(monkeypatch):
    requests = []

    def redirect_to_unapproved_host(request):
        requests.append(request)
        return httpx.Response(
            302,
            headers={"Location": "https://example.invalid/collect"},
            request=request,
        )

    client = GitHubClient()
    client._client.close()
    client._client = httpx.Client(
        base_url=client.BASE_URL,
        transport=httpx.MockTransport(redirect_to_unapproved_host),
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            client.get("/repos/example/awesome")
        assert len(requests) == 1
        assert requests[0].url.host == "api.github.com"
    finally:
        client.close()


def test_github_api_retries_transient_errors(monkeypatch):
    requests = []

    def retry_once(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    monkeypatch.setattr("src.github.client.time.sleep", lambda _delay: None)
    client = GitHubClient()
    client._client.close()
    client._client = httpx.Client(
        base_url=client.BASE_URL,
        transport=httpx.MockTransport(retry_once),
    )
    try:
        assert client.get("/rate_limit") == {"ok": True}
        assert len(requests) == 2
    finally:
        client.close()


def test_github_api_respects_retry_after(monkeypatch):
    requests = []
    delays = []

    def rate_limit_once(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                429, headers={"Retry-After": "3"}, request=request
            )
        return httpx.Response(200, json={"ok": True}, request=request)

    monkeypatch.setattr("src.github.client.time.sleep", delays.append)
    client = GitHubClient()
    client._client.close()
    client._client = httpx.Client(
        base_url=client.BASE_URL,
        transport=httpx.MockTransport(rate_limit_once),
    )
    try:
        assert client.get("/rate_limit") == {"ok": True}
        assert delays == [3.0]
        assert len(requests) == 2
    finally:
        client.close()


def test_keyword_normalization_and_scoring_are_deterministic():
    evidence = [
        {
            "source_id": f"github:source-{index}/awesome",
            "revision_id": f"revision-{index}",
            "evidence_type": "heading",
            "evidence_text": "Café Vector Databases",
            "line_start": index,
            "line_end": index,
        }
        for index in range(2)
    ]

    assert normalize_keyword("  Café   VECTOR Databases ") == "café vector databases"
    candidates = extract_candidates(evidence, stopwords={"café"}, max_tokens=3)
    repeated = extract_candidates(evidence, stopwords={"café"}, max_tokens=3)
    assert candidates == repeated
    assert any(candidate.normalized_term == "vector databases" for candidate in candidates)
    assert not any(candidate.normalized_term == "café" for candidate in candidates)
    vector_databases = next(
        candidate for candidate in candidates
        if candidate.normalized_term == "vector databases"
    )
    assert vector_databases.score_breakdown["source_diversity"] == 2 / 3
    assert "noise_penalty" in vector_databases.score_breakdown


def test_queue_run_gate_and_no_result_cooldown_survive_store_reopen(tmp_path):
    database = tmp_path / "queue.sqlite"
    store = SqliteStore(str(database))
    run1 = store.create_discovery_run()
    source = _register_source(store, run1["id"])
    revision_id, _ = store.save_document_revision(
        source_id=source["id"],
        path="README.md",
        content_sha256="content-hash",
        content_path=str(tmp_path / "README.md"),
        byte_count=0,
    )
    keyword_id = store.save_keyword_evidence(
        "vector search",
        "Vector Search",
        {
            "source_id": source["id"],
            "revision_id": revision_id,
            "evidence_type": "heading",
            "evidence_text": "Vector Search",
            "line_start": 1,
            "line_end": 1,
        },
        run1["id"],
        0.8,
        {"source_diversity": 0.5},
    )
    assert store.add_keyword_alias("vector search", "vector-search", "variant")
    assert not store.add_keyword_alias("vector search", "vector-search", "variant")
    assert store.queue_keyword_job(
        keyword_id, '"vector search" in:name', run1["id"], run1["run_number"]
    )
    assert store.snapshot_eligible_keyword_jobs(run1["run_number"]) == []

    reopened = SqliteStore(str(database))
    run2 = reopened.create_discovery_run()
    eligible = reopened.snapshot_eligible_keyword_jobs(run2["run_number"])
    assert len(eligible) == 1
    assert reopened.start_keyword_job(eligible[0]["id"])
    reopened.finish_keyword_job(eligible[0]["id"], run2["id"], [])
    assert reopened.list_keyword_terms(limit=1)[0]["status"] == "cooldown"

    run3 = reopened.create_discovery_run()
    assert not reopened.queue_keyword_job(
        keyword_id, '"vector search" in:name', run3["id"], run3["run_number"]
    )
    with reopened._get_connection() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM keyword_search_jobs"
        ).fetchone()[0] == 1


def test_retry_schedule_persists_until_due_after_reopening(tmp_path):
    database = tmp_path / "retry.sqlite"
    store = SqliteStore(str(database))
    run1 = store.create_discovery_run()
    source = _register_source(store, run1["id"])
    revision_id, _ = store.save_document_revision(
        source_id=source["id"],
        path="README.md",
        content_sha256="retry-content",
        content_path=str(tmp_path / "retry.md"),
        byte_count=0,
    )
    keyword_id = store.save_keyword_evidence(
        "distributed systems",
        "Distributed Systems",
        {
            "source_id": source["id"],
            "revision_id": revision_id,
            "evidence_type": "heading",
            "evidence_text": "Distributed Systems",
        },
        run1["id"],
        0.8,
        {},
    )
    store.queue_keyword_job(
        keyword_id,
        "distributed systems",
        run1["id"],
        run1["run_number"],
        max_attempts=3,
    )
    reopened = SqliteStore(str(database))
    run2 = reopened.create_discovery_run()
    job = reopened.snapshot_eligible_keyword_jobs(run2["run_number"])[0]
    assert reopened.start_keyword_job(job["id"])
    reopened.retry_keyword_job(job, "temporary API failure")

    next_store = SqliteStore(str(database))
    run3 = next_store.create_discovery_run()
    assert next_store.snapshot_eligible_keyword_jobs(run3["run_number"]) == []
    with next_store._get_connection() as conn:
        conn.execute(
            """UPDATE keyword_search_jobs SET next_attempt_at = ?
               WHERE id = ?""",
            ("2000-01-01T00:00:00Z", job["id"]),
        )
        conn.commit()
    run4 = next_store.create_discovery_run()
    assert len(next_store.snapshot_eligible_keyword_jobs(run4["run_number"])) == 1


def test_two_run_pipeline_queues_then_executes_persisted_keyword_jobs(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(PROJECT_ROOT / "config/categories.yml", config_dir / "categories.yml")
    stopwords_path = config_dir / "stopwords.txt"
    stopwords_path.write_text("click\nhere\n", encoding="utf-8")
    (config_dir / "source-discovery.yml").write_text(
        """source_discovery:
  seeds:
    - github:example/awesome-ai
    - github:example/awesome-data
  search_queries: []
  topics: []
  limits:
    max_sources_per_run: 2
    max_files_per_source: 2
    max_file_bytes: 1000000
    max_total_bytes_per_source: 2000000
    max_total_bytes_per_run: 4000000
    min_confidence: 0.7
""",
        encoding="utf-8",
    )
    (config_dir / "keyword-discovery.yml").write_text(
        f"""keyword_discovery:
  stopwords_file: {json.dumps(str(stopwords_path))}
  max_tokens: 4
  qualification:
    min_independent_sources: 2
    min_evidence_count: 3
  search:
    templates:
      - '"{{keyword}}" in:name'
    max_queries_per_keyword: 1
    max_jobs_per_run: 2
    max_results_per_query: 5
""",
        encoding="utf-8",
    )
    database = tmp_path / "persistent.sqlite"
    client = FixtureGithub()
    first_store = SqliteStore(str(database))
    first_pipeline = AwesomeIntelligencePipeline(
        first_store, client, str(config_dir), str(tmp_path / "data")
    )

    run1 = first_pipeline.run()
    assert run1["run_number"] == 1
    assert client.searches == []
    with first_store._get_connection() as conn:
        jobs = conn.execute(
            """SELECT id, keyword_id, query_text, created_run_number,
                      available_after_run_number, origin_source_id
               FROM keyword_search_jobs"""
        ).fetchall()
        assert jobs
        assert all(row["created_run_number"] == 1 for row in jobs)
        assert all(row["available_after_run_number"] >= 2 for row in jobs)
        assert conn.execute("SELECT COUNT(*) FROM search_results").fetchone()[0] == 0
        taxonomy_count = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]

    second_store = SqliteStore(str(database))
    second_pipeline = AwesomeIntelligencePipeline(
        second_store, client, str(config_dir), str(tmp_path / "data")
    )
    run2 = second_pipeline.run()

    assert run2["run_number"] == 2
    assert client.searches
    with second_store._get_connection() as conn:
        persisted = conn.execute(
            """SELECT r.job_id, r.discovery_run_id, r.source_id, r.canonical_id,
                      j.query_text, j.keyword_id
               FROM search_results r JOIN keyword_search_jobs j ON j.id = r.job_id"""
        ).fetchall()
        assert len(persisted) == len(jobs)
        assert all(row["discovery_run_id"] == "run-000002" for row in persisted)
        assert all(row["source_id"] for row in persisted)
        assert all(row["query_text"] for row in persisted)
        assert all(row["keyword_id"] for row in persisted)
        assert conn.execute("SELECT COUNT(*) FROM source_entries").fetchone()[0] == 22
        assert conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == taxonomy_count

    run3 = second_pipeline.run()
    assert run3["run_number"] == 3
    with second_store._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM source_entries").fetchone()[0] == 22
        assert conn.execute(
            """SELECT COUNT(*) FROM search_results"""
        ).fetchone()[0] >= len(jobs)
        assert conn.execute(
            """SELECT COUNT(*) FROM (
                 SELECT job_id, canonical_id FROM search_results
                 GROUP BY job_id, canonical_id
               )"""
        ).fetchone()[0] == conn.execute(
            "SELECT COUNT(*) FROM search_results"
        ).fetchone()[0]


def _write_pipeline_config(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    shutil.copy(PROJECT_ROOT / "config/categories.yml", config_dir / "categories.yml")
    stopwords_path = config_dir / "stopwords.txt"
    stopwords_path.write_text("click\nhere\n", encoding="utf-8")
    (config_dir / "source-discovery.yml").write_text(
        """source_discovery:
  seeds:
    - github:example/awesome-ai
    - github:example/awesome-data
  search_queries: []
  topics: []
  limits:
    max_sources_per_run: 2
    max_files_per_source: 2
    max_file_bytes: 1000000
    max_total_bytes_per_source: 2000000
    max_total_bytes_per_run: 4000000
    max_search_pages: 1
    max_failure_count: 5
    rescan_interval_days: 7
    min_confidence: 0.7
""",
        encoding="utf-8",
    )
    (config_dir / "keyword-discovery.yml").write_text(
        f"""keyword_discovery:
  stopwords_file: {json.dumps(str(stopwords_path))}
  max_tokens: 4
  qualification:
    min_independent_sources: 2
    min_evidence_count: 3
  search:
    templates:
      - '"{{keyword}}" in:name'
    max_queries_per_keyword: 1
    max_jobs_per_run: 2
    max_results_per_query: 5
    max_retries: 2
    no_result_cooldown_days: 14
""",
        encoding="utf-8",
    )
    return config_dir


def test_markdown_nested_lists_and_line_ranges():
    fixture = PROJECT_ROOT / "tests/fixtures/awesome_lists/README-nested.md"
    content = fixture.read_text(encoding="utf-8")
    parsed = parse_document(
        ParsedDocument(
            source_id="github:example/awesome-nested",
            revision_id="revision-nested",
            content_sha256=hashlib.sha256(content.encode()).hexdigest(),
            path=fixture.name,
            content=content,
        )
    )

    entries = {entry["canonical_target_id"]: entry for entry in parsed.entries}
    assert set(entries) == {
        "github:example/top-level",
        "github:example/nested-one",
        "github:example/nested-two",
        "github:example/nested-three",
        "github:example/table-nested",
    }
    for target, line in (
        ("github:example/top-level", 5),
        ("github:example/nested-one", 6),
        ("github:example/nested-two", 7),
        ("github:example/nested-three", 8),
        ("github:example/table-nested", 14),
    ):
        assert entries[target]["line_start"] == line
        assert entries[target]["line_end"] == line
    assert entries["github:example/nested-three"]["heading_path"] == [
        "Nested List Fixture", "Level Two",
    ]
    assert entries["github:example/table-nested"]["heading_path"] == [
        "Nested List Fixture", "Level Two", "Level Three",
    ]
    assert entries["github:example/table-nested"]["description"] == (
        "Table description for nested fixture"
    )
    assert not any(
        entry["canonical_target_id"] in {
            "github:example/code-fence", "github:example/inline-code",
        }
        for entry in parsed.entries
    )


def test_relative_links_resolve_against_document_path():
    fixture = PROJECT_ROOT / "tests/fixtures/awesome_lists/README-relative.md"
    content = fixture.read_text(encoding="utf-8")
    parsed = parse_document(
        ParsedDocument(
            source_id="github:example/awesome-ai",
            revision_id="revision-relative",
            content_sha256=hashlib.sha256(content.encode()).hexdigest(),
            path="docs/lists/ai.md",
            content=content,
        )
    )

    assert [entry["canonical_target_id"] for entry in parsed.entries] == [
        "github:other/project",
        "github:example/awesome-ai",
        "github:encoded/project",
        "github:third/project",
        "github:fourth/project",
        "github:ref/project",
        "github:table/project",
    ]
    assert parsed.diagnostics["relative_entries"] == 7
    table_entry = parsed.entries[-1]
    assert table_entry["description"] == "Table-cell relative link"


def test_relative_link_resolution_depends_on_document_depth():
    content = "- [Other](../../../other/project) — Depth dependent link.\n"

    def parse_at(path):
        return parse_document(
            ParsedDocument(
                source_id="github:example/awesome-ai",
                revision_id="revision-depth",
                content_sha256=hashlib.sha256(content.encode()).hexdigest(),
                path=path,
                content=content,
            )
        )

    # From docs/ three "../" reach the host root and land on other/project;
    # from docs/lists/ the same link stops one segment short (owner/other/
    # project), which is not a repository path.
    assert parse_at("docs/README.md").entries[0]["canonical_target_id"] == (
        "github:other/project"
    )
    assert parse_at("docs/lists/ai.md").entries == []


class PagedSearchClient(FixtureGithub):
    def __init__(self):
        super().__init__()
        self.page_calls = []

    def search_repositories(self, query, per_page=100, page=1):
        self.page_calls.append((query, page, per_page))
        if page == 1:
            return {"items": [
                {
                    "owner": {"login": f"owner-{index}"},
                    "name": f"awesome-{index}",
                    "full_name": f"owner-{index}/awesome-{index}",
                    "html_url": f"https://github.com/owner-{index}/awesome-{index}",
                    "description": "A curated list of resources",
                    "language": "Markdown",
                    "topics": ["awesome-list"],
                }
                for index in range(3)
            ]}
        if page == 2:
            return {"items": [{
                "owner": {"login": "ordinary"},
                "name": "project",
                "full_name": "ordinary/project",
                "html_url": "https://github.com/ordinary/project",
                "description": "An ordinary project",
                "language": "Python",
                "topics": [],
            }]}
        return {"items": []}


def test_source_search_pagination_topics_and_false_positive_filter(tmp_path):
    store = SqliteStore(str(tmp_path / "paged.sqlite"))
    client = PagedSearchClient()
    run = store.create_discovery_run()
    discoverer = AwesomeSourceDiscoverer(
        client,
        store,
        SourceLimits(max_sources_per_run=3, max_search_pages=3),
    )

    sources = discoverer.discover(
        run["id"],
        seeds=[],
        search_queries=["awesome in:name", "topic:awesome-list"],
        topics=["curated-list"],
        method="all",
    )

    assert [page for _, page, _ in client.page_calls][:4] == [1, 2, 1, 2]
    assert {query for query, _, _ in client.page_calls} == {
        "awesome in:name", "topic:awesome-list", "topic:curated-list",
    }
    assert {source["id"] for source in sources} == {
        "github:owner-0/awesome-0",
        "github:owner-1/awesome-1",
        "github:owner-2/awesome-2",
    }
    assert len(sources) == 3
    assert store.list_awesome_sources(limit=10)[0]["is_seed"] == 0
    assert not any(
        row["id"] == "github:ordinary/project"
        for row in store.list_awesome_sources(limit=10)
    )


def test_source_retry_cap_disables_source_after_repeated_failures(tmp_path):
    store = SqliteStore(str(tmp_path / "retry-cap.sqlite"))
    client = FixtureGithub()
    client.fail_content = True
    fetcher = MarkdownFetcher(
        client,
        store,
        str(tmp_path / "cache"),
        SourceLimits(max_failure_count=2),
    )

    for _ in range(2):
        run = store.create_discovery_run()
        source = _register_source(store, run["id"])
        report = fetcher.scan(source, run["id"])
        assert report["status"] == "partial"

    persisted = store.list_awesome_sources(limit=1)[0]
    assert persisted["status"] == "disabled"
    assert persisted["failure_count"] == 2
    assert persisted["next_scan_at"] is None
    assert store.get_due_awesome_sources(limit=10) == []


class ConcurrentFixtureGithub(FixtureGithub):
    """Client whose get_repository only unblocks when two calls overlap."""

    def __init__(self):
        super().__init__()
        self._inflight_lock = threading.Lock()
        self._inflight = 0
        self.max_inflight = 0
        self._barrier = threading.Barrier(2)

    def get_repository(self, owner, name):
        with self._inflight_lock:
            self._inflight += 1
            self.max_inflight = max(self.max_inflight, self._inflight)
        try:
            try:
                self._barrier.wait(timeout=3)
            except threading.BrokenBarrierError:
                pass
            return super().get_repository(owner, name)
        finally:
            with self._inflight_lock:
                self._inflight -= 1


def test_scan_many_runs_sources_concurrently_up_to_limit(tmp_path):
    store = SqliteStore(str(tmp_path / "parallel.sqlite"))
    run = store.create_discovery_run()
    sources = [
        _register_source(store, run["id"], f"github:example/awesome-{suffix}")
        for suffix in ("a", "b", "c", "d")
    ]
    client = ConcurrentFixtureGithub()
    fetcher = MarkdownFetcher(
        client,
        store,
        str(tmp_path / "cache"),
        SourceLimits(max_concurrency=2),
    )

    reports = fetcher.scan_many(sources, run["id"])

    assert [report["source_id"] for report in reports] == [
        source["id"] for source in sources
    ]
    assert all(report["status"] == "succeeded" for report in reports)
    assert all(report["files_changed"] == 1 for report in reports)
    assert client.max_inflight == 2


def test_scan_many_never_exceeds_run_byte_budget(tmp_path):
    store = SqliteStore(str(tmp_path / "parallel-budget.sqlite"))
    run = store.create_discovery_run()
    sources = [
        _register_source(store, run["id"], f"github:example/awesome-{suffix}")
        for suffix in ("a", "b")
    ]
    client = FixtureGithub()
    fetcher = MarkdownFetcher(
        client,
        store,
        str(tmp_path / "cache"),
        SourceLimits(max_concurrency=2, max_total_bytes_per_source=10_000_000),
    )
    budget = len(client.content) + 10

    reports = fetcher.scan_many(
        sources, run["id"], remaining_total_bytes=budget
    )

    assert sum(report["bytes_fetched"] for report in reports) <= budget
    assert sum(report["files_changed"] for report in reports) == 1
    assert sum(
        int(report["budget_exhausted"]) for report in reports
    ) == 1


def test_pipeline_fetch_uses_configured_concurrency(tmp_path):
    config_dir = _write_pipeline_config(tmp_path)
    config_path = config_dir / "source-discovery.yml"
    config_path.write_text(
        config_path.read_text().replace(
            "rescan_interval_days: 7",
            "rescan_interval_days: 7\n    max_concurrency: 2",
        ),
        encoding="utf-8",
    )
    store = SqliteStore(str(tmp_path / "pipeline-parallel.sqlite"))
    pipeline = AwesomeIntelligencePipeline(
        store, TrackingGithub(), str(config_dir), str(tmp_path / "data")
    )

    result = pipeline.run()

    assert result["summary"]["sources_scanned"] == 2
    assert result["summary"]["entries"] == 22
    assert store.get_discovery_run("run-000001")["status"] == "succeeded"
    stages = store.get_run_stages("run-000001")
    assert set(
        stages["fetch"]["cursor"]["completed_source_ids"]
    ) == {
        "github:example/awesome-ai",
        "github:example/awesome-data",
    }


class CliSyncGithub(FixtureGithub):
    def close(self):
        pass

    def get_topics(self, owner, name):
        return ["awesome-list"] if name.startswith("awesome") else []

    def get_license(self, owner, name):
        return {"license": {"key": "mit"}}

    def get_contributors(self, owner, name, per_page=100):
        return [{}]


def _legacy_repository(client):
    data = client.get_repository("legacy", "project")
    data.update({
        "stargazers_count": 12,
        "forks_count": 1,
        "open_issues_count": 0,
        "created_at": "2020-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "pushed_at": "2026-01-01T00:00:00Z",
    })
    return data


def test_cli_sync_runs_intelligence_and_legacy_collection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_pipeline_config(tmp_path)
    client = CliSyncGithub()
    monkeypatch.setattr("src.main._get_github_client", lambda token: client)
    monkeypatch.setattr(
        "src.discovery.DiscoveryEngine.discover_all",
        lambda self, *args, **kwargs: [
            {"repository": _legacy_repository(client)}
        ],
    )
    runner = CliRunner()

    first = runner.invoke(cli, ["sync"])
    assert first.exit_code == 0, f"{first.output}\n{first.exception!r}"
    first_output = json.loads(first.output)
    assert first_output["intelligence"]["run_number"] == 1
    assert first_output["intelligence"]["summary"]["sources_scanned"] == 2
    assert first_output["collection"]["collected"] == 1
    assert first_output["collection"]["dry_run"] is False

    database = tmp_path / "data" / "database" / "awesome.sqlite"
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        jobs = conn.execute(
            """SELECT created_run_number, available_after_run_number
               FROM keyword_search_jobs"""
        ).fetchall()
        assert jobs
        assert all(row["created_run_number"] == 1 for row in jobs)
        assert all(row["available_after_run_number"] >= 2 for row in jobs)
        assert conn.execute("SELECT COUNT(*) FROM source_entries").fetchone()[0] > 0
        assert conn.execute(
            "SELECT COUNT(*) FROM repositories WHERE id = 'github:legacy/project'"
        ).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM search_results").fetchone()[0] == 0

    second = runner.invoke(cli, ["sync"])
    assert second.exit_code == 0, f"{second.output}\n{second.exception!r}"
    second_output = json.loads(second.output)
    assert second_output["intelligence"]["run_number"] == 2
    assert second_output["intelligence"]["summary"]["processed_jobs"] >= 1
    assert client.searches
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM search_results").fetchone()[0] >= 1


def test_legacy_collect_cli_options_and_json_output(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(PROJECT_ROOT / "config/categories.yml", config_dir / "categories.yml")
    client = CliSyncGithub()
    monkeypatch.setattr("src.main._get_github_client", lambda token: client)
    monkeypatch.setattr(
        "src.discovery.DiscoveryEngine.discover_all",
        lambda self, *args, **kwargs: [
            {"repository": _legacy_repository(client)}
        ],
    )
    runner = CliRunner()

    help_result = runner.invoke(cli, ["collect", "--help"])
    assert help_result.exit_code == 0
    for option in ("--category", "--github-token", "--dry-run"):
        assert option in help_result.output

    result = runner.invoke(cli, ["collect", "--dry-run"])
    assert result.exit_code == 0, f"{result.output}\n{result.exception!r}"
    output = json.loads(result.output)
    assert output["dry_run"] is True
    assert output["collected"] == 1
    assert set(output) >= {
        "collected", "duplicates_merged", "new", "categorized",
        "collected_at", "category", "dry_run",
    }


def test_database_backup_and_restore_preserves_queue_state(tmp_path):
    live = tmp_path / "live.sqlite"
    store = SqliteStore(str(live))
    run1 = store.create_discovery_run()
    source = _register_source(store, run1["id"])
    revision_id, _ = store.save_document_revision(
        source_id=source["id"],
        path="README.md",
        content_sha256="backup-content",
        content_path=str(tmp_path / "README.md"),
        byte_count=0,
    )
    keyword_id = store.save_keyword_evidence(
        "backup queue",
        "Backup Queue",
        {
            "source_id": source["id"],
            "revision_id": revision_id,
            "evidence_type": "heading",
            "evidence_text": "Backup Queue",
        },
        run1["id"],
        0.8,
        {},
    )
    assert store.queue_keyword_job(
        keyword_id, '"backup queue" in:name', run1["id"], run1["run_number"]
    )

    backup = tmp_path / "backup.sqlite"
    with sqlite3.connect(live) as source_conn, sqlite3.connect(backup) as dest_conn:
        source_conn.backup(dest_conn)

    restored = SqliteStore(str(backup))
    assert restored.get_discovery_run(run1["id"])["status"] == "running"
    run2 = restored.create_discovery_run()
    assert run2["run_number"] == 2
    eligible = restored.snapshot_eligible_keyword_jobs(run2["run_number"])
    assert len(eligible) == 1
    assert eligible[0]["query_text"] == '"backup queue" in:name'


def test_workflows_persist_database_and_serialize_state():
    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "data/database/" in gitignore
    assert "!data/database/awesome.sqlite" not in gitignore

    for name in ("daily.yml", "weekly-maintenance.yml", "manual.yml"):
        workflow = (PROJECT_ROOT / ".github" / "workflows" / name).read_text(
            encoding="utf-8"
        )
        assert "group: awesome-collector-state" in workflow
        assert "cancel-in-progress: false" in workflow
        assert "git add data docs" in workflow
        assert "bash .github/scripts/restore-database.sh" in workflow
        assert "actions/upload-artifact@v4" in workflow
        assert "name: awesome-sqlite" in workflow
        assert (
            "git rm -f --cached --ignore-unmatch data/database/awesome.sqlite"
            in workflow
        )

    daily = (PROJECT_ROOT / ".github" / "workflows" / "daily.yml").read_text(
        encoding="utf-8"
    )
    assert "python -m src.main sync" in daily
    assert "GITHUB_STEP_SUMMARY" in daily

    restore_script = (
        PROJECT_ROOT / ".github" / "scripts" / "restore-database.sh"
    ).read_text(encoding="utf-8")
    assert "gh run download" in restore_script
    assert "checked-in bootstrap database" in restore_script


def test_per_keyword_cooldown_gates_requalification(tmp_path):
    store = SqliteStore(str(tmp_path / "keyword-cooldown.sqlite"))
    run1 = store.create_discovery_run()
    source = _register_source(store, run1["id"])
    revision_id, _ = store.save_document_revision(
        source_id=source["id"],
        path="README.md",
        content_sha256="keyword-cooldown",
        content_path=str(tmp_path / "README.md"),
        byte_count=0,
    )
    keyword_id = store.save_keyword_evidence(
        "kernel scheduling",
        "Kernel Scheduling",
        {
            "source_id": source["id"],
            "revision_id": revision_id,
            "evidence_type": "heading",
            "evidence_text": "Kernel Scheduling",
        },
        run1["id"],
        0.8,
        {},
    )
    store.set_keyword_status("kernel scheduling", "cooldown")

    assert store.get_qualifying_keywords(
        min_sources=1, min_evidence=1, keyword_cooldown_days=0
    )
    assert store.get_qualifying_keywords(
        min_sources=1, min_evidence=1, keyword_cooldown_days=30
    ) == []

    with store._get_connection() as conn:
        conn.execute(
            "UPDATE keyword_terms SET updated_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00Z", keyword_id),
        )
        conn.commit()
    assert store.get_qualifying_keywords(
        min_sources=1, min_evidence=1, keyword_cooldown_days=30
    )


def test_resume_ignores_older_running_run_after_newer_run_exists(tmp_path):
    store = SqliteStore(str(tmp_path / "resume-ordering.sqlite"))
    older = store.create_discovery_run()
    newer = store.create_discovery_run()
    store.finish_discovery_run(newer["id"], "succeeded", {})

    assert older["run_number"] == 1
    assert store.get_resumable_discovery_run() is None
    assert store.create_discovery_run()["run_number"] == 3


def test_sync_resume_reuses_interrupted_run_number(tmp_path):
    config_dir = _write_pipeline_config(tmp_path)
    client = FixtureGithub()
    store = SqliteStore(str(tmp_path / "resume.sqlite"))
    interrupted = store.create_discovery_run("cli")
    pipeline = AwesomeIntelligencePipeline(
        store, client, str(config_dir), str(tmp_path / "data")
    )

    result = pipeline.run(trigger="cli", resume=True)

    assert result["resumed"] is True
    assert result["run_number"] == interrupted["run_number"] == 1
    assert store.get_resumable_discovery_run() is None
    assert store.get_discovery_run(interrupted["id"])["status"] == "succeeded"

    next_result = pipeline.run(trigger="cli", resume=True)
    assert next_result["resumed"] is False
    assert next_result["run_number"] == 2

    help_result = CliRunner().invoke(cli, ["sync", "--help"])
    assert help_result.exit_code == 0
    assert "--resume" in help_result.output


class TrackingGithub(FixtureGithub):
    """Fixture client that records calls and can simulate a hard crash."""

    def __init__(self):
        super().__init__()
        self.repo_calls = []
        self.paths = []
        self.crash_tree_for = None

    def get_repository(self, owner, name):
        self.repo_calls.append((owner, name))
        return super().get_repository(owner, name)

    def get(self, path, **kwargs):
        self.paths.append(path)
        if self.crash_tree_for and self.crash_tree_for in path:
            raise RuntimeError("simulated crash")
        return super().get(path, **kwargs)

    def tree_calls(self):
        return [p for p in self.paths if "/git/trees/" in p]

    def seed_repo_calls(self):
        return [
            call for call in self.repo_calls
            if call in {("example", "awesome-ai"), ("example", "awesome-data")}
        ]


def test_run_stage_checkpoint_lifecycle(tmp_path):
    store = SqliteStore(str(tmp_path / "stages.sqlite"))
    run = store.create_discovery_run()

    started = store.start_run_stage(run["id"], "jobs")
    assert started["status"] == "running"
    store.checkpoint_run_stage(
        run["id"], "jobs", {"processed_jobs": 1},
        {"processed_jobs": 1},
        cursor={"completed_job_ids": ["job-1"]},
    )
    checkpointed = store.get_run_stages(run["id"])["jobs"]
    assert checkpointed["stats"] == {"processed_jobs": 1}
    assert checkpointed["cursor"] == {"completed_job_ids": ["job-1"]}

    store.finish_run_stage(
        run["id"], "jobs", "succeeded", {"processed_jobs": 2},
        {"processed_jobs": 2},
    )
    # Starting a completed stage must not reopen it.
    again = store.start_run_stage(run["id"], "jobs")
    assert again["status"] == "succeeded"

    with pytest.raises(ValueError):
        store.start_run_stage(run["id"], "bogus")


def test_resume_skips_completed_stages_after_parse_crash(tmp_path, monkeypatch):
    import src.intelligence.pipeline as pipeline_module

    config_dir = _write_pipeline_config(tmp_path)
    client = TrackingGithub()
    store = SqliteStore(str(tmp_path / "resume-parse.sqlite"))
    pipeline = AwesomeIntelligencePipeline(
        store, client, str(config_dir), str(tmp_path / "data")
    )

    original_parse = pipeline_module.parse_document
    crash = {"enabled": True}

    def flaky_parse(document):
        if crash["enabled"] and document.source_id == "github:example/awesome-data":
            raise RuntimeError("simulated crash")
        return original_parse(document)

    monkeypatch.setattr(pipeline_module, "parse_document", flaky_parse)
    with pytest.raises(RuntimeError):
        pipeline.run(trigger="cli")

    run_row = store.get_discovery_run("run-000001")
    assert run_row["status"] == "failed"
    stages = store.get_run_stages("run-000001")
    assert stages["jobs"]["status"] == "succeeded"
    assert stages["discovery"]["status"] == "succeeded"
    assert stages["fetch"]["status"] == "succeeded"
    assert stages["parse"]["status"] == "running"
    assert "queue" not in stages
    tree_calls_after_crash = len(client.tree_calls())
    seed_calls_after_crash = len(client.seed_repo_calls())
    assert tree_calls_after_crash == 2

    crash["enabled"] = False
    result = pipeline.run(trigger="cli", resume=True)

    assert result["resumed"] is True
    assert result["run_number"] == 1
    # Discovery and fetch were not repeated on resume.
    assert len(client.tree_calls()) == tree_calls_after_crash
    assert len(client.seed_repo_calls()) == seed_calls_after_crash
    assert store.get_discovery_run("run-000001")["status"] == "succeeded"
    stages = store.get_run_stages("run-000001")
    assert {name: row["status"] for name, row in stages.items()} == {
        "discovery": "succeeded",
        "fetch": "succeeded",
        "jobs": "succeeded",
        "parse": "succeeded",
        "queue": "succeeded",
    }
    summary = result["summary"]
    assert summary["sources_discovered"] == 2
    assert summary["sources_scanned"] == 2
    assert summary["entries"] == 22
    with store._get_connection() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM source_entries"
        ).fetchone()[0] == 22
        assert conn.execute(
            "SELECT COUNT(DISTINCT entry_key) FROM source_entries"
        ).fetchone()[0] == 22
        jobs = conn.execute(
            """SELECT created_run_number, available_after_run_number
               FROM keyword_search_jobs"""
        ).fetchall()
        assert jobs
        assert all(row["created_run_number"] == 1 for row in jobs)
        assert all(row["available_after_run_number"] >= 2 for row in jobs)


def test_resume_skips_fetched_sources_after_fetch_crash(tmp_path):
    config_dir = _write_pipeline_config(tmp_path)
    client = TrackingGithub()
    client.crash_tree_for = "awesome-data"
    store = SqliteStore(str(tmp_path / "resume-fetch.sqlite"))
    pipeline = AwesomeIntelligencePipeline(
        store, client, str(config_dir), str(tmp_path / "data")
    )

    with pytest.raises(RuntimeError):
        pipeline.run(trigger="cli")

    stages = store.get_run_stages("run-000001")
    assert stages["fetch"]["status"] == "running"
    assert stages["fetch"]["cursor"]["completed_source_ids"] == [
        "github:example/awesome-ai"
    ]
    assert stages["fetch"]["stats"]["sources_scanned"] == 1
    tree_calls_after_crash = len(client.tree_calls())
    contents_after_crash = client.content_requests

    client.crash_tree_for = None
    result = pipeline.run(trigger="cli", resume=True)

    assert result["resumed"] is True
    assert result["run_number"] == 1
    # Only the interrupted source was fetched again.
    assert len(client.tree_calls()) == tree_calls_after_crash + 1
    assert client.content_requests == contents_after_crash + 1
    summary = result["summary"]
    assert summary["sources_scanned"] == 2
    assert summary["documents_changed"] == 2
    assert summary["entries"] == 22
    assert store.get_discovery_run("run-000001")["status"] == "succeeded"
    stages = store.get_run_stages("run-000001")
    assert stages["fetch"]["status"] == "succeeded"
    assert stages["fetch"]["cursor"]["completed_source_ids"] == [
        "github:example/awesome-ai",
        "github:example/awesome-data",
    ]



def test_github_client_records_rate_limit_and_retry_metrics(monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, request=request)
        return httpx.Response(
            200,
            headers={
                "X-RateLimit-Remaining": "42",
                "X-RateLimit-Reset": "1700000000",
            },
            json={"ok": True},
            request=request,
        )

    monkeypatch.setattr("src.github.client.time.sleep", lambda _delay: None)
    client = GitHubClient()
    client._client.close()
    client._client = httpx.Client(
        base_url=client.BASE_URL,
        transport=httpx.MockTransport(respond),
    )
    try:
        assert client.get("/rate_limit") == {"ok": True}
        assert client.retry_count == 1
        assert client.last_rate_limit_remaining == 42
        assert client.last_rate_limit_reset == "1700000000"
    finally:
        client.close()


def test_legacy_command_help_options_are_stable():
    expected = {
        "collect": ("--category", "--github-token", "--dry-run"),
        "collect-from": ("--github-token", "--dry-run"),
        "discover": ("--github-token",),
        "sync": ("--github-token", "--dry-run", "--resume"),
        "update": ("--github-token",),
        "refresh": ("--github-token", "--dry-run", "--limit"),
        "validate": (),
        "score": ("--github-token",),
        "generate": ("--docs-dir",),
        "report": ("--daily", "--discovery", "--keywords", "--format"),
        "diff": (),
        "export": ("--format", "--output", "--include-findings"),
        "trending": ("--github-token",),
        "enrich": ("--source", "--min-stars", "--limit", "--dry-run"),
        "findings": ("--repository",),
        "extract": ("--github-token", "--min-score", "--max-repositories", "--dry-run"),
    }
    runner = CliRunner()
    for command, options in expected.items():
        result = runner.invoke(cli, [command, "--help"])
        assert result.exit_code == 0, command
        for option in options:
            assert option in result.output, (command, option)


def test_nested_read_only_json_commands_are_machine_readable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    for args in (
        ["sources", "list", "--format", "json"],
        ["queue", "stats", "--format", "json"],
    ):
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, f"{args}: {result.output}\n{result.exception!r}"
        payload = json.loads(result.output)
        assert payload["ok"] is True
