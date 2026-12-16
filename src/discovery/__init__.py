import time

from src.github.client import GitHubClient
from src.normalize.urls import repository_id


class DiscoveryEngine:
    def __init__(self, client: GitHubClient, config: dict | None = None):
        self.client = client
        self.config = config or {}
        self._discovered_repos: dict[str, dict] = {}

    def discover_awesome_lists(
        self, queries: list[str] | None = None, per_page: int = 100
    ) -> list[dict]:
        from src.discovery.awesome_lists import AwesomeListDiscoverer
        from src.discovery.github_search import GithubSearcher

        searcher = GithubSearcher(self.client)
        discoverer = AwesomeListDiscoverer(self.client)

        queries = queries or [
            "awesome in:name", "awesome-list in:name", '"awesome list" in:readme',
        ]

        all_results = []
        for query in queries:
            results = searcher.search_by_name(query, per_page)
            all_results.extend(results)
            time.sleep(0.5)

        awesome_lists = discoverer.filter_awesome_lists(all_results)
        return awesome_lists

    def discover_from_awesome_list(
        self, owner: str, repo: str, markdown: str | None = None
    ) -> list[dict]:
        from src.discovery.awesome_lists import AwesomeListDiscoverer

        discoverer = AwesomeListDiscoverer(self.client)
        return discoverer.discover_from_awesome_list(owner, repo, markdown)

    def discover_all(
        self,
        awesome_patterns: list[str] | None = None,
        topics: list[str] | None = None,
        per_page: int = 100,
    ) -> list[dict]:
        from src.discovery.github_search import GithubSearcher
        from src.discovery.topics import TopicDiscoverer

        awesome_patterns = awesome_patterns or ["awesome", "awesome-list", "awesome-*"]
        topics = topics or ["awesome", "awesome-list", "awesome-lists", "curated-list", "resources"]

        searcher = GithubSearcher(self.client)
        topic_discoverer = TopicDiscoverer(self.client)

        results = []
        results.extend(searcher.search(awesome_patterns, per_page))
        time.sleep(1)
        results.extend(topic_discoverer.discover_by_topics(topics, per_page))

        return self._deduplicate_results(results)

    def _deduplicate_results(self, results: list[dict]) -> list[dict]:
        seen = set()
        deduped = []
        for result in results:
            repo_data = result.get("repository", {})
            owner = repo_data.get("owner", {}).get("login", "")
            name = repo_data.get("name", "")
            if not owner or not name:
                continue
            repo_id = repository_id(owner, name)
            if repo_id not in seen:
                seen.add(repo_id)
                deduped.append(result)
        return deduped