# -*- coding: utf-8 -*-
"""
清理服务 —— 缩略图缓存生命周期管理的统一入口。

负责缩略图缓存及其 `.meta` sidecar 的成对清理、孤儿缓存回收与全库清空；
磁盘文件删除/回收站操作统一由 `app.services.file_ops` 实现。
"""

import logging
import os
from pathlib import Path
from typing import Optional

from app.db.engine import DatabaseManager

logger = logging.getLogger(__name__)

# 缩略图缓存目录：由 main.py 在加载配置后注入（否则回退到旧默认值）
_configured_cache_dir: Optional[Path] = None
_DEFAULT_CACHE_DIR = Path("data/.thumbnails")


def configure_thumbnail_cache_dir(cache_dir) -> None:
    """注入配置中的缩略图缓存目录（config.thumbnail_cache_dir）。

    未注入时回退到 data/.thumbnails，保证独立调用（测试/脚本）仍可用。
    """
    global _configured_cache_dir
    _configured_cache_dir = Path(cache_dir) if cache_dir else None


def _resolve_cache_dir(cache_dir=None) -> Path:
    """解析实际使用的缩略图缓存目录。"""
    if cache_dir is not None:
        return Path(cache_dir)
    return _configured_cache_dir or _DEFAULT_CACHE_DIR


class CleanupService:
    """缩略图缓存清理服务（文件删除统一走 app.services.file_ops）。"""

    @staticmethod
    def _thumbnail_paths(file_id: int, cache_dir: Path) -> list:
        """缩略图本体及其 `.meta` sidecar —— 两者必须同生同灭。

        同时覆盖 256 分桶新路径（`{shard}/{id}_thumb.*`）与旧平铺路径，
        保证清理/失效对新旧缓存一视同仁。
        """
        shard = f"{abs(int(file_id)) % 256:02x}"
        dirs = (cache_dir / shard, cache_dir)
        return [
            d / f"{file_id}_thumb.{fmt}{suffix}"
            for d in dirs
            for fmt in ("jpg", "png")
            for suffix in ("", ".meta")
        ]

    @staticmethod
    def _is_shard_dir(entry: Path) -> bool:
        """判断目录是否为 2 位十六进制缩略图分桶目录（00..ff）。"""
        name = entry.name
        return (
            entry.is_dir()
            and len(name) == 2
            and all(ch in "0123456789abcdefABCDEF" for ch in name)
        )

    @staticmethod
    def _iter_cache_files(cache_dir: Path):
        """遍历缓存目录根下（旧平铺）及 256 分桶子目录下的所有缓存文件。"""
        for entry in cache_dir.iterdir():
            if entry.is_file():
                yield entry
            elif CleanupService._is_shard_dir(entry):
                try:
                    for sub in entry.iterdir():
                        if sub.is_file():
                            yield sub
                except OSError:
                    continue

    @staticmethod
    def _cache_entry_id(name: str) -> Optional[int]:
        """从缓存文件名解析 file_id，兼容 `12_thumb.jpg` 与 `12_thumb.jpg.meta`。

        无法识别的名字返回 None（调用方据此跳过无关文件）。
        """
        base = name[: -len(".meta")] if name.endswith(".meta") else name
        stem = base
        for fmt in (".jpg", ".png"):
            if base.endswith(f"_thumb{fmt}"):
                stem = base[: -len(f"_thumb{fmt}")]
                break
        else:
            return None
        return int(stem) if stem.isdigit() else None

    @staticmethod
    def remove_thumbnail(file_id: int, cache_dir=None) -> None:
        """删除文件对应的缩略图缓存（含 `.meta` sidecar）。

        公开入口：扫描清理、删除、失效都走这里，保证"图与 meta 成对处理"
        只有一份实现（只删图会留下永远无人回收的碎 meta）。
        ```
        cache_dir=None`` 时用配置注入的缓存目录。
        """
        CleanupService._remove_thumbnail(file_id, cache_dir)

    @staticmethod
    def remove_thumbnails_for_files(
        file_ids,
        cache_dir=None,
        unit_path=None,
    ) -> None:
        """批量删除文件的缩略图缓存（集中缓存 + 旧版单元 `.thumbnails`）。

        这是删除/合并等场景的唯一实现：缓存名只带 file_id，而 file_id 会被
        复用；只删图不删 `.meta` 会留下永远无人回收的 sidecar。`cache_dir=None`
        时使用配置注入的目录。
        """
        dirs = [_resolve_cache_dir(cache_dir)]
        if unit_path:
            dirs.append(Path(unit_path) / ".thumbnails")
        seen_dirs = set()
        for d in dirs:
            key = str(d).lower()
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            for file_id in file_ids or ():
                if file_id is None:
                    continue
                for thumb in CleanupService._thumbnail_paths(int(file_id), d):
                    if not thumb.exists():
                        continue
                    try:
                        thumb.unlink()
                    except OSError as e:
                        logger.warning(f"缩略图清理失败 {thumb}: {e}")

    @staticmethod
    def _remove_thumbnail(file_id: int, cache_dir=None) -> None:
        """删除文件对应的缩略图缓存（含 .meta sidecar，目录来自配置）。"""
        if file_id is None:
            return
        cache_dir = _resolve_cache_dir(cache_dir)
        for thumb in CleanupService._thumbnail_paths(file_id, cache_dir):
            if thumb.exists():
                try:
                    thumb.unlink()
                    logger.debug(f"已清理缩略图缓存: {thumb}")
                except Exception as e:
                    logger.warning(f"缩略图清理失败 {thumb}: {e}")

    @staticmethod
    def remove_unit_thumbnails(unit_id: int) -> int:
        """删除指定资源单元下所有文件的缩略图缓存。

        返回:
            删除的文件数。
        """
        from app.db import queries as q
        count = 0
        try:
            with DatabaseManager.session() as session:
                files = q.get_files_by_unit(session, unit_id)
                for f in files:
                    CleanupService._remove_thumbnail(f.id)
                    count += 1
            logger.info(f"已清理单元 {unit_id} 共 {count} 个缩略图")
        except Exception as e:
            logger.error(f"清理单元缩略图失败 (unit_id={unit_id}): {e}")
        return count

    @staticmethod
    def remove_root_thumbnails(root_id: int) -> int:
        """删除指定媒体库根目录下所有文件的缩略图缓存。

        返回:
            删除的文件数。
        """
        from app.db import queries as q
        count = 0
        try:
            with DatabaseManager.session() as session:
                units = q.get_units_by_root(session, root_id)
                for unit in units:
                    count += CleanupService.remove_unit_thumbnails(unit.id)
            logger.info(f"已清理根目录 {root_id} 共 {count} 个缩略图")
        except Exception as e:
            logger.error(f"清理根目录缩略图失败 (root_id={root_id}): {e}")
        return count

    @staticmethod
    def purge_orphaned_thumbnails(cache_dir: Path = None) -> int:
        """清理孤儿缩略图：缓存存在但 DB 中无对应文件的。

        缩略图与 `.meta` sidecar 一起判定、一起删除：
        - 只扫 `.jpg` 会让"图早已被删、meta 还留着"的历史残留永远清不掉；
        - 只删 `.jpg` 会为每个被清理的 id 留下一个碎 meta。

        返回:
            删除的缓存文件数（缩略图 + sidecar）。
        """
        if cache_dir is None:
            cache_dir = _resolve_cache_dir()
        if not cache_dir.is_dir():
            return 0

        from app.db.engine import DatabaseManager
        from app.db.models import MediaFile
        from sqlalchemy import select

        count = 0
        try:
            # 按 file_id 归组：`12_thumb.jpg` 与 `12_thumb.jpg.meta` 是同一份缓存
            entries: dict[int, list] = {}
            for f in CleanupService._iter_cache_files(cache_dir):
                fid = CleanupService._cache_entry_id(f.name)
                if fid is not None:
                    entries.setdefault(fid, []).append(f)

            if not entries:
                return 0

            # 分块查询避免超过 SQLite 绑定变量上限（大库 >999 个缩略图）
            entry_ids = list(entries)
            existing: set[int] = set()
            chunk_size = 500
            with DatabaseManager.session() as session:
                for start in range(0, len(entry_ids), chunk_size):
                    chunk = entry_ids[start:start + chunk_size]
                    for (fid,) in session.execute(
                        select(MediaFile.id).where(MediaFile.id.in_(chunk))
                    ).all():
                        existing.add(fid)
            for fid in set(entries) - existing:
                for path in entries[fid]:
                    path.unlink(missing_ok=True)
                    count += 1

            if count > 0:
                logger.info(f"已清理 {count} 个孤儿缩略图缓存文件")
            return count
        except Exception as e:
            logger.error(f"清理孤儿缩略图失败: {e}")
            return 0

    @staticmethod
    def clear_thumbnail_cache(cache_dir: Path = None) -> int:
        """清空缩略图缓存目录（缩略图 + `.meta` sidecar），返回删除的文件数。

        用于「工具 → 重置数据库」：重置后 file_id 从 1 重新分配，旧缓存既不会
        再被命中（读取端会校验归属），也没有其它回收时机，留着只是占磁盘。
        只删除本服务认得出来的缓存文件，目录中的无关内容原样保留。
        """
        if cache_dir is None:
            cache_dir = _resolve_cache_dir()
        if not cache_dir.is_dir():
            return 0

        count = 0
        for f in CleanupService._iter_cache_files(cache_dir):
            if CleanupService._cache_entry_id(f.name) is None:
                continue
            try:
                f.unlink()
                count += 1
            except Exception as e:
                logger.warning(f"缩略图缓存清理失败 {f}: {e}")
        if count > 0:
            logger.info(f"已清空缩略图缓存: {count} 个文件")
        return count

    @staticmethod
    def invalidate_thumbnail(file_id: int) -> None:
        """使缩略图缓存失效：删除后触发下次请求时重新生成。"""
        CleanupService._remove_thumbnail(file_id)
        logger.debug(f"缩略图缓存已失效 (file_id={file_id})")
