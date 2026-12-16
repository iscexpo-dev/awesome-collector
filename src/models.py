from dataclasses import dataclass, field
from typing import Any


@dataclass
class Repository:
    id: str
    owner: str
    name: str
    url: str
    platform: str = "github"
    description: str | None = None
    stars: int | None = None
    forks: int | None = None
    issues: int | None = None
    language: str | None = None
    topics: list[str] = field(default_factory=list)
    license: str | None = None
    archived: bool = False
    created_at: str | None = None
    updated_at: str | None = None
    pushed_at: str | None = None
    collected_at: str | None = None

    awesome: dict[str, Any] | None = None
    sources: list[dict[str, str]] = field(default_factory=list)
    activity: dict[str, Any] | None = None
    score: dict[str, float] | None = None
    health: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "platform": self.platform,
            "owner": self.owner,
            "name": self.name,
            "url": self.url,
            "description": self.description,
            "stars": self.stars,
            "forks": self.forks,
            "issues": self.issues,
            "language": self.language,
            "topics": self.topics,
            "license": self.license,
            "archived": self.archived,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "pushed_at": self.pushed_at,
            "collected_at": self.collected_at,
            "awesome": self.awesome,
            "sources": self.sources,
            "activity": self.activity,
            "score": self.score,
            "health": self.health,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Repository":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    @property
    def repo_path(self) -> str:
        return f"{self.owner}/{self.name}"

    def __hash__(self) -> int:
        return hash(self.id)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Repository):
            return NotImplemented
        return self.id == other.id