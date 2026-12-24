from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

SectionMode = Literal["lead", "links", "full_rss", "full_web"]
SortMode = Literal["published", "score"]
WeatherProvider = Literal["bom", "open-meteo"]


@dataclass(frozen=True)
class WeatherConfig:
    enabled: bool = False
    provider: WeatherProvider = "bom"
    location_name: str = ""
    bom_area: str = ""
    latitude: float = 0.0
    longitude: float = 0.0
    timezone: str = "UTC"

@dataclass(frozen=True)
class SurfSpotConfig:
    name: str
    latitude: float
    longitude: float


@dataclass(frozen=True)
class SurfConfig:
    enabled: bool = False
    title: str = "Surf Forecast"
    timezone: str = "UTC"
    spots: list[SurfSpotConfig] = field(default_factory=list)

@dataclass(frozen=True)
class FeedConfig:
    name: str
    url: str
    max_items: int = 5
    max_age_hours: int | None = None
    url_contains: str | None = None
    stop_before_heading: str | None = None


@dataclass(frozen=True)
class SectionConfig:
    id: str
    title: str
    mode: SectionMode
    feeds: list[FeedConfig]
    max_items: int = 10
    dedupe_headlines: bool = False
    sort_by: SortMode = "published"
    lead_max_words: int = 85
    max_words_per_item: int = 2500


@dataclass(frozen=True)
class BriefConfig:
    title: str = "Daily Brief"
    timezone: str = "UTC"
    default_max_age_hours: int = 36
    total_word_budget: int = 7500
    dedupe_jaccard_threshold: float = 0.55
    weather: WeatherConfig = field(default_factory=WeatherConfig)
    surf: SurfConfig = field(default_factory=SurfConfig)
    sections: list[SectionConfig] = field(default_factory=list)

def load_config(path: Path) -> BriefConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    weather_raw = raw.get("weather") or {}
    provider = str(weather_raw.get("provider", "bom"))
    if provider not in ("bom", "open-meteo"):
        raise ValueError(f"Unsupported weather provider: {provider!r}")
    weather = WeatherConfig(
        enabled=bool(weather_raw.get("enabled", False)),
        provider=provider,
        location_name=str(weather_raw.get("location_name", "")),
        bom_area=str(weather_raw.get("bom_area", "")),
        latitude=float(weather_raw.get("latitude", 0.0)),
        longitude=float(weather_raw.get("longitude", 0.0)),
        timezone=str(weather_raw.get("timezone", raw.get("timezone", "UTC"))),
    )

    surf_raw = raw.get("surf") or {}
    surf_spots = [
        SurfSpotConfig(
            name=str(s["name"]),
            latitude=float(s["latitude"]),
            longitude=float(s["longitude"]),
        )
        for s in surf_raw.get("spots", [])
    ]
    surf = SurfConfig(
        enabled=bool(surf_raw.get("enabled", False)),
        title=str(surf_raw.get("title", "Surf Forecast")),
        timezone=str(surf_raw.get("timezone", raw.get("timezone", "UTC"))),
        spots=surf_spots,
    )

    sections: list[SectionConfig] = []
    for sec in raw.get("sections", []):
        mode = sec["mode"]
        if mode not in ("lead", "links", "full_rss", "full_web"):
            raise ValueError(f"Unsupported section mode: {mode!r}")

        sort_by = sec.get("sort_by", "published")
        if sort_by not in ("published", "score"):
            raise ValueError(f"Unsupported sort_by mode: {sort_by!r}")

        feeds = [
            FeedConfig(
                name=str(f["name"]),
                url=str(f["url"]),
                max_items=int(f.get("max_items", 5)),
                max_age_hours=(
                    int(f["max_age_hours"]) if f.get("max_age_hours") is not None else None
                ),
                url_contains=(
                    str(f["url_contains"]) if f.get("url_contains") is not None else None
                ),
                stop_before_heading=(
                    str(f["stop_before_heading"])
                    if f.get("stop_before_heading") is not None
                    else None
                ),
            )
            for f in sec.get("feeds", [])
        ]

        sections.append(
            SectionConfig(
                id=str(sec["id"]),
                title=str(sec["title"]),
                mode=mode,
                feeds=feeds,
                max_items=int(sec.get("max_items", 10)),
                dedupe_headlines=bool(sec.get("dedupe_headlines", False)),
                sort_by=sort_by,
                lead_max_words=int(sec.get("lead_max_words", 85)),
                max_words_per_item=int(sec.get("max_words_per_item", 2500)),
            )
        )

    return BriefConfig(
        title=str(raw.get("title", "Daily Brief")),
        timezone=str(raw.get("timezone", "UTC")),
        default_max_age_hours=int(raw.get("default_max_age_hours", 36)),
        total_word_budget=int(raw.get("total_word_budget", 7500)),
        dedupe_jaccard_threshold=float(raw.get("dedupe_jaccard_threshold", 0.55)),
        weather=weather,
        surf=surf,
        sections=sections,
    )
