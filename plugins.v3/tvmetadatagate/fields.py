"""Selectable sidecar fields and TMDB release-year rules."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from .core import has_text


@dataclass(frozen=True)
class Field:
    scope: str
    label: str
    source: str
    tags: tuple[str, ...] = ()
    image: str = ""


FIELDS = {
    "episode_title": Field("episode", "单集标题", "name", ("title",)),
    "episode_overview": Field("episode", "单集简介", "overview", ("plot", "outline")),
    "episode_still": Field("episode", "单集剧照", "still_path", image="thumb"),
    "episode_air_date": Field("episode", "单集播出日期", "air_date", ("aired",)),
    "season_overview": Field("season", "季简介", "overview", ("plot", "outline")),
    "season_poster": Field("season", "季海报", "poster_path", image="poster"),
    "show_title": Field("tv", "剧名", "name", ("title",)),
    "show_overview": Field("tv", "整剧简介", "overview", ("plot", "outline")),
    "show_poster": Field("tv", "整剧主海报", "poster_path", image="poster"),
    "show_year": Field("tv", "整剧首播年份", "first_air_date", ("year",)),
}
DEFAULT_FIELDS = ("episode_title", "episode_overview", "episode_still")
SCOPES = {"episode": "单集", "season": "季", "tv": "整剧"}
_IMAGE_PATH = re.compile(r"/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)", re.IGNORECASE)
_PLACEHOLDER_TITLE = re.compile(r"(?:第\s*(\d+)\s*[集话話]|(?:episode|ep\.?|e)\s*(\d+))", re.IGNORECASE)


def _is_episode_placeholder(value: str, episode: int | None) -> bool:
    match = _PLACEHOLDER_TITLE.fullmatch(value)
    return bool(match and (episode is None or int(match.group(1) or match.group(2)) == episode))


def parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def season_year(detail: dict) -> int | None:
    first = parse_date(detail.get("air_date"))
    if first:
        return first.year
    aired = [
        day for row in detail.get("episodes") or []
        if isinstance(row, dict) and (day := parse_date(row.get("air_date")))
    ]
    return min(aired).year if aired else None


def source_value(field_id: str, record: dict) -> str | None:
    field = FIELDS[field_id]
    value = record.get(field.source)
    if not has_text(value):
        return None
    value = value.strip()
    if field_id == "episode_title" and _is_episode_placeholder(value, record.get("episode_number")):
        return None
    if field.image and not _IMAGE_PATH.fullmatch(value):
        return None
    if field_id in ("show_year", "episode_air_date"):
        parsed = parse_date(value)
        if parsed is None:
            return None
        return str(parsed.year) if field_id == "show_year" else parsed.isoformat()
    return value


def is_present(field_id: str, value: str | None, episode: int | None) -> bool:
    if not has_text(value):
        return False
    value = value.strip()
    if field_id == "show_year":
        return value.isdecimal() and len(value) == 4 and int(value) >= 1800
    if field_id == "episode_air_date":
        return parse_date(value) is not None
    if field_id == "episode_title":
        return not _is_episode_placeholder(value, episode)
    return True
