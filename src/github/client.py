import asyncio
import random
import threading
import time
from typing import cast


class GitHubClient:
    BASE_URL = "https://api.github.com"
    GRAPHQL_URL = "https://api.github.com/graphql"
    MAX_RESPONSE_BYTES = 20_000_000

    def __init__(
        self,
        token: str | None = None,
        requests_per_hour: int = 5000,
        burst_size: int = 30,
        backoff_multiplier: float = 2.0,
        max_backoff_seconds: float = 300.0,
    ):
        import httpx

        self.token = token
        self.requests_per_hour = requests_per_hour
        self.burst_size = burst_size
        self.backoff_multiplier = backoff_multiplier
        self.max_backoff_seconds = max_backoff_seconds

        self._request_timestamps: list[float] = []
        self._last_request_time: float = 0.0
        # Guards counters/timestamps/rate-limit fields so one client can be
        # shared by bounded parallel fetch workers. Never held during
        # network I/O or sleeps.
        self._state_lock = threading.Lock()
        self.request_count = 0
        self.retry_count = 0
        self.last_rate_limit_remaining: int | None = None
        self.last_rate_limit_reset: str | None = None

        self._client = httpx.Client(
            base_url=self.BASE_URL,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                **({"Authorization": f"Bearer {token}"} if token else {}),
            },
            timeout=30.0,
            follow_redirects=True,
        )
        self._async_client = httpx.AsyncClient(
            base_url=self.BASE_URL,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                **({"Authorization": f"Bearer {token}"} if token else {}),
            },
            timeout=30.0,
            follow_redirects=True,
        )
        self._httpx = httpx

    def _wait_if_needed(self) -> None:
        with self._state_lock:
            self._prune_timestamps()
            if len(self._request_timestamps) < self.requests_per_hour:
                self._request_timestamps.append(time.monotonic())
                return
            oldest = self._request_timestamps[0]
            wait_time = 3600 - (time.monotonic() - oldest) + 0.1
        if wait_time > 0:
            time.sleep(min(wait_time, self.max_backoff_seconds))
            with self._state_lock:
                self._prune_timestamps()
                self._request_timestamps.append(time.monotonic())
                return
        with self._state_lock:
            self._request_timestamps.append(time.monotonic())

    def _prune_timestamps(self) -> None:
        cutoff = time.monotonic() - 3600
        self._request_timestamps = [t for t in self._request_timestamps if t > cutoff]

    def set_timeout(self, seconds: float) -> None:
        if seconds <= 0:
            raise ValueError("timeout must be positive")
        timeout = self._httpx.Timeout(seconds)
        self._client.timeout = timeout
        self._async_client.timeout = timeout

    def _request(self, method: str, path: str, **kwargs):
        response = None
        for attempt in range(3):
            self._wait_if_needed()
            with self._state_lock:
                self.request_count += 1
            response = self._client.request(
                method, path, follow_redirects=False, **kwargs
            )
            if response.url.scheme != "https" or response.url.host != "api.github.com":
                raise ValueError("GitHub API response used an unapproved host")
            if len(response.content) > self.MAX_RESPONSE_BYTES:
                raise ValueError("GitHub API response exceeds the configured size limit")
            remaining = response.headers.get("X-RateLimit-Remaining")
            if remaining is not None:
                try:
                    parsed_remaining = int(remaining)
                except ValueError:
                    parsed_remaining = None
                if parsed_remaining is not None:
                    with self._state_lock:
                        self.last_rate_limit_remaining = parsed_remaining
            reset = response.headers.get("X-RateLimit-Reset")
            if reset is not None:
                with self._state_lock:
                    self.last_rate_limit_reset = reset
            retryable = response.status_code in {429, 500, 502, 503, 504}
            rate_limited = (
                response.status_code == 403
                and (
                    response.headers.get("Retry-After")
                    or response.headers.get("X-RateLimit-Remaining") == "0"
                )
            )
            if not retryable and not rate_limited:
                return response
            if attempt == 2:
                break
            with self._state_lock:
                self.retry_count += 1
            retry_after = response.headers.get("Retry-After")
            delay = min(2 ** attempt + random.uniform(0, 0.5), self.max_backoff_seconds)
            if response.headers.get("X-RateLimit-Remaining") == "0":
                reset = response.headers.get("X-RateLimit-Reset")
                if reset:
                    try:
                        delay = min(
                            max(float(reset) - time.time(), 0),
                            self.max_backoff_seconds,
                        )
                    except ValueError:
                        pass
            if retry_after:
                try:
                    delay = min(max(float(retry_after), 0), self.max_backoff_seconds)
                except ValueError:
                    pass
            time.sleep(delay)
        if response is None:
            raise RuntimeError("GitHub API request was not attempted")
        response.raise_for_status()
        return response

    async def _await_if_needed(self) -> None:
        self._prune_timestamps()
        if len(self._request_timestamps) < self.requests_per_hour:
            self._request_timestamps.append(time.monotonic())
            return
        oldest = self._request_timestamps[0]
        wait_time = 3600 - (time.monotonic() - oldest) + 0.1
        if wait_time > 0:
            await asyncio.sleep(min(wait_time, self.max_backoff_seconds))
            self._prune_timestamps()
        self._request_timestamps.append(time.monotonic())

    def get(self, path: str, **kwargs) -> dict:
        payload, _ = self.get_with_metadata(path, **kwargs)
        if payload is None:
            return {}
        return payload

    def get_with_metadata(
        self, path: str, **kwargs
    ) -> tuple[dict | None, dict[str, str | int]]:
        response = self._request("GET", path, **kwargs)
        metadata: dict[str, str | int] = {
            "status_code": response.status_code,
        }
        for header, key in (("ETag", "etag"), ("Last-Modified", "last_modified")):
            if response.headers.get(header):
                metadata[key] = response.headers[header]
        if response.status_code == 304:
            return None, metadata
        response.raise_for_status()
        return response.json(), metadata

    async def aget(self, path: str, **kwargs) -> dict:
        await self._await_if_needed()
        self.request_count += 1
        response = await self._async_client.get(path, follow_redirects=False, **kwargs)
        if response.url.scheme != "https" or response.url.host != "api.github.com":
            raise ValueError("GitHub API response used an unapproved host")
        remaining = response.headers.get("X-RateLimit-Remaining")
        if remaining is not None:
            try:
                self.last_rate_limit_remaining = int(remaining)
            except ValueError:
                pass
        reset = response.headers.get("X-RateLimit-Reset")
        if reset is not None:
            self.last_rate_limit_reset = reset
        response.raise_for_status()
        if len(response.content) > self.MAX_RESPONSE_BYTES:
            raise ValueError("GitHub API response exceeds the configured size limit")
        return response.json()

    def post(self, path: str, **kwargs) -> dict:
        response = self._request("POST", path, **kwargs)
        return response.json()

    def search_repositories(self, query: str, per_page: int = 100, page: int = 1) -> dict:
        return self.get(
            "/search/repositories",
            params={"q": query, "per_page": per_page, "page": page},
        )

    def get_repository(self, owner: str, repo: str) -> dict:
        return self.get(f"/repos/{owner}/{repo}")

    async def aget_repository(self, owner: str, repo: str) -> dict:
        return await self.aget(f"/repos/{owner}/{repo}")

    def get_topics(self, owner: str, repo: str) -> list[str]:
        data = self.get(f"/repos/{owner}/{repo}/topics")
        return data.get("names", [])

    def get_readme(self, owner: str, repo: str) -> dict | None:
        try:
            return self.get(f"/repos/{owner}/{repo}/readme")
        except (self._httpx.HTTPError, ValueError, RuntimeError):
            return None

    def get_license(self, owner: str, repo: str) -> dict | None:
        try:
            return self.get(f"/repos/{owner}/{repo}/license")
        except (self._httpx.HTTPError, ValueError, RuntimeError):
            return None

    def get_contributors(self, owner: str, repo: str, per_page: int = 100) -> list[dict]:
        return cast(
            list[dict],
            self.get(
                f"/repos/{owner}/{repo}/contributors",
                params={"per_page": per_page},
            ),
        )

    def get_releases(self, owner: str, repo: str, per_page: int = 100) -> list[dict]:
        return cast(
            list[dict],
            self.get(
                f"/repos/{owner}/{repo}/releases",
                params={"per_page": per_page},
            ),
        )

    def get_commits(
        self, owner: str, repo: str, since: str | None = None, per_page: int = 100
    ) -> list[dict]:
        params: dict[str, object] = {"per_page": per_page}
        if since:
            params["since"] = since
        return cast(
            list[dict],
            self.get(f"/repos/{owner}/{repo}/commits", params=params),
        )

    def get_rate_limit(self) -> dict:
        return self.get("/rate_limit")

    def close(self) -> None:
        self._client.close()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self._async_client.aclose())
        else:
            loop.create_task(self._async_client.aclose())

    async def aclose(self) -> None:
        await self._async_client.aclose()