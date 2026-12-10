"""Read and merge scoped Kodi/MoviePilot sidecars, preserving unrelated fields."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from app.chain.scraping import ScrapingChain
from app.chain.storage import StorageChain
from app.domain.metainfo import MetaInfo

from .fields import FIELDS, is_present
from .library import target_path

_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_NFO_LIMIT = 256 * 1024
_XML_TAGS = {"episode": "episodedetails", "season": "season", "tv": "tvshow"}


def merge_nfo(
    original: bytes | None, scope: str, values: dict[str, str], *, season: int, episode: int | None,
) -> bytes:
    if original:
        document = parse_nfo(original, scope, season, episode)
    else:
        document = ET.Element(_XML_TAGS[scope])
        if scope == "episode":
            ET.SubElement(document, "season").text = str(season)
            ET.SubElement(document, "episode").text = str(episode)
        if scope == "season":
            ET.SubElement(document, "seasonnumber").text = str(season)
    for field_id, value in values.items():
        field = FIELDS[field_id]
        if field.scope != scope or not field.tags:
            raise ValueError("刮削字段与目标文件类型不一致")
        # Existing nonblank aliases and duplicate metadata are preserved.
        for tag in field.tags:
            node = document.find(tag)
            if node is None:
                ET.SubElement(document, tag).text = value
            elif not is_present(field_id, node.text, episode):
                node.text = value
    return ET.tostring(document, encoding="utf-8", xml_declaration=True)


def parse_nfo(content: bytes, scope: str, season: int, episode: int | None) -> ET.Element:
    if not content or len(content) > _NFO_LIMIT or b"\x00" in content:
        raise ValueError("不支持此 NFO 的大小或编码")
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", content, re.I):
        raise ValueError("NFO 含不支持的 XML 声明")
    tree = ET.fromstring(content, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True)))
    if tree.tag != _XML_TAGS[scope]:
        raise ValueError("现有 NFO 的类型与入库记录不一致")
    expected = {"season": season, "episode": episode} if scope == "episode" else (
        {"seasonnumber": season} if scope == "season" else {}
    )
    for tag, value in expected.items():
        actual = (tree.findtext(tag) or "").strip()
        if actual and (not actual.isdecimal() or int(actual) != value):
            raise ValueError("现有 NFO 的季集与入库记录不一致")
    return tree


class LibrarySidecars:
    def __init__(self, data: dict, season: int, episode: int | None):
        self.storage = data["library_storage"]
        self.root = data["library_path"]
        self.video = self._path(data["path"])
        self.season = season
        self.episode = episode
        self.chain = StorageChain()
        self.scraper = ScrapingChain()
        item = self._item(self.video)
        if not item or item.type != "file":
            raise ValueError("媒体库视频暂不可用")
        if data.get("fileid") and str(item.fileid) != data["fileid"]:
            raise ValueError("媒体库视频已被替换")

    def _path(self, path: Path | str) -> Path:
        verified = target_path(str(path), self.root, self.storage)
        if verified is None:
            raise ValueError("刮削目标不在已配置的媒体库范围内")
        return Path(verified)

    def _item(self, path: Path):
        item = self.chain.get_file_item(storage=self.storage, path=self._path(path))
        if item and Path(item.path).name != path.name:
            raise ValueError("存储返回的路径与刮削目标不一致")
        return item

    def _folder(self, path: Path):
        folder = self._item(path)
        if not folder or folder.type != "dir":
            raise ValueError("刮削目标目录暂不可用")
        return folder

    def base(self, scope: str) -> Path:
        if scope == "episode":
            if self.episode is None:
                raise ValueError("单个文件包含多集，无法安全对应同名的单集刮削文件")
            return self.video
        parent = self.video.parent
        match = re.fullmatch(r"(?:season\s*|s|第\s*)(\d+)(?:\s*季)?", parent.name, re.I)
        folder_season = int(match.group(1)) if match else (
            0 if parent.name.casefold() in {"specials", "sps", "特别篇"} else MetaInfo(parent.name).begin_season
        )
        if folder_season == self.season:
            return self._path(parent if scope == "season" else parent.parent)
        if scope == "tv" and self._item(parent / "tvshow.nfo"):
            return self._path(parent)
        raise ValueError("无法从已入库文件确认同季或整剧目录")

    def nfo_path(self, scope: str) -> Path:
        base = self.base(scope)
        if scope == "episode":
            return self._path(base.with_suffix(".nfo"))
        return self._path(base / ("season.nfo" if scope == "season" else "tvshow.nfo"))

    def _read(self, path: Path) -> tuple[bytes | None, str | None]:
        item = self._item(path)
        if not item:
            return None, None
        if item.type != "file":
            raise ValueError("刮削文件名被目录占用")
        if item.size is not None and item.size > _NFO_LIMIT:
            raise ValueError("NFO 大小超过读取上限")
        if self.storage == "local":
            with path.open("rb") as stream:
                content = stream.read(_NFO_LIMIT + 1)
        else:
            if item.size is None:
                raise ValueError("无法核对云盘 NFO 大小")
            if item.size == 0:
                return b"", str(item.fileid or "")
            with TemporaryDirectory(prefix="tvmetadata-nfo-") as folder:
                directory = Path(folder).resolve()
                downloaded = self.chain.download_file(fileitem=item, path=directory)
                if not downloaded or not Path(downloaded).resolve().is_relative_to(directory):
                    raise ValueError("无法读取云盘 NFO")
                with Path(downloaded).open("rb") as stream:
                    content = stream.read(_NFO_LIMIT + 1)
        if len(content) > _NFO_LIMIT:
            raise ValueError("NFO 大小超过读取上限")
        return content, str(item.fileid or "")

    def nfo_values(self, scope: str, field_ids: list[str]) -> list[str]:
        content, _ = self._read(self.nfo_path(scope))
        if not content:
            return []
        document = parse_nfo(content, scope, self.season, self.episode)
        return [
            key for key in field_ids if any(
                is_present(key, document.findtext(tag), self.episode)
                for tag in FIELDS[key].tags
            )
        ]

    def _image_target(self, field_id: str) -> tuple[Path, tuple[str, ...]]:
        scope = FIELDS[field_id].scope
        base = self.base(scope)
        if scope == "episode":
            return base.with_suffix(".jpg"), (base.stem, base.stem + "-thumb")
        return base / "poster.jpg", ("poster",)

    def image_exists(self, field_id: str) -> bool:
        path, stems = self._image_target(field_id)
        folder = self._folder(path.parent)
        siblings = self.chain.list_files(fileitem=folder, recursion=False)
        if siblings is None:
            raise ValueError("无法读取刮削图片目录")
        for item in siblings:
            if item.type != "file" or not item.path or item.size == 0:
                continue
            child = Path(item.path)
            if child.parent == path.parent and child.stem in stems and child.suffix.lower() in _IMAGE_EXTENSIONS:
                self._path(child)
                return True
        return False

    def _check_policy(self, scope: str, kind: str) -> None:
        if self.scraper.scraping_policies.option(scope, kind).is_skip:
            raise ValueError(f"MoviePilot 已关闭 {scope}/{kind} 刮削")

    def write_image(self, field_id: str, value: str) -> None:
        field = FIELDS[field_id]
        self._check_policy(field.scope, field.image)
        if self.image_exists(field_id):
            return
        path, _ = self._image_target(field_id)
        self._path(path)
        folder = self._folder(path.parent)
        self.scraper._download_and_save_image(folder, path, f"https://image.tmdb.org/t/p/original{value}")
        if not self.image_exists(field_id):
            raise ValueError(f"{field.label}尚未确认写入")

    def plan_nfo(self, scope: str, values: dict[str, str]) -> dict:
        self._check_policy(scope, "nfo")
        path = self.nfo_path(scope)
        old, fileid = self._read(path)
        new = merge_nfo(old, scope, values, season=self.season, episode=self.episode)
        digest = hashlib.sha256(new).hexdigest()
        token = hashlib.sha256(str(path).encode()).hexdigest()[:12]
        if self.storage != "local" and old is not None and not fileid:
            raise ValueError("无法确认原云盘 NFO 文件标识")
        return {
            "path": str(path), "scope": scope, "fields": list(values), "digest": digest,
            "original": hashlib.sha256(old).hexdigest() if old is not None else None,
            "original_id": fileid, "content": new.decode("utf-8"),
            "stage": f".tvmeta-{token}-{digest[:10]}.nfo",
            "backup": f".tvmeta-{token}-{digest[:10]}.bak",
        }

    def apply_nfo(self, plan: dict) -> None:
        path = self._path(plan["path"])
        if path != self.nfo_path(plan["scope"]):
            raise ValueError("待补写 NFO 的目标已变化")
        old, fileid = self._read(path)
        digest = hashlib.sha256(old).hexdigest() if old is not None else None
        if self.storage == "local":
            if digest == plan["digest"]:
                return
            if digest != plan["original"]:
                raise ValueError("NFO 已被其他整理流程更新，请重新核对字段")
            self._upload(path, plan["content"])
        else:
            self._apply_cloud_nfo(path, digest, fileid, plan)
        current, _ = self._read(path)
        if current is None or hashlib.sha256(current).hexdigest() != plan["digest"]:
            raise ValueError("NFO 写入结果暂未确认")

    def _upload(self, path: Path, text: str) -> None:
        with TemporaryDirectory(prefix="tvmetadata-write-") as folder:
            source = Path(folder) / path.name
            source.write_text(text, encoding="utf-8")
            if not self.chain.upload_file(fileitem=self._folder(path.parent), path=source, new_name=path.name):
                raise ValueError("MoviePilot 未确认 NFO 上传结果")

    def _apply_cloud_nfo(self, path: Path, digest: str | None, fileid: str | None, plan: dict) -> None:
        stage = self._path(path.with_name(plan["stage"]))
        backup = self._path(path.with_name(plan["backup"]))
        if digest != plan["digest"]:
            if digest is not None and (digest != plan["original"] or fileid != plan["original_id"]):
                raise ValueError("云盘 NFO 已被其他整理流程更新，请重新核对字段")
            staged, staged_id = self._read(stage)
            if staged is None:
                self._upload(stage, plan["content"])
                staged, staged_id = self._read(stage)
            if not staged_id or hashlib.sha256(staged or b"").hexdigest() != plan["digest"]:
                raise ValueError("无法确认云盘暂存 NFO")
            saved = self._item(backup)
            if saved and str(saved.fileid) != plan["original_id"]:
                raise ValueError("云盘 NFO 备份名称已被占用")
            if digest is not None:
                if saved or not self.chain.rename_file(fileitem=self._item(path), name=backup.name):
                    raise ValueError("无法备份原云盘 NFO")
                saved = self._item(backup)
            if plan["original_id"] and (not saved or str(saved.fileid) != plan["original_id"]):
                raise ValueError("云盘原 NFO 备份暂未确认")
            if self._item(path):
                raise ValueError("云盘 NFO 目标名称已被占用")
            if not self.chain.rename_file(fileitem=self._item(stage), name=path.name):
                raise ValueError("云盘补写 NFO 暂未确认")
        verified, _ = self._read(path)
        if verified is None or hashlib.sha256(verified).hexdigest() != plan["digest"]:
            raise ValueError("云盘 NFO 新内容暂未确认")
        # Only remove the backup that belongs to this recorded operation.
        saved = self._item(backup)
        if saved and str(saved.fileid) == plan["original_id"] and not self.chain.delete_file(saved):
            raise ValueError("云盘新 NFO 已写入，原备份待清理")
