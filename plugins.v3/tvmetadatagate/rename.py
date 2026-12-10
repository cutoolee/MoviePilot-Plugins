"""Reapply MoviePilot's file naming template to a known library item."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from sqlalchemy import update

from app.chain.media import MediaChain
from app.chain.storage import StorageChain
from app.chain.transfer import TransferChain
from app.db.models.transferhistory import TransferHistory
from app.db.uow import run_sync_transaction
from app.domain.metainfo import MetaInfoPath
from app.schemas.types import MediaSource, MediaType

from .library import target_path

_SUBTITLE_SUFFIXES = {".srt", ".ass", ".ssa", ".vtt", ".sup", ".sub", ".idx"}
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


def _sidecar_tail(video: Path, sibling: str) -> str:
    if not sibling.startswith(video.stem):
        return ""
    tail = sibling[len(video.stem):]
    suffix = Path(sibling).suffix.lower()
    if tail.lower() == ".nfo" or (
        tail.startswith(".") and suffix in _SUBTITLE_SUFFIXES
    ) or (tail[:tail.rfind(".")].lower() in ("", "-thumb") and suffix in _IMAGE_SUFFIXES):
        return tail
    return ""


def _episode_identity(meta) -> tuple:
    season = meta.begin_season if meta.begin_season is not None else 1
    return season, meta.begin_episode, meta.end_episode or meta.begin_episode


def _identity(storage: str, path: Path, item) -> str:
    if storage == "local":
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"目标不是普通文件：{path.name}")
        return f"{info.st_dev}:{info.st_ino}"
    if storage == "u115" and item.fileid:
        return str(item.fileid)
    raise ValueError(f"存储 {storage} 无法确认文件标识")


def _entry(chain, storage: str, path: Path):
    item = chain.get_file_item(storage=storage, path=path)
    if item and Path(item.path).name != path.name:
        raise ValueError(f"存储返回了不同名称的文件：{path.name}")
    return item


def build_rename_plan(targets: list[dict], data: dict) -> list[dict]:
    """Build the entire rename batch before touching media or sidecars."""
    storage = data["library_storage"]
    root = data["library_path"]
    chain = StorageChain()
    mediachain = MediaChain()
    transfer = TransferChain()
    source = MediaSource(data["media_source"])
    plan = []
    siblings = {}
    for target in targets:
        path = target_path(target["path"], root, storage)
        if path is None:
            raise ValueError("待改名文件超出原媒体库")
        old = Path(path)
        item = _entry(chain, storage, old)
        if not item or item.type != "file":
            raise ValueError(f"待改名视频暂不可用：{old.name}")
        if target.get("fileid") and str(item.fileid) != target["fileid"]:
            raise ValueError(f"目标视频已被替换：{old.name}")
        meta = MetaInfoPath(Path(target["src"]))
        library_meta = MetaInfoPath(old)
        if not meta.begin_episode or not library_meta.begin_episode:
            raise ValueError(f"无法核对原集号，暂缓重命名：{old.name}")
        if _episode_identity(meta) != _episode_identity(library_meta):
            meta = library_meta
        media = mediachain.recognize_media(
            meta=meta, mtype=MediaType.TV, media_source=source, media_id=data["media_id"],
            episode_group=data.get("episode_group") or None, cache=False,
        )
        proposed = transfer.recommend_name(meta=meta, mediainfo=media) if media else None
        name = Path(proposed).name if proposed else ""
        if (
            not name or name in {".", ".."} or "\\" in name or any(ord(c) < 32 for c in name)
            or Path(name).suffix.lower() != old.suffix.lower()
        ):
            raise ValueError(f"MoviePilot 未生成有效的视频文件名：{old.name}")
        new = old.with_name(name)
        if _episode_identity(MetaInfoPath(new)) != _episode_identity(library_meta):
            raise ValueError(f"新文件名的季集与整理记录不一致：{name}")
        if storage == "local" and old.resolve() == Path(target["src"]).resolve():
            raise ValueError(f"媒体库文件与下载源路径相同：{old.name}")
        plan.append({
            "old": str(old), "new": str(new), "identity": _identity(storage, old, item),
            "history_id": target["id"],
        })
        if old == new:
            continue
        if old.parent not in siblings:
            folder = _entry(chain, storage, old.parent)
            if not folder or folder.type != "dir":
                raise ValueError(f"无法读取目标视频所在目录：{old.parent.name}")
            listed = chain.list_files(fileitem=folder, recursion=False)
            if listed is None:
                raise ValueError(f"无法核对目标视频的字幕和刮削文件：{old.name}")
            siblings[old.parent] = listed
        for sidecar in siblings[old.parent]:
            if sidecar.type != "file" or not sidecar.path:
                continue
            side = Path(sidecar.path)
            if side.parent != old.parent or side == old:
                continue
            tail = _sidecar_tail(old, side.name)
            if tail:
                plan.append({
                    "old": str(side), "new": str(new.with_name(new.stem + tail)),
                    "identity": _identity(storage, side, sidecar),
                })
    sources = [step["old"] for step in plan]
    destinations = [step["new"] for step in plan]
    if len(set(sources)) != len(sources) or len(set(destinations)) != len(destinations):
        raise ValueError("改名计划中存在同名文件或共享字幕，需要人工核对")
    return plan


def _validate_step(chain, storage: str, root: str, step: dict):
    old, new = Path(step["old"]), Path(step["new"])
    if old.parent != new.parent or any(
        target_path(str(path), root, storage) is None for path in (old, new)
    ):
        raise ValueError("改名目标超出原媒体库目录")
    old_item = _entry(chain, storage, old)
    new_item = _entry(chain, storage, new) if new != old else old_item
    if new_item and _identity(storage, new, new_item) != step["identity"]:
        raise ValueError(f"新名称已被其他文件占用：{new.name}")
    if old_item and _identity(storage, old, old_item) != step["identity"]:
        raise ValueError(f"原文件已被替换：{old.name}")
    if old_item and new_item and old != new and storage != "local":
        raise ValueError(f"无法区分云盘旧名称与新名称：{new.name}")
    if not old_item and not new_item:
        raise ValueError(f"找不到预期文件：{old.name}")
    return old_item, new_item


def apply_rename_plan(plan: list[dict], data: dict) -> list[str]:
    """Apply the frozen plan in place. An interrupted run resumes by file identity."""
    storage = data["library_storage"]
    root = data["library_path"]
    chain = StorageChain()
    for step in plan:
        _validate_step(chain, storage, root, step)

    changes = []
    for step in plan:
        old, new = Path(step["old"]), Path(step["new"])
        old_item, new_item = _validate_step(chain, storage, root, step)
        if old != new and old_item:
            if storage == "local":
                if not new_item:
                    os.link(old, new, follow_symlinks=False)
                if _identity(storage, new, None) != step["identity"]:
                    raise ValueError(f"无法确认新文件：{new.name}")
                old.unlink()
            elif not chain.rename_file(fileitem=old_item, name=new.name):
                raise ValueError(f"存储改名失败：{old.name}")
        _, current = _validate_step(chain, storage, root, step)
        if not current:
            raise ValueError(f"存储暂未确认改名结果：{new.name}")
        if "history_id" in step:
            changes.append((step["history_id"], old, new, current))
    _update_history(changes, storage)
    return [str(new) for _, _, new, _ in changes]


def _update_history(changes: list[tuple], storage: str) -> None:
    """Keep MoviePilot's existing success history aligned with the verified moved path."""
    def write(session):
        for history_id, old, new, item in changes:
            if old == new:
                continue
            record = session.get(TransferHistory, history_id)
            if not record or not record.status or record.dest_storage != storage:
                raise ValueError("整理成功记录已变化")
            if record.dest == str(new):
                continue
            statement = (
                update(TransferHistory)
                .where(
                    TransferHistory.id == history_id, TransferHistory.status.is_(True),
                    TransferHistory.dest == str(old), TransferHistory.dest_storage == storage,
                )
                .values(dest=str(new), dest_fileitem=item.model_dump(mode="json"))
            )
            if session.execute(statement).rowcount != 1:
                raise ValueError("整理记录的目标路径已变化")
    run_sync_transaction(write)
