"""近期剧集元数据门禁的纯逻辑。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

_SEASON_RE = re.compile(r"(?i)\bS\s*(\d{1,3})(?:\s*[-–]\s*S?\s*(\d{1,3}))?\b")
_EPISODE_RE = re.compile(
    r"(?i)(?<![A-Z])E(?:P)?\s*(\d{1,4})(?:\s*[-–]\s*E?(?:P)?\s*(\d{1,4}))?(?!\d)"
)
_MAX_EXPANDED_RANGE = 500


def normalize_recent_days(value: Any, *, maximum: int = 90) -> int:
    """规范近期播出窗口天数；零表示关闭最近日期门禁。"""
    try:
        days = int(value)
    except (TypeError, ValueError):
        return 7
    return min(max(days, 0), maximum)


def parse_season_numbers(value: str | None) -> list[int]:
    """解析下载历史中的季文本，保留顺序并展开连续季范围。"""
    seasons: list[int] = []
    seen: set[int] = set()
    for match in _SEASON_RE.finditer(str(value or "")):
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if end < start or end - start > _MAX_EXPANDED_RANGE:
            continue
        for season in range(start, end + 1):
            if season not in seen:
                seasons.append(season)
                seen.add(season)
    return seasons


def parse_episode_numbers(value: str | None) -> set[int] | None:
    """解析下载历史中的集文本；空值表示整季或整包。"""
    text = str(value or "").strip()
    if not text:
        return None
    episodes: set[int] = set()
    for match in _EPISODE_RE.finditer(text):
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if end < start or end - start > _MAX_EXPANDED_RANGE:
            return None
        episodes.update(range(start, end + 1))
    return episodes or None


def _parse_air_date(value: Any) -> date | None:
    """读取 TMDB YYYY-MM-DD 日期，忽略空值或非标准格式。"""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def history_date_is_recent(value: Any, today: date, days: int) -> bool | None:
    """以下载历史日期作为缺少集播出日期时的兜底。"""
    if days <= 0:
        return False
    parsed = _parse_air_date(value)
    if parsed is None:
        return None
    return today - timedelta(days=days - 1) <= parsed <= today


def release_is_recent(
    season_details: Mapping[int | str, Sequence[Mapping[str, Any]]],
    seasons: Sequence[int],
    episodes: set[int] | None,
    *,
    today: date,
    days: int,
) -> bool | None:
    """判断下载覆盖的 TMDB 单集播出日是否落在最近 X 个日历日内。

    整季包用该季全部单集判断；部分合集只用明确包含的集数。若没有
    可判断的播出日期，返回 None，由调用方使用下载日期兜底或安全暂缓。
    """
    if days <= 0:
        return False
    details = {
        season: season_details.get(season) or season_details.get(str(season)) or ()
        for season in seasons
    }
    return assess_episodes(details, seasons, episodes, today=today, days=days, required=()).recent


def metadata_is_complete(title: Any, year: Any, poster_path: Any) -> bool:
    """海报门禁要求有可用标题、年份和主海报地址。"""
    return all(has_text(value) for value in (title, year, poster_path))


def should_wait_for_metadata(*, is_recent: bool | None, metadata_complete: bool) -> bool:
    """仅近期或日期未知的资源在元数据不齐时暂缓；资料齐全则立即放行。"""
    return not metadata_complete and is_recent is not False


@dataclass(frozen=True)
class EpisodeAssessment:
    recent: bool | None
    missing: tuple[str, ...]
    unmatched: tuple[str, ...]
    undated: tuple[str, ...]
    undated_missing: tuple[str, ...]
    eligible: tuple[tuple[int, int, bool], ...]


def assess_episodes(
    season_details: Mapping[int, Sequence[Mapping[str, Any]]],
    seasons: Sequence[int],
    episodes: set[int] | None,
    *,
    today: date,
    days: int,
    required: Sequence[str],
) -> EpisodeAssessment:
    """Check matched episodes in the window, including episodes with an unknown date."""
    cutoff = today - timedelta(days=days - 1)
    labels = {"still_path": "剧照", "overview": "简介"}
    recent = False
    missing = []
    unmatched = []
    undated = []
    undated_missing = []
    eligible = []
    for season in seasons:
        by_number = {
            row["episode_number"]: row
            for row in season_details.get(season, ())
            if isinstance(row, Mapping) and type(row.get("episode_number")) is int
        }
        expected = episodes if episodes is not None else by_number.keys()
        if not expected:
            unmatched.append(f"S{season:02}")
        for number in sorted(expected):
            label = f"S{season:02}E{number:02}"
            row = by_number.get(number)
            if row is None:
                unmatched.append(label)
                continue
            air_date = _parse_air_date(row.get("air_date"))
            if air_date is not None and not cutoff <= air_date <= today:
                continue
            if air_date is None:
                undated.append(label)
            else:
                recent = True
            eligible.append((season, number, air_date is None))
            fields = [labels[key] for key in required if not has_text(row.get(key))]
            if fields:
                destination = undated_missing if air_date is None else missing
                destination.append(f"{label} 缺{'、'.join(fields)}")
    status = True if recent else None if undated or unmatched or not seasons else False
    return EpisodeAssessment(
        status, tuple(missing), tuple(unmatched), tuple(undated), tuple(undated_missing), tuple(eligible)
    )


def has_text(value: Any) -> bool:
    """Return whether MoviePilot supplied a nonblank metadata field."""
    return isinstance(value, str) and bool(value.strip())
