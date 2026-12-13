"""Deterministic local keyword extraction and ranking."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_TOKEN = re.compile(r"[^\W_]+(?:[+#]+|(?:[./-][^\W_]+)+)?", re.UNICODE)
_GENERIC = {
    "awesome", "click", "collection", "collections", "framework", "frameworks",
    "here", "library", "libraries", "list", "lists", "misc", "miscellaneous",
    "more", "other", "project", "projects", "repository", "repositories",
    "resource", "resources", "software", "tool", "tools",
}
_WEIGHTS = {
    "source_diversity": 0.30,
    "heading_strength": 0.20,
    "linked_project_density": 0.15,
    "recurrence": 0.15,
    "specificity": 0.10,
    "novelty": 0.10,
}


def normalize_keyword(value: str) -> str:
    """Normalize presentation variants without stemming technical terms."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    normalized = re.sub(r"\s+", " ", normalized).strip()
    normalized = re.sub(r"^[\W_]+|[\W_]+$", "", normalized, flags=re.UNICODE)
    return normalized


@dataclass(frozen=True)
class KeywordCandidate:
    normalized_term: str
    display_term: str
    score: float
    score_breakdown: dict[str, float]
    evidence: tuple[dict[str, Any], ...]


def extract_candidates(
    evidence_items: Iterable[dict[str, Any]],
    stopwords: Iterable[str] = (),
    max_tokens: int = 4,
    existing_terms: Iterable[str] = (),
    min_tokens: int = 1,
    weights: dict[str, float] | None = None,
    max_noise_penalty: float = 0.25,
) -> list[KeywordCandidate]:
    """Build explainable candidate phrases from attributed parser evidence."""
    if min_tokens < 1 or max_tokens < min_tokens:
        raise ValueError("token limits must satisfy 1 <= min_tokens <= max_tokens")
    if not 0 <= max_noise_penalty <= 1:
        raise ValueError("max_noise_penalty must be between 0 and 1")
    scoring_weights = dict(_WEIGHTS)
    if weights:
        unknown = set(weights) - set(_WEIGHTS)
        if unknown:
            raise ValueError(f"Unknown scoring weights: {', '.join(sorted(unknown))}")
        scoring_weights.update(weights)
    if any(value < 0 for value in scoring_weights.values()):
        raise ValueError("Scoring weights cannot be negative")
    weight_total = sum(scoring_weights.values())
    if weight_total == 0:
        raise ValueError("At least one scoring weight must be positive")
    scoring_weights = {
        name: value / weight_total for name, value in scoring_weights.items()
    }
    stop = _GENERIC | {normalize_keyword(word) for word in stopwords}
    existing = {normalize_keyword(term) for term in existing_terms}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    displays: dict[str, str] = {}

    for item in evidence_items:
        text = str(item.get("evidence_text") or "")
        tokens = _TOKEN.findall(unicodedata.normalize("NFKC", text))
        for size in range(min_tokens, min(max_tokens, len(tokens)) + 1):
            for start in range(len(tokens) - size + 1):
                phrase = " ".join(tokens[start:start + size])
                normalized = normalize_keyword(phrase)
                parts = normalized.split()
                if not normalized or normalized in stop:
                    continue
                if any(part in stop for part in parts) and len(parts) == 1:
                    continue
                if all(part in stop for part in parts):
                    continue
                if len(normalized) < 3 or normalized.isdecimal():
                    continue
                grouped[normalized].append(item)
                displays.setdefault(normalized, phrase.strip())

    results: list[KeywordCandidate] = []
    for normalized, matched in grouped.items():
        sources = {
            str(item.get("source_id", ""))
            for item in matched
            if item.get("source_id")
        }
        source_diversity = min(len(sources) / 3, 1.0)
        heading_count = sum(
            item.get("evidence_type") == "heading" for item in matched
        )
        heading_strength = min(heading_count / max(len(matched), 1) * 2, 1.0)
        link_count = sum(
            item.get("evidence_type") == "link_label" for item in matched
        )
        linked_density = min(link_count / max(len(matched), 1) * 2, 1.0)
        recurrence = min(len(matched) / 5, 1.0)
        token_count = len(normalized.split())
        specificity = min(0.35 + token_count * 0.15, 1.0)
        novelty = 0.0 if normalized in existing else 1.0
        generic_tokens = sum(part in _GENERIC for part in normalized.split())
        short_single_token_penalty = (
            0.10 if token_count == 1 and len(normalized) < 5 else 0.0
        )
        noise_penalty = min(
            generic_tokens / max(token_count, 1) * 0.15
            + short_single_token_penalty,
            max_noise_penalty,
        )
        breakdown = {
            "source_diversity": source_diversity,
            "heading_strength": heading_strength,
            "linked_project_density": linked_density,
            "recurrence": recurrence,
            "specificity": specificity,
            "novelty": novelty,
            "noise_penalty": noise_penalty,
        }
        score = round(
            max(
                0.0,
                sum(
                    scoring_weights[name] * breakdown[name]
                    for name in scoring_weights
                )
                - noise_penalty,
            ),
            6,
        )
        results.append(KeywordCandidate(
            normalized_term=normalized,
            display_term=displays[normalized],
            score=score,
            score_breakdown=breakdown,
            evidence=tuple(matched),
        ))

    return sorted(results, key=lambda item: (-item.score, item.normalized_term))


def read_stopwords(path: str) -> set[str]:
    """Load a UTF-8 stopword file, ignoring blank lines and comments."""
    with open(path, encoding="utf-8") as handle:
        return {
            normalize_keyword(line)
            for raw in handle
            if (line := raw.strip()) and not line.startswith("#")
        }
