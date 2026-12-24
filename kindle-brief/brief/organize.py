from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from brief.config import BriefConfig, SectionConfig
from brief.fetch import ArticleItem

STOPWORDS = {
    "a",
    "about",
    "after",
    "all",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "has",
    "have",
    "in",
    "into",
    "is",
    "it",
    "its",
    "new",
    "of",
    "on",
    "or",
    "over",
    "says",
    "that",
    "the",
    "their",
    "to",
    "up",
    "us",
    "with",
}


@dataclass
class OrganizedSection:
    config: SectionConfig
    items: list[ArticleItem]

    @property
    def word_count(self) -> int:
        return sum(item.word_count for item in self.items)


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.issue_number: int = 0
        self.seen: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.issue_number = int(data.get("issue_number", 0))
        self.seen = {str(k): str(v) for k, v in (data.get("seen") or {}).items()}

    def next_issue_number(self) -> int:
        return self.issue_number + 1

    def seen_urls(self) -> set[str]:
        return set(self.seen.keys())

    def record_issue(self, urls: list[str], now_utc: datetime, retain_days: int = 21) -> None:
        self.issue_number += 1
        today = now_utc.date().isoformat()
        for url in urls:
            self.seen[url] = today

        cutoff = (now_utc - timedelta(days=retain_days)).date().isoformat()
        self.seen = {url: day for url, day in self.seen.items() if day >= cutoff}

    def save(self) -> None:
        payload = {
            "issue_number": self.issue_number,
            "seen": dict(sorted(self.seen.items())),
        }
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _headline_tokens(title: str) -> set[str]:
    tokens = set(re.findall(r"[a-z0-9]{3,}", title.lower()))
    return tokens - STOPWORDS


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = a | b
    return len(a & b) / len(union)


def _dedupe_section_items(
    items: list[ArticleItem],
    *,
    cluster_headlines: bool,
    jaccard_threshold: float,
) -> list[ArticleItem]:
    kept: list[ArticleItem] = []
    seen_urls: set[str] = set()
    kept_tokens: list[set[str]] = []

    for item in items:
        if item.canonical_url in seen_urls:
            continue

        if cluster_headlines:
            tokens = _headline_tokens(item.title)
            matched_idx: int | None = None
            for idx, existing_tokens in enumerate(kept_tokens):
                if _jaccard(tokens, existing_tokens) >= jaccard_threshold:
                    matched_idx = idx
                    break
            if matched_idx is not None:
                primary = kept[matched_idx]
                if item.source != primary.source and item.source not in primary.also_covered_by:
                    primary.also_covered_by.append(item.source)
                seen_urls.add(item.canonical_url)
                continue
            kept_tokens.append(tokens)

        seen_urls.add(item.canonical_url)
        kept.append(item)

    return kept


def _sort_section_items(items: list[ArticleItem], sort_by: str) -> list[ArticleItem]:
    if sort_by == "score":
        return sorted(
            items,
            key=lambda x: (x.score is not None, x.score or 0, x.published),
            reverse=True,
        )
    return sorted(items, key=lambda x: x.published, reverse=True)


def organize_sections(
    brief_cfg: BriefConfig,
    raw_by_section: list[tuple[SectionConfig, list[ArticleItem]]],
) -> list[OrganizedSection]:
    organized: list[OrganizedSection] = []
    remaining_budget = brief_cfg.total_word_budget
    global_seen: set[str] = set()

    for section_cfg, raw_items in raw_by_section:
        unseen = [item for item in raw_items if item.canonical_url not in global_seen]
        sorted_items = _sort_section_items(unseen, section_cfg.sort_by)
        deduped = _dedupe_section_items(
            sorted_items,
            cluster_headlines=section_cfg.dedupe_headlines,
            jaccard_threshold=brief_cfg.dedupe_jaccard_threshold,
        )

        selected: list[ArticleItem] = []
        for item in deduped[: section_cfg.max_items]:
            # Always allow the first item in a non-empty section so major sections are never dropped solely by budget.
            if selected and remaining_budget - item.word_count < 0:
                continue
            selected.append(item)
            global_seen.add(item.canonical_url)
            remaining_budget = max(0, remaining_budget - item.word_count)

        if selected:
            organized.append(OrganizedSection(config=section_cfg, items=selected))

    return organized
