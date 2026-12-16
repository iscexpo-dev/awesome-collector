import time

import httpx

from src.github.client import GitHubClient


class TopicDiscoverer:
    def __init__(self, client: GitHubClient):
        self.client = client
        self._topic_cache: dict[str, list[dict]] = {}

    def discover_by_topic(self, topic: str, per_page: int = 100) -> list[dict]:
        if topic in self._topic_cache:
            return self._topic_cache[topic]
        results = []
        try:
            data = self.client.search_repositories(query=f"topic:{topic}", per_page=per_page)
            results.extend(data.get("items", []))
            time.sleep(0.5)
        except (httpx.HTTPError, RuntimeError, ValueError) as e:
            print(f"Topic discovery failed for {topic}: {e}")
        self._topic_cache[topic] = results
        return results

    def discover_by_topics(
        self, topics: list[str], per_page: int = 100
    ) -> list[dict]:
        all_results = []
        for topic in topics:
            results = self.discover_by_topic(topic, per_page)
            for item in results:
                all_results.append({
                    "source": "topic",
                    "topic": topic,
                    "repository": item,
                })
        return all_results

    def find_awesome_topics(self) -> list[str]:
        awesome_keywords = [
            "awesome", "awesome-list", "awesome-lists", "curated",
            "resources", "developer-resources", "developer-resources",
        ]
        try:
            data = self.client.get("/search/topics", params={"query": "awesome"})
            return [t.get("name", "") for t in data.get("items", [])]
        except (httpx.HTTPError, RuntimeError, ValueError):
            return awesome_keywords