# -*- coding: utf-8 -*-
"""
文件路由 —— /api/files 真实数据库查询端点。
"""

import io
import logging
import re
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Query, HTTPException, Request
from fastapi.responses import FileResponse, Response

from app.api.schemas import (
    BatchDeleteFailure, BatchDeleteRequest, BatchDeleteResponse,
    FileItem, FileDetailResponse, FileListResponse, StatusResponse,
)
from app.services.file_ops import MODE_PATTERN, MODE_TRASH

logger = logging.getLogger(__name__)

# HEIC/HEIF 浏览器不原生支持：注册 Pillow 插件后，在内存中转为 JPEG 传输。
# 注册实现收敛在 image_helpers（幂等，导入即生效），避免这里漏注册时
# pHash/dHash/缩略图静默解不开 HEIC。
from app.utils.constants import MediaType
from app.utils.image_helpers import ensure_heif_support, open_image_rgb_oriented
from app.utils.media_types import get_mime_type

_HEIF_OK = ensure_heif_support()

from app.core.thumbnail_generator import ThumbnailGenerator
from app.db.engine import DatabaseManager
from app.db import queries as q

# 全局缩略图生成器（按 max_size + 格式 + 画质缓存，参数来自 config）
_thumb_gens: dict[tuple[int, str, int], ThumbnailGenerator] = {}
_DEFAULT_THUMB_SIZE = 256
_DEFAULT_THUMB_QUALITY = 80


def _get_thumb_gen(
    max_size: int,
    fmt: str = "jpg",
    quality: int = _DEFAULT_THUMB_QUALITY,
) -> ThumbnailGenerator:
    """按配置尺寸、格式与画质取缩略图生成器（避免忽略用户设置）。"""
    key = (max_size, (fmt or "jpg").lower(), int(quality))
    gen = _thumb_gens.get(key)
    if gen is None:
        gen = ThumbnailGenerator(max_size=max_size, format=key[1], quality=key[2])
        _thumb_gens[key] = gen
    return gen

# 缩略图 HTTP 缓存头：封面变更后手机端能较快更新
_THUMB_HEADERS = {"Cache-Control": "private, max-age=86400"}

# 开放式 Range 请求（如浏览器播视频发的 `Range: bytes=0-`）单次分片上限：
# Starlette 的 FileResponse 对 `bytes=0-` 会一次 open_file 并持续流式发送到 EOF；
# 客户端缓冲暂停时 TCP 背压会让文件句柄在 Windows 上长时间挂起，导致删除文件/文件夹
# 报 WinError 32 / OLE error 0x80270028。按 2MB 分片返回标准 206 后立即关闭句柄，
# 浏览器会自动无缝续发下一段 Range，既不锁文件也不浪费带宽。
_OPEN_RANGE_RE = re.compile(r"^\s*bytes=(\d+)-\s*$", re.IGNORECASE)
_OPEN_RANGE_CHUNK_BYTES = 2 * 1024 * 1024

# 视频/图片流路径短 TTL 缓存：iOS Safari 播视频发几十次 Range 请求时免重复开 SQLite 会话
_STREAM_CACHE_TTL = 15.0
_STREAM_CACHE_MAX = 256
_stream_meta_cache: dict[tuple[int, int], tuple[float, Path, str, str]] = {}
_stream_meta_lock = threading.Lock()


def invalidate_stream_cache(file_id: Optional[int] = None) -> None:
    """清理流路径缓存；传入 file_id 时仅清除该文件的缓存条目。"""
    with _stream_meta_lock:
        if file_id is None:
            _stream_meta_cache.clear()
        else:
            for key in [k for k in _stream_meta_cache if k[1] == file_id]:
                _stream_meta_cache.pop(key, None)


def _get_cached_stream_meta(file_id: int) -> Optional[tuple[Path, str, str]]:
    eng = getattr(DatabaseManager, "_engine", None)
    if eng is None:
        return None
    key = (id(eng), file_id)
    now = time.monotonic()
    with _stream_meta_lock:
        entry = _stream_meta_cache.get(key)
        if entry is None:
            return None
        expires_at, path, filename, extension = entry
        if now >= expires_at:
            _stream_meta_cache.pop(key, None)
            return None
        return path, filename, extension


def _put_cached_stream_meta(file_id: int, path: Path, filename: str, extension: str) -> None:
    eng = getattr(DatabaseManager, "_engine", None)
    if eng is None:
        return
    now = time.monotonic()
    with _stream_meta_lock:
        if len(_stream_meta_cache) >= _STREAM_CACHE_MAX:
            expired = [k for k, v in _stream_meta_cache.items() if now >= v[0]]
            for k in expired:
                _stream_meta_cache.pop(k, None)
            if len(_stream_meta_cache) >= _STREAM_CACHE_MAX:
                _stream_meta_cache.pop(next(iter(_stream_meta_cache)), None)
        _stream_meta_cache[(id(eng), file_id)] = (
            now + _STREAM_CACHE_TTL, path, filename, extension,
        )

router = APIRouter(prefix="/api/files", tags=["文件"])


@router.get("", response_model=FileListResponse)
def list_files(
    unit_id: Optional[int] = Query(None, description="资源单元ID"),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
):
    """列出媒体文件（支持按单元筛选和 SQL 分页，避免全量载入内存）。"""
    try:
        with DatabaseManager.session() as session:
            page_files, total = q.get_files_page(
                session, unit_id=unit_id, page=page, per_page=per_page,
            )
            items = [
                FileItem(
                    id=f.id, filename=f.filename, media_type=f.media_type,
                    size_bytes=f.size_bytes,
                    width=f.width, height=f.height,
                    md5_hash=f.md5_hash,
                )
                for f in page_files
            ]
            return FileListResponse(files=items, total=total, page=page, per_page=per_page)
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/{file_id}", response_model=FileDetailResponse)
def get_file(file_id: int):
    """获取单个文件完整详情。"""
    try:
        with DatabaseManager.session() as session:
            f = q.get_file_by_id(session, file_id)
            if not f:
                raise HTTPException(status_code=404, detail=f"文件不存在: {file_id}")
            return FileDetailResponse(
                id=f.id, filename=f.filename, path=f.path,
                media_type=f.media_type, extension=f.extension,
                size_bytes=f.size_bytes,
                width=f.width, height=f.height,
                duration_ms=f.duration_ms,
                md5_hash=f.md5_hash, phash=f.phash, dhash=f.dhash,
                resource_unit_id=f.resource_unit_id,
                indexed_at=f.indexed_at,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


def _delete_one(file_id: int, mode: str, cfg) -> tuple[bool, str]:
    """删除一个媒体文件（按 mode 决定是否真的动磁盘）。

    统一走 `unit_service.delete_file`：GUI 与 API 共用同一份删除语义
    （判卷、三模式、清缩略图、重算统计），避免两处实现漂移。
    """
    from app.services import unit_service
    result = unit_service.delete_file(file_id, mode=mode, config=cfg)
    if result.ok:
        invalidate_stream_cache(file_id)
    return result.ok, result.message


@router.post("/batch-delete", response_model=BatchDeleteResponse)
def batch_delete_files(body: BatchDeleteRequest, request: Request):
    """批量删除媒体文件。

    部分失败不影响其余条目，逐条返回失败原因（HTTP 200）。
    """
    cfg = getattr(request.app.state, "config", None)
    deleted: list[int] = []
    failed: list[BatchDeleteFailure] = []
    # 去重但保持顺序：重复 ID 会让第二次删除报"文件不存在"，
    # 把一个成功操作记成失败。
    for file_id in dict.fromkeys(body.file_ids):
        try:
            ok, reason = _delete_one(file_id, body.mode, cfg)
        except Exception as e:
            logger.error(f"删除文件失败 file_id={file_id}: {e}", exc_info=True)
            ok, reason = False, "内部错误，详见服务端日志"
        if ok:
            deleted.append(file_id)
        else:
            failed.append(BatchDeleteFailure(file_id=file_id, reason=reason))

    return BatchDeleteResponse(
        success=not failed,
        deleted=deleted,
        failed=failed,
        message=f"已删除 {len(deleted)} 个文件"
                + (f"，{len(failed)} 个失败" if failed else ""),
    )


@router.delete("/{file_id}", response_model=StatusResponse)
def delete_file(
    file_id: int,
    request: Request,
    mode: str = Query(MODE_TRASH, pattern=MODE_PATTERN,
                      description="trash=移至回收站（默认）；record=仅移除媒体库记录"),
):
    """删除指定文件。

    默认与桌面端一致：**移至回收站**并删除数据库记录（同时清理缩略图缓存）。
    mode=record 时只删数据库记录，磁盘文件保留。
    """
    cfg = getattr(request.app.state, "config", None)
    try:
        ok, message = _delete_one(file_id, mode, cfg)
        if not ok:
            # "不存在"用 404 表达，磁盘删除失败用 409 —— 客户端可区分重试语义
            status = 404 if message.startswith("文件不存在") else 409
            raise HTTPException(status_code=status, detail=message)
        return StatusResponse(success=True, message=message)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/{file_id}/thumbnail")
def get_file_thumbnail(file_id: int, request: Request):
    """返回缩略图图片二进制（供手机端直接显示）。

    关键：**缩略图生成在 DB 会话之外**。旧实现把 OpenCV 抽帧放在
    `with DatabaseManager.session()` 里，一个大视频抽帧几秒就占着连接；
    网格一次滚出十几个封面时连接池（默认 5）被打满，其它请求排队超时。
    """
    cfg = getattr(request.app.state, "config", None)
    max_size = (cfg.thumbnail_max_size if cfg and cfg.thumbnail_max_size
                else _DEFAULT_THUMB_SIZE)
    fmt = ((cfg.thumbnail_format if cfg and cfg.thumbnail_format else "jpg")
           or "jpg").lower()
    quality = (cfg.thumbnail_quality if cfg and cfg.thumbnail_quality
               else _DEFAULT_THUMB_QUALITY)
    gen = _get_thumb_gen(max_size, fmt, quality)
    media_type = "image/png" if fmt == "png" else "image/jpeg"

    unit_path: Path | None = None
    src: Path | None = None
    preferred_ms: int | None = None
    try:
        with DatabaseManager.session() as session:
            f = q.get_file_by_id(session, file_id)
            if not f:
                raise HTTPException(status_code=404, detail=f"文件不存在: {file_id}")
            src = Path(f.path) if f.path else None
            if f.media_type == MediaType.VIDEO.value:
                preferred_ms = q.get_best_face_frame_ms_map(session, [file_id]).get(file_id)

            # 缓存文件名只带 file_id，而 file_id 会被复用（重置数据库后从 1 重新
            # 分配；删除最大 id 后下一条也拿到同一 id）。"文件存在"不等于"内容
            # 属于这个文件" —— 必须用 .meta（源路径+mtime+size）校验归属。
            if cfg and cfg.thumbnail_cache_dir:
                hit = gen.valid_cache_path(
                    file_id, Path(cfg.thumbnail_cache_dir), src,
                    preferred_ms=preferred_ms,
                )
                if hit:
                    return FileResponse(str(hit), media_type=media_type,
                                        headers=_THUMB_HEADERS)

            unit = q.get_unit_by_id(session, f.resource_unit_id)
            if unit:
                unit_path = Path(unit.path)
                hit = gen.valid_cache_path(
                    file_id, unit_path / ".thumbnails", src,
                    preferred_ms=preferred_ms,
                )
                if hit:
                    return FileResponse(str(hit), media_type=media_type,
                                        headers=_THUMB_HEADERS)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")

    # ---- 缓存缺失或不属于本文件：在会话外按需生成（不占 DB 连接）----
    if unit_path and src and src.is_file():
        cache_dir = (cfg.thumbnail_cache_dir if cfg and cfg.thumbnail_cache_dir
                     else unit_path / ".thumbnails")
        try:
            info = gen.generate(
                src, Path(cache_dir), file_id=file_id, preferred_ms=preferred_ms,
            )
            if info.thumbnail_path.exists():
                return FileResponse(str(info.thumbnail_path), media_type=media_type,
                                    headers=_THUMB_HEADERS)
        except Exception as gen_e:
            logger.warning(f"缩略图按需生成失败: {src} - {gen_e}")

    raise HTTPException(status_code=404, detail="缩略图未生成")


@router.get("/{file_id}/stream")
def stream_file(file_id: int, request: Request):
    """流式传输原始媒体文件（支持 Range 请求头）。"""
    cached = _get_cached_stream_meta(file_id)
    if cached is not None and cached[0].is_file():
        path, filename, extension = cached
    else:
        if cached is not None:
            invalidate_stream_cache(file_id)
        with DatabaseManager.session() as session:
            f = q.get_file_by_id(session, file_id)
            if not f:
                raise HTTPException(status_code=404, detail="文件不存在")
            path = Path(f.path)
            filename = f.filename
            extension = f.extension

        if not path.is_file():
            raise HTTPException(status_code=404, detail="文件已在磁盘上移除")
        _put_cached_stream_meta(file_id, path, filename, extension)

    media_type = get_mime_type(extension)
    # HEIC/HEIF 浏览器不原生支持，转为 JPEG 传输。
    # 注意 .heif 必须走同一分支：此前只判 "image/heic"，.heif 被原样返回，
    # 浏览器直接打不开（列表里显示成裂图）。
    if media_type in ("image/heic", "image/heif"):
        if not _HEIF_OK:
            raise HTTPException(status_code=415, detail="HEIC 支持未安装（缺少 pillow_heif）")
        try:
            rgb_img = open_image_rgb_oriented(path)
            if rgb_img is None:
                raise ValueError("无法解码 HEIC/HEIF")
            try:
                buf = io.BytesIO()
                rgb_img.save(buf, "JPEG", quality=90)
                buf.seek(0)
            finally:
                rgb_img.close()
            return Response(content=buf.read(), media_type="image/jpeg",
                            headers={
                                "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename + '.jpg')}",
                                "Cache-Control": "private, max-age=3600",
                            })
        except Exception as e:
            logger.error(f"HEIC 转换失败 {path}: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="内部服务器错误")
    # 大文件开放式 Range（`bytes=start-`）：按 2MB 分片读取后立即关闭文件句柄，
    # 防止 Windows 下视频流暂停/残留连接长期占用文件导致无法删除。
    range_header = request.headers.get("range", "")
    m_open = _OPEN_RANGE_RE.match(range_header) if range_header else None
    if m_open:
        try:
            file_size = path.stat().st_size
            start = int(m_open.group(1))
        except OSError:
            file_size = 0
            start = -1
        if 0 <= start < file_size and (file_size - start) > _OPEN_RANGE_CHUNK_BYTES:
            end = min(start + _OPEN_RANGE_CHUNK_BYTES - 1, file_size - 1)
            length = end - start + 1
            with path.open("rb") as fp:
                fp.seek(start)
                chunk = fp.read(length)
            actual_end = start + len(chunk) - 1
            return Response(
                content=chunk,
                status_code=206,
                media_type=media_type,
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{actual_end}/{file_size}",
                    "Content-Length": str(len(chunk)),
                    "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
                    "Cache-Control": "private, max-age=3600",
                },
            )

    # 媒体流必须 inline：Starlette 的 FileResponse 传 filename 默认发
    # `Content-Disposition: attachment`，iOS Safari 等会把它当下载而不是播放。
    return FileResponse(str(path), media_type=media_type,
                        filename=filename,
                        content_disposition_type="inline",
                        headers={"Cache-Control": "private, max-age=3600"})
