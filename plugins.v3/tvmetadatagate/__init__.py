"""Monitor newly imported TV episodes and repair metadata in their existing library."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from apscheduler.triggers.cron import CronTrigger

from app.chain.media import MediaChain
from app.db.oper.systemconfig import SystemConfigOper
from app.db.oper.transferhistory import TransferHistoryOper
from app.domain.metainfo import MetaInfoPath
from app.modules.themoviedb.tmdbapi import TmdbApi
from app.schemas.types import MediaSource, MediaType, MessageType, SystemConfigKey
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.scheduler import add_plugin_once_job, remove_plugin_once_job

from .core import has_text, parse_episode_numbers, parse_season_numbers
from .fields import DEFAULT_FIELDS, FIELDS, SCOPES, season_year, source_value
from .history import new_tv_transfers
from .ledger import WorkItem, WorkLedger
from .library import target_path
from .rename import apply_rename_plan, build_rename_plan
from .sidecars import LibrarySidecars

_SCAN_LIMIT = 200
_RECHECK_LIMIT = 150
_DEFAULT_CRON = "0 */6 * * *"
_ONCE_JOB_ID = "TvMetadataGateScanOnce"
# An outlined field needs enough room on each side of its label notch for its full radius.
_FORM_STYLE = """
.tvmetadatagate-config .v-field--variant-outlined:not(.v-field--prepended) {
    --tvmetadatagate-outline-side: max(12px, var(--app-field-radius, 4px));
}
.tvmetadatagate-config .v-field--variant-outlined:not(.v-field--prepended) .v-field__outline__start {
    flex-basis: var(--tvmetadatagate-outline-side);
}
.tvmetadatagate-config .v-field--variant-outlined:not(.v-field--prepended) .v-field__outline__notch {
    max-inline-size: calc(100% - 2 * var(--tvmetadatagate-outline-side));
}
"""
# Leave enough time for MoviePilot's original transfer and sidecar writes to settle.
_INTAKE_DELAY_SECONDS = 120
_STATES = {
    "inspect_pending": "待核对资料",
    "refresh_pending": "待补齐并更新",
    "complete": "已核对完成",
    "updated": "已更新",
    "expired": "已到期停止",
    "filtered": "早于季年份门槛",
    "superseded": "整理记录已变化",
    "transfer_pending": "旧版待整理记录",
    "imported": "旧版已整理",
    "deferred": "旧版暂缓记录",
    "submission_rejected": "旧版提交未获接受",
}
_DEFAULTS = {
    "enabled": False, "run_once": False, "check_cron": _DEFAULT_CRON,
    "watch_days": 30, "min_season_year": 2015,
    "episode_fields": list(DEFAULT_FIELDS), "season_fields": [], "tv_fields": [],
    "wait_notice_hours": 0, "preview_only": False, "require_chinese_overview": False,
}


def _value(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _text(value: Any) -> str:
    return str(getattr(value, "value", value) or "")


def _integer(value: Any, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(value)))
    except (TypeError, ValueError):
        return default


class TvMetadataGate(_PluginBase):
    """Use MoviePilot's history as the intake stream and refresh exact imported files."""

    plugin_name = "剧集元数据补全"
    plugin_desc = "按单集、季和整剧字段检查新入库资料，TMDB 有数据后逐项补写并更新文件名。"
    plugin_icon = ""
    plugin_version = "1.0.4"
    plugin_author = "cutoo"
    author_url = ""
    plugin_config_prefix = "tvmetadatagate_"
    plugin_order = 45
    auth_level = 1

    _enabled = False
    _ledger: WorkLedger | None = None
    _scan_lock: threading.Lock | None = None

    def init_plugin(self, config: dict | None = None) -> None:
        config = config or {}
        self._enabled = config.get("enabled") is True
        cron = " ".join(str(config.get("check_cron") or "").split()) or _DEFAULT_CRON
        try:
            self._trigger = CronTrigger.from_crontab(cron, timezone=settings.TZ)
        except ValueError as exc:
            logger.warning(f"[{self.plugin_name}] Cron 无效，暂按默认 {_DEFAULT_CRON} 运行：{exc}")
            self._trigger = CronTrigger.from_crontab(_DEFAULT_CRON, timezone=settings.TZ)
        self._watch_days = _integer(config.get("watch_days"), 30, 1, 365)
        year = config.get("min_season_year", 2015)
        self._min_year = 0 if year in (None, "", 0, "0") else _integer(year, 2015, 1870, 2200)
        selected = []
        for scope in SCOPES:
            key = f"{scope}_fields"
            choice = config.get(key, _DEFAULTS[key])
            if not isinstance(choice, (list, tuple)):
                choice = _DEFAULTS[key]
            selected.extend(field_id for field_id, field in FIELDS.items()
                            if field.scope == scope and field_id in choice)
        self._selected_fields = tuple(selected)
        self._notice_hours = _integer(config.get("wait_notice_hours"), 0, 0, 720)
        self._preview = config.get("preview_only") is True
        self._chinese_overview = config.get("require_chinese_overview") is True
        if self._scan_lock is None:
            self._scan_lock = threading.Lock()
        self._ledger = WorkLedger(self.get_data_path() / "pending.sqlite3")
        if self._enabled:
            self._ledger.cursor((time.strftime("%Y-%m-%d %H:%M:%S"), 0))

        if config.get("run_once") is True:
            if not self._enabled:
                logger.warning(f"[{self.plugin_name}] 插件未启用，已取消立即运行")
            elif not add_plugin_once_job(
                type(self).__name__, _ONCE_JOB_ID, self.scan_pending,
                "立即检查新入库剧集元数据", delay_seconds=2,
                func_kwargs={"wait_for_scan": True},
            ):
                logger.warning(f"[{self.plugin_name}] 未能安排立即运行，请重新保存配置后重试")
                return
            self.update_config({**config, "run_once": False})

    def get_state(self) -> bool:
        return self._enabled

    def get_service(self) -> list[dict]:
        if not self.get_state():
            return []
        return [{
            "id": "TvMetadataGateScan",
            "name": "新入库剧集元数据检查与更新",
            "trigger": self._trigger,
            "func": self.scan_pending,
            "kwargs": {},
        }]

    def stop_service(self) -> None:
        remove_plugin_once_job(type(self).__name__, _ONCE_JOB_ID)

    def get_form(self) -> tuple[list[dict], dict]:
        def column(component: dict, *, sm: int = 12, md: int = 12) -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12, "sm": sm, "md": md, "class": "pa-2"},
                "content": [component],
            }

        def section(title: str, columns: list[dict]) -> dict:
            return {
                "component": "section",
                "props": {"class": "mb-5"},
                "content": [
                    {
                        "component": "h3",
                        "props": {"class": "text-subtitle-1 font-weight-bold mb-1 px-2"},
                        "text": title,
                    },
                    {
                        "component": "VRow",
                        "props": {"class": "ma-0", "align": "start"},
                        "content": columns,
                    },
                ],
            }

        def number(model: str, label: str, minimum: int, maximum: int, hint: str = "") -> dict:
            props = {
                "model": model, "label": label, "type": "number", "min": minimum, "max": maximum,
                "variant": "outlined", "density": "comfortable", "hideDetails": "auto",
            }
            if hint:
                props.update(hint=hint, persistentHint=True)
            return {"component": "VTextField", "props": props}

        def switch(model: str, label: str, hint: str = "") -> dict:
            props = {"model": model, "label": label, "density": "comfortable", "hideDetails": "auto"}
            if hint:
                props.update(hint=hint, persistentHint=True)
            return {"component": "VSwitch", "props": props}

        fields = [
            column({
                "component": "VSelect",
                "props": {
                    "model": f"{scope}_fields", "label": f"{label}监控字段",
                    "multiple": True, "chips": True, "closableChips": True,
                    "variant": "outlined", "density": "comfortable", "hideDetails": "auto",
                    "items": [{"title": field.label, "value": key}
                              for key, field in FIELDS.items() if field.scope == scope],
                },
            }, sm=12 if scope == "episode" else 6, md=12 if scope == "episode" else 6)
            for scope, label in SCOPES.items()
        ]
        form = [{"component": "VForm", "props": {"class": "tvmetadatagate-config"}, "content": [
            {"component": "style", "props": {"textContent": _FORM_STYLE}},
            section("检查规则", [
                column(switch("enabled", "启用插件"), sm=6, md=4),
                column(switch(
                    "run_once", "立即运行一次", "启用插件并保存后执行，提交成功后自动关闭。",
                ), sm=6, md=8),
                column({
                    "component": "VCronField",
                    "props": {
                        "model": "check_cron", "label": "定时检查（Cron）",
                        "variant": "outlined", "density": "comfortable", "hideDetails": "auto",
                        "hint": f"使用 MoviePilot 时区，留空默认 {_DEFAULT_CRON}（每 6 小时）。",
                        "persistentHint": True,
                    },
                }, sm=6, md=4),
                column(number("watch_days", "最长监控天数", 1, 365), sm=6, md=4),
                column(number(
                    "min_season_year", "最低季首播年份", 0, 2200,
                    "按本次入库的季判断，0 或留空表示不限。",
                ), md=4),
            ]),
            section("监控字段", fields),
            section("运行选项", [
                column(switch("require_chinese_overview", "要求中文单集简介")),
                column(switch("preview_only", "仅预览", "记录缺项，暂不改名或写入资料。")),
                column(number("wait_notice_hours", "等待通知（小时）", 0, 720, "0 表示不通知。"),
                       sm=6, md=4),
            ]),
        ]}]
        return form, {key: value.copy() if isinstance(value, list) else value for key, value in _DEFAULTS.items()}

    def get_api(self) -> list[dict]:
        return []

    def get_page(self) -> list[dict]:
        rows = self._ledger.list_recent() if self._ledger else []
        if not rows:
            return [{"component": "VAlert", "props": {"type": "info", "text": "暂无需要补资料的新入库剧集"}}]

        def table_row(tag: str, values: tuple[str, ...]) -> dict:
            return {"component": "tr", "content": [{"component": tag, "text": value} for value in values]}

        next_check = None
        if self.get_state():
            now = datetime.now(self._trigger.timezone)
            next_check = self._trigger.get_next_fire_time(None, now)

        items = []
        for row in rows:
            updated = "、".join(FIELDS[key].label for key, value in row.data.get("field_states", {}).items()
                               if value == "updated" and key in FIELDS)
            deadline = self._deadline(row.data) if row.data.get("id") else None
            scheduled = "—"
            if (row.state in ("inspect_pending", "refresh_pending") and next_check is not None
                    and deadline is not None and next_check.timestamp() < deadline.timestamp()):
                scheduled = next_check.strftime("%Y-%m-%d %H:%M")
            items.append(table_row("td", (
                Path(row.data.get("path", "")).name,
                _STATES.get(row.state, row.state),
                row.reason,
                updated,
                scheduled,
                deadline.strftime("%Y-%m-%d %H:%M") if deadline else "",
            )))
        # MoviePilot's PageRender always supplies a default slot.
        return [{"component": "VTable", "props": {"density": "compact", "fixedHeader": True, "height": "55vh"},
                 "content": [
                     {"component": "thead", "content": [
                         table_row("th", ("资源", "状态", "处理结果", "已补字段", "下次检查时间", "监控截止")),
                     ]},
                     {"component": "tbody", "content": items},
                 ]}]

    def scan_pending(self, *, wait_for_scan: bool = False) -> None:
        if not self.get_state() or self._ledger is None or self._scan_lock is None:
            return
        if not self._scan_lock.acquire(blocking=wait_for_scan):
            return
        try:
            if not self.get_state():
                return
            roots = self._library_roots()
            imported = self._collect(roots)
            available = self._ledger.list_recent(active_only=True, limit=_RECHECK_LIMIT)
            for item in available:
                try:
                    self._recheck_item(item)
                except Exception as exc:
                    latest = self._ledger.get(item.key)
                    logger.warning(f"[{self.plugin_name}] 检查失败：{item.data.get('path')}；{exc}")
                    if latest:
                        self._ledger.put(item.key, latest.state, str(exc), latest.data)
                try:
                    self._notify(self._ledger.get(item.key))
                except Exception as exc:
                    logger.warning(f"[{self.plugin_name}] 等待提醒失败：{exc}")
            logger.info(f"[{self.plugin_name}] 入库后扫描完成，新记录 {imported} 条，检查 {len(available)} 条")
        finally:
            self._scan_lock.release()

    @staticmethod
    def _library_roots() -> set[tuple[str, str]]:
        return {
            (_text(_value(row, "library_storage")) or "local", _text(_value(row, "library_path")))
            for row in SystemConfigOper().get(SystemConfigKey.Directories) or []
            if _text(_value(row, "media_type")) in (MediaType.TV.value, "TV")
            and _value(row, "library_path")
        }

    def _collect(self, roots: set[tuple[str, str]]) -> int:
        after = self._ledger.cursor((time.strftime("%Y-%m-%d %H:%M:%S"), 0))
        through = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - _INTAKE_DELAY_SECONDS))
        if not roots:
            logger.warning(f"[{self.plugin_name}] 未找到已配置的电视剧媒体库，保留检查进度")
            return 0
        seen = 0
        for row in new_tv_transfers(after, through, _SCAN_LIMIT):
            watermark = (row["date"], row["id"])
            work = self._new_work(row, roots)
            if work:
                key = f"history:{watermark[1]}:{watermark[0]}"
                if not self._ledger.get(key):
                    self._ledger.put(key, "inspect_pending", "等待核对所选刮削字段", work)
                    seen += 1
            self._ledger.advance_cursor(watermark)
        return seen

    @staticmethod
    def _new_work(row: dict, roots: set[tuple[str, str]]) -> dict | None:
        if row.get("origin") == "external":
            return None
        target = row.get("dest_fileitem")
        if not isinstance(target, dict) or target.get("type") != "file":
            return None
        storage = _text(row.get("dest_storage"))
        dest = _text(row.get("dest"))
        source = _text(row.get("src"))
        if (
            storage not in ("local", "u115") or target.get("storage") != storage
            or target.get("path") != dest or not source or not row.get("media_id")
            or (storage == "u115" and not target.get("fileid"))
        ):
            return None
        candidates = [
            root for kind, root in roots if kind == storage and target_path(dest, root, storage)
        ]
        if not candidates:
            return None
        root = max(candidates, key=lambda value: len(Path(value).parts))
        return {
            "id": row["id"], "date": row["date"], "src": source, "path": dest,
            "fileid": _text(target.get("fileid")), "library_storage": storage, "library_path": root,
            "media_source": _text(row.get("media_source")), "media_id": _text(row.get("media_id")),
            "episode_group": _text(row.get("episode_group")),
            "seasons": _text(row.get("seasons")), "episodes": _text(row.get("episodes")),
        }

    @staticmethod
    def _episodes(data: dict) -> tuple[int, set[int]]:
        if data.get("episode_group"):
            raise ValueError("使用了自定义分集组，暂无法核对 TMDB 原季集")
        seasons = parse_season_numbers(data["seasons"])
        episodes = parse_episode_numbers(data["episodes"])
        if data["seasons"] and len(seasons) != 1:
            raise ValueError("整理历史未记录唯一季号")
        if data["episodes"] and not episodes:
            raise ValueError("整理历史的集号格式无法核对")
        if seasons and episodes:
            return seasons[0], episodes
        meta = MetaInfoPath(Path(data["path"]))
        season = seasons[0] if seasons else meta.begin_season
        if season is None:
            season = 1
        if episodes:
            return season, episodes
        if meta.begin_episode is None:
            raise ValueError("无法从整理历史或文件名确认集号")
        end = meta.end_episode or meta.begin_episode
        if end < meta.begin_episode or end - meta.begin_episode > 500:
            raise ValueError("文件名中的集号范围无法核对")
        return season, set(range(meta.begin_episode, end + 1))

    def _metadata(self, data: dict, season: int, episode: int | None, todo: set[str]) -> tuple[int | None, dict]:
        source = MediaSource(data["media_source"])
        if source == MediaSource.TMDB:
            tmdb_id = int(data["media_id"])
        else:
            media = MediaChain().recognize_media(
                mtype=MediaType.TV, media_source=source, media_id=data["media_id"], cache=False,
            )
            tmdb_id = _value(media, "tmdb_id")
            if not tmdb_id:
                raise ValueError("当前媒体缺少可核对的 TMDB 编号")
        api = TmdbApi()
        detail = api.get_tv_season_detail(int(tmdb_id), season)
        if not isinstance(detail, dict) or not detail:
            raise ValueError("暂时无法取得 TMDB 季集资料")
        year = season_year(detail)
        if self._min_year and (year is None or year < self._min_year):
            return year, {}
        rows = detail.get("episodes") or ()
        one_episode = next((row.copy() for row in rows if isinstance(row, dict)
                            and episode is not None and row.get("episode_number") == episode), {})
        show = {}
        if any(FIELDS[key].scope == "tv" for key in todo):
            try:
                show = api.get_info(MediaType.TV, int(tmdb_id)) or {}
            except Exception as exc:
                logger.warning(f"[{self.plugin_name}] 暂时无法读取整剧 TMDB 资料：{exc}")
        if self._chinese_overview and "episode_overview" in todo and one_episode:
            try:
                result = api.episode_obj.translations(int(tmdb_id), season, episode)
                translations = _value(result, "translations", [])
                one_episode["overview"] = next((
                    _value(_value(row, "data"), "overview") for row in translations
                    if _value(row, "iso_639_1") == "zh" and has_text(_value(_value(row, "data"), "overview"))
                ), None)
            except Exception as exc:
                logger.warning(f"[{self.plugin_name}] 暂时无法读取中文简介：{exc}")
                one_episode["overview"] = None
        needs = {"episode": one_episode, "season": detail, "tv": show}
        return year, {key: source_value(key, needs[FIELDS[key].scope]) for key in todo}

    def _deadline(self, data: dict) -> datetime:
        return datetime.fromisoformat(data["date"]) + timedelta(days=self._watch_days)

    def _current_history(self, data: dict) -> bool:
        current = TransferHistoryOper().get_by_id(data["id"])
        known = {data["path"], *(
            step["new"] for step in data.get("rename_plan", ()) if "history_id" in step
        )}
        return bool(
            current and _value(current, "status") and _value(current, "date") == data["date"]
            and _value(current, "src") == data["src"] and _value(current, "dest") in known
            and _value(current, "dest_storage") == data["library_storage"]
            and _text(_value(current, "media_source")) == data["media_source"]
            and _text(_value(current, "media_id")) == data["media_id"]
            and (not data.get("fileid") or _text(_value(_value(current, "dest_fileitem"), "fileid")) == data["fileid"])
        )

    def _save(self, key: str, data: dict, reason: str = "等待下一轮检查") -> None:
        self._ledger.put(key, "refresh_pending", reason, data)

    @staticmethod
    def _unfinished(data: dict, selected: tuple[str, ...]) -> list[str]:
        return [key for key in selected if data.get("field_states", {}).get(key) not in ("present", "updated")]

    def _recheck_item(self, item: WorkItem) -> None:
        data = item.data
        if "id" not in data:
            self._ledger.put(item.key, "deferred", "旧暂存策略记录，请通过 MoviePilot 整理历史查看", data)
            return
        if not self._current_history(data):
            self._ledger.put(item.key, "superseded", "当前整理记录已变化", data)
            return

        deadline = self._deadline(data)
        configured = (data["library_storage"], data["library_path"]) in self._library_roots()
        if datetime.now(deadline.tzinfo) >= deadline:
            self._expire(item.key, data, resume=configured)
            return
        if not configured:
            raise ValueError("原电视剧媒体库已从 MoviePilot 目录配置移除")
        chosen = self._selected_fields
        if not chosen and not any(data.get(key) for key in ("nfo_plans", "rename_plan", "writing_images")):
            self._ledger.put(item.key, "complete", "未选择监控字段", data)
            return

        season, episodes = self._episodes(data)
        episode = next(iter(episodes)) if len(episodes) == 1 else None
        states = data.setdefault("field_states", {})
        if ("episode_title" in chosen and states.get("episode_title") == "present"
                and not data.get("episode_title_verified")):
            # Older versions could accept an identical placeholder from TMDB.
            del states["episode_title"]
        todo = set(self._unfinished(data, chosen))
        year, payload = self._metadata(data, season, episode, todo)
        if self._min_year and year is None:
            self._save(item.key, data, "待确认本次入库季的首播年份")
            return
        if year is not None and self._min_year and year < self._min_year:
            self._settle_started(item.key, data, season, episode)
            self._ledger.put(item.key, "filtered", f"该季首播于 {year} 年，早于 {self._min_year} 年", data)
            return

        self._settle_started(item.key, data, season, episode)
        sidecars = LibrarySidecars(data, season, episode)
        errors = []
        for scope in SCOPES:
            keys = [key for key in self._unfinished(data, chosen) if FIELDS[key].scope == scope]
            if not keys:
                continue
            nfo_keys = [key for key in keys if FIELDS[key].tags]
            image_keys = [key for key in keys if FIELDS[key].image]
            if nfo_keys:
                try:
                    if scope in data.get("nfo_plans", {}):
                        raise ValueError("有一次较早的 NFO 写入待恢复")
                    self._update_text(item.key, data, sidecars, scope, nfo_keys, payload)
                except Exception as exc:
                    errors.append(f"{SCOPES[scope]} NFO：{exc}")
            for key in image_keys:
                try:
                    self._update_image(item.key, data, sidecars, key, payload[key])
                except Exception as exc:
                    errors.append(f"{FIELDS[key].label}：{exc}")

        episode_write = "episode" in data.get("nfo_plans", {}) or "episode_still" in data.get("writing_images", {})
        if data.get("name_dirty") and not self._preview and not episode_write:
            try:
                self._update_name(item.key, data)
            except Exception as exc:
                errors.append(f"文件名待更新：{exc}")
        waiting = self._unfinished(data, chosen)
        if waiting or errors or data.get("name_dirty") or data.get("rename_plan"):
            missing = "、".join(FIELDS[key].label for key in waiting)
            reason = "；".join(([f"待补：{missing}"] if missing else []) + errors)
            self._save(item.key, data, reason or "已补字段，等待更新文件名")
            return
        done = any(value == "updated" for value in states.values())
        self._ledger.put(item.key, "updated" if done else "complete", "所选字段已齐全", data)

    def _mark_existing(self, data: dict, key: str) -> None:
        states = data["field_states"]
        if states.get(key) == "waiting":
            data["name_dirty"] = True
        states[key] = "present"

    def _update_text(self, work_key: str, data: dict, sidecars, scope: str, keys: list[str], payload: dict) -> None:
        have = set(sidecars.nfo_values(scope, keys))
        for key in have:
            self._mark_existing(data, key)
        if "episode_title" in have:
            data["episode_title_verified"] = True
        todo = [key for key in keys if key not in have and payload.get(key)]
        for key in keys:
            if key not in have:
                data["field_states"][key] = "waiting"
        if not todo or self._preview:
            return
        values = {key: payload[key] for key in todo}
        plans = data.setdefault("nfo_plans", {})
        plans[scope] = sidecars.plan_nfo(scope, values)
        self._save(work_key, data, f"准备补写{SCOPES[scope]} NFO")
        self._finish_nfo(work_key, data, sidecars, scope)

    def _finish_nfo(self, work_key: str, data: dict, sidecars, scope: str) -> None:
        plan = data["nfo_plans"][scope]
        sidecars.apply_nfo(plan)
        for key in plan["fields"]:
            data["field_states"][key] = "updated"
        del data["nfo_plans"][scope]
        data["name_dirty"] = True
        self._save(work_key, data, f"已补写{SCOPES[scope]} NFO")

    def _update_image(self, work_key: str, data: dict, sidecars, key: str, value: str | None) -> None:
        pending = data.setdefault("writing_images", {})
        if sidecars.image_exists(key):
            if key in pending:
                del pending[key]
                data["field_states"][key] = "updated"
                data["name_dirty"] = True
                self._save(work_key, data, f"已补充{FIELDS[key].label}")
            else:
                self._mark_existing(data, key)
            return
        data["field_states"][key] = "waiting"
        if not value or self._preview:
            return
        pending[key] = value
        self._save(work_key, data, f"准备补充{FIELDS[key].label}")
        sidecars.write_image(key, value)
        del pending[key]
        data["field_states"][key] = "updated"
        data["name_dirty"] = True
        self._save(work_key, data, f"已补充{FIELDS[key].label}")

    def _update_name(self, work_key: str, data: dict) -> None:
        if "rename_plan" not in data:
            target = {key: data[key] for key in ("id", "src", "path", "fileid")}
            data["rename_plan"] = build_rename_plan([target], data)
            self._save(work_key, data, "已生成文件名更新计划")
        paths = apply_rename_plan(data["rename_plan"], data)
        if len(paths) != 1:
            raise ValueError("改名结果与入库记录不一一对应")
        data["path"] = paths[0]
        del data["rename_plan"]
        data["name_dirty"] = False
        self._save(work_key, data, "已核对当前模板下的文件名")

    def _settle_started(self, work_key: str, data: dict, season: int, episode: int | None) -> None:
        if self._preview:
            return
        if data.get("rename_plan"):
            self._update_name(work_key, data)
        if data.get("nfo_plans"):
            sidecars = LibrarySidecars(data, season, episode)
            for scope in list(data["nfo_plans"]):
                try:
                    self._finish_nfo(work_key, data, sidecars, scope)
                except Exception as exc:
                    logger.warning(f"[{self.plugin_name}] {SCOPES[scope]} NFO 待恢复：{exc}")

    def _expire(self, key: str, data: dict, *, resume: bool) -> None:
        pending = "、".join(FIELDS[field].label for field in self._unfinished(data, self._selected_fields))
        reason = f"监控到期，未补齐：{pending}" if pending else "监控到期"
        if resume and (data.get("rename_plan") or data.get("nfo_plans")):
            try:
                season, episodes = self._episodes(data)
                self._settle_started(key, data, season, next(iter(episodes)) if len(episodes) == 1 else None)
            except Exception as exc:
                reason += f"；已开始的写入需要人工核对：{exc}"
        if data.get("rename_plan") or data.get("nfo_plans") or data.get("writing_images"):
            reason += "；有未结算的写入记录"
        self._ledger.put(key, "expired", reason, data)

    def _notify(self, item: WorkItem | None) -> None:
        if (
            self._preview or not self._notice_hours or item is None
            or item.state not in ("inspect_pending", "refresh_pending") or item.notified
            or time.time() - item.first_seen < self._notice_hours * 3600
        ):
            return
        self.post_message(
            mtype=MessageType.Plugin, title="剧集元数据等待提醒",
            text=f"{Path(item.data['path']).name}：{item.reason}",
        )
        self._ledger.mark_notified(item.key)
