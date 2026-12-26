# -*- coding: utf-8 -*-
"""
单元路由 —— /api/units 真实数据库查询端点。
"""

import logging
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile

from app.api.schemas import (
    CategoryTreeResponse, FolderRuleDeleteRequest, FolderRuleItem,
    FolderRuleListResponse, FolderRuleRequest, RootTreeItem,
    StatusResponse, UnitCoverRequest, UnitItem, UnitListResponse,
    UnitMarkRequest, UnitMergeRequest, UnitRenameRequest,
)
from app.core.tree_builder import (
    UnitSummary, build_file_subdir_groups, build_library_trees,
    compute_file_sub_dir, compute_unit_relative_dir,
)
from app.db.engine import DatabaseManager
from app.db import queries as q
from app.db.models import MediaFile
from app.services import unit_service
from app.services.dedup_gate import acquire_dedup_gate, release_dedup_gate
from app.services.file_ops import MODE_PATTERN, MODE_TRASH, volume_available
from app.utils import paths as app_paths

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/units", tags=["资源单元"])


def _rule_key(path: str) -> str:
    return str(path or "").strip().rstrip("\\/").lower()


def _make_volume_checker():
    """构造单次请求级按卷缓存的在线探测函数（避免逐单元重复 stat 磁盘）。"""
    cache: dict[str, bool] = {}

    def _is_present(path: str) -> bool:
        if not path:
            return True
        vol = app_paths.volume_of(path)
        key = vol.casefold() if vol else ""
        if key not in cache:
            cache[key] = bool(volume_available(path))
        return cache[key]

    return _is_present


def _to_unit_item(u, root_map: dict, cover_map: dict, rules_map: dict,
                  is_volume_present=None) -> UnitItem:
    root = root_map.get(u.library_root_id)
    root_path = root.path if root else ""
    root_name = Path(root_path).name or root_path if root_path else None
    is_loose = bool(getattr(u, "is_loose", False))
    rel_dir = compute_unit_relative_dir(u.path, root_path, is_loose=is_loose) if root_path else ""
    vol_present = bool(is_volume_present(u.path)) if is_volume_present else True
    return UnitItem(
        id=u.id, name=u.name, path=u.path,
        file_count=u.file_count, total_size=u.total_size,
        is_manual=u.is_manual, is_loose=is_loose, is_starred=u.is_starred,
        status=u.status,
        library_root_id=u.library_root_id,
        library_root_name=root_name,
        cover_file_id=cover_map[u.id][0] if u.id in cover_map else None,
        created_at=u.created_at.isoformat() if u.created_at else None,
        content_modified_at=(
            u.content_modified_at.isoformat()
            if u.content_modified_at else None
        ),
        relative_dir=rel_dir,
        rule_type=rules_map.get(_rule_key(u.path)),
        volume_present=vol_present,
    )


@router.get("", response_model=UnitListResponse)
def list_units():
    """列出所有活跃状态的资源单元（封面、根名与目录规则批量查询，避免 N+1）。"""
    try:
        is_present = _make_volume_checker()
        with DatabaseManager.session() as session:
            units = q.get_all_active_units(session)
            unit_ids = [u.id for u in units]
            cover_map = q.get_unit_cover_files(session, unit_ids)
            root_map = {r.id: r for r in q.get_all_roots(session)}
            rules_map = {
                _rule_key(r.path): r.rule_type
                for r in q.get_all_folder_rules(session)
            }
            items = [_to_unit_item(u, root_map, cover_map, rules_map, is_present) for u in units]
            return UnitListResponse(units=items)
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/tree", response_model=CategoryTreeResponse)
def get_units_tree():
    """返回折叠单链套娃目录后的多级分类树（与桌面端共用 tree_builder）。"""
    try:
        is_present = _make_volume_checker()
        with DatabaseManager.session() as session:
            roots = q.get_all_roots(session)
            units = q.get_all_active_units(session)
            unit_ids = [u.id for u in units]
            cover_map = q.get_unit_cover_files(session, unit_ids)
            rules_rows = q.get_all_folder_rules(session)
            rules_dict = {r.path: r.rule_type for r in rules_rows}
            root_map = {r.id: r for r in roots}

            root_dicts = [
                {
                    "id": r.id,
                    "path": r.path,
                    "name": Path(r.path).name or r.path,
                    "enabled": bool(r.enabled),
                    "volume_present": is_present(r.path),
                }
                for r in roots
            ]
            unit_summaries = [
                UnitSummary(
                    id=u.id,
                    name=u.name,
                    path=u.path,
                    file_count=u.file_count or 0,
                    total_size=u.total_size or 0,
                    is_manual=bool(u.is_manual),
                    is_loose=bool(getattr(u, "is_loose", False)),
                    is_starred=bool(u.is_starred),
                    status=u.status or "active",
                    library_root_id=u.library_root_id,
                    library_root_name=(
                        Path(root_map[u.library_root_id].path).name or root_map[u.library_root_id].path
                        if u.library_root_id in root_map else None
                    ),
                    cover_file_id=cover_map[u.id][0] if u.id in cover_map else None,
                    created_at=u.created_at.isoformat() if u.created_at else None,
                    content_modified_at=(
                        u.content_modified_at.isoformat()
                        if u.content_modified_at else None
                    ),
                    volume_present=is_present(u.path),
                )
                for u in units
            ]
            trees = build_library_trees(root_dicts, unit_summaries, rules_dict)
            return CategoryTreeResponse(
                roots=[RootTreeItem(**t.to_dict()) for t in trees]
            )
    except Exception as e:
        logger.error(f"构建分类树失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/folder-rules", response_model=FolderRuleListResponse)
def list_folder_rules():
    """列出所有持久化的人工目录识别规则。"""
    with DatabaseManager.session() as session:
        rows = q.get_all_folder_rules(session)
        return FolderRuleListResponse(
            rules=[
                FolderRuleItem(
                    id=r.id, path=r.path, rule_type=r.rule_type, note=r.note,
                    created_at=r.created_at.isoformat() if r.created_at else None,
                    updated_at=r.updated_at.isoformat() if r.updated_at else None,
                )
                for r in rows
            ]
        )


@router.post("/folder-rules")
def set_folder_rule(payload: FolderRuleRequest, request: Request):
    """设置人工目录识别规则并触发所属根目录重扫。"""
    if not acquire_dedup_gate():
        raise HTTPException(status_code=409, detail="已有扫描/查重/转换任务正在运行，请稍后再试")
    try:
        cfg = getattr(request.app.state, "config", None)
        result = unit_service.set_folder_rule(
            payload.path, payload.rule_type, config=cfg,
            note=payload.note, rescan=(cfg is not None),
        )
    finally:
        release_dedup_gate()
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {"success": True, "message": result.message, "changed": dict(result.changed)}


@router.delete("/folder-rules")
def delete_folder_rule(payload: FolderRuleDeleteRequest, request: Request):
    """清除人工目录识别规则并触发所属根目录重扫恢复自动识别。"""
    if not acquire_dedup_gate():
        raise HTTPException(status_code=409, detail="已有扫描/查重/转换任务正在运行，请稍后再试")
    try:
        cfg = getattr(request.app.state, "config", None)
        result = unit_service.clear_folder_rule(
            payload.path, config=cfg, rescan=(cfg is not None),
        )
    finally:
        release_dedup_gate()
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {"success": True, "message": result.message, "changed": dict(result.changed)}


@router.post("/merge")
def merge_units(payload: UnitMergeRequest, request: Request):
    """把一个或多个子单元并入父单元（Web 端多选合并）。"""
    cfg = getattr(request.app.state, "config", None)
    result = unit_service.merge_units(payload.parent_id, payload.child_ids, config=cfg)
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {
        "success": True,
        "message": result.message,
        "unit_ids": list(result.unit_ids),
    }


@router.post("/mark")
def mark_manual_unit(payload: UnitMarkRequest):
    """把文件夹标记为资源单元（手动单元）。"""
    result = unit_service.mark_manual_unit(payload.folder_path)
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {
        "success": True,
        "message": result.message,
        "unit_ids": list(result.unit_ids),
    }


@router.get("/excluded")
def list_excluded_units():
    """已排除/失效单元列表（Web「已排除文件夹」管理用）。"""
    with DatabaseManager.session() as session:
        units = q.get_excluded_units(session)
        return {
            "units": [
                {
                    "id": u.id,
                    "name": u.name,
                    "path": u.path,
                    "file_count": u.file_count,
                    "total_size": u.total_size,
                    "status": u.status,
                    "exclude_reason": u.exclude_reason,
                    "library_root_id": u.library_root_id,
                }
                for u in units
            ]
        }


@router.get("/{unit_id}", response_model=UnitItem)
def get_unit(unit_id: int):
    """获取单个资源单元详情。"""
    try:
        with DatabaseManager.session() as session:
            u = q.get_unit_by_id(session, unit_id)
            if not u:
                raise HTTPException(status_code=404, detail=f"单元不存在: {unit_id}")
            cover_map = q.get_unit_cover_files(session, [unit_id])
            root_map = {r.id: r for r in q.get_all_roots(session)}
            rules_map = {
                _rule_key(r.path): r.rule_type
                for r in q.get_all_folder_rules(session)
            }
            return _to_unit_item(u, root_map, cover_map, rules_map)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/{unit_id}/files")
def get_unit_files(unit_id: int):
    """获取指定单元的所有文件列表（简要，供移动端整单元浏览）。"""
    try:
        with DatabaseManager.session() as session:
            u = q.get_unit_by_id(session, unit_id)
            if not u:
                raise HTTPException(status_code=404, detail=f"单元不存在: {unit_id}")
            files = q.get_files_by_unit(session, unit_id)
            sub_dirs = build_file_subdir_groups([f.path for f in files], u.path)
            return {
                "unit_id": unit_id,
                "unit_name": u.name,
                "file_count": len(files),
                "sub_dirs": sub_dirs,
                "files": [
                    {
                        "id": f.id,
                        "filename": f.filename,
                        "media_type": f.media_type,
                        "size_bytes": f.size_bytes,
                        "duration_ms": f.duration_ms,
                        "sub_dir": compute_file_sub_dir(f.path, u.path),
                        "created_at": f.indexed_at.isoformat() if f.indexed_at else None,
                    }
                    for f in files
                ],
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.post("/{unit_id}/files/upload")
def upload_unit_files(
    unit_id: int,
    request: Request,
    files: list[UploadFile] = File(...),
    sub_dir: str = Form(""),
):
    """上传媒体文件到单元根目录或其现有子目录。"""
    cfg = getattr(request.app.state, "config", None)
    result = unit_service.upload_media_files(
        unit_id,
        [(item.filename or "", item.file) for item in files],
        sub_dir=sub_dir,
        config=cfg,
    )
    if result.status_code != 200:
        raise HTTPException(status_code=result.status_code, detail=result.message)
    return {
        "success": True,
        "uploaded": result.uploaded,
        "failed": list(result.failed),
    }


@router.post("/{unit_id}/split")
def split_unit(unit_id: int):
    """把一个多文件夹单元拆回按目录自动判定的子单元。"""
    result = unit_service.split_unit(unit_id)
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {
        "success": True,
        "message": result.message,
        "unit_ids": list(result.unit_ids),
    }


@router.post("/{unit_id}/rename")
def rename_unit(unit_id: int, payload: UnitRenameRequest):
    """修改单元显示名（只改库，不动磁盘目录）。"""
    result = unit_service.rename_unit(unit_id, payload.name)
    if not result.ok:
        status = 404 if "找不到资源单元" in result.message else 409
        raise HTTPException(status_code=status, detail=result.message)
    return {"success": True, "message": result.message}


@router.post("/{unit_id}/cover")
def set_unit_cover(unit_id: int, payload: UnitCoverRequest):
    """设置手动封面：优先用单元内 file_id，也可传绝对路径。"""
    path = (payload.path or "").strip()
    if payload.file_id is not None:
        with DatabaseManager.session() as session:
            row = session.query(MediaFile).filter(
                MediaFile.id == payload.file_id,
                MediaFile.resource_unit_id == unit_id,
            ).first()
            if row is None:
                raise HTTPException(status_code=404, detail="该文件不存在或不属于此单元")
            path = row.path
    if not path:
        raise HTTPException(status_code=422, detail="必须提供 file_id 或 path")
    result = unit_service.set_cover(unit_id, path)
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {"success": True, "message": result.message}


@router.delete("/{unit_id}/cover")
def clear_unit_cover(unit_id: int):
    """清除手动封面，恢复自动取第一张。"""
    result = unit_service.clear_cover(unit_id)
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {"success": True, "message": result.message}


@router.post("/{unit_id}/exclude")
def exclude_unit(unit_id: int):
    """把单元移出媒体库（保留磁盘文件与记录，状态置 excluded）。"""
    result = unit_service.exclude_unit(unit_id)
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {"success": True, "message": result.message}


@router.post("/{unit_id}/restore")
def restore_excluded_unit(unit_id: int):
    """恢复一个被排除的单元。"""
    result = unit_service.restore_excluded_unit(unit_id)
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.message)
    return {"success": True, "message": result.message}


@router.post("/{unit_id}/star")
def star_unit(unit_id: int):
    """收藏资源单元。"""
    try:
        with DatabaseManager.session() as session:
            u = q.get_unit_by_id(session, unit_id)
            if not u:
                raise HTTPException(status_code=404, detail=f"单元不存在: {unit_id}")
            q.set_unit_starred(session, unit_id, True)
        return {"success": True, "starred": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.post("/{unit_id}/unstar")
def unstar_unit(unit_id: int):
    """取消收藏资源单元。"""
    try:
        with DatabaseManager.session() as session:
            u = q.get_unit_by_id(session, unit_id)
            if not u:
                raise HTTPException(status_code=404, detail=f"单元不存在: {unit_id}")
            q.set_unit_starred(session, unit_id, False)
        return {"success": True, "starred": False}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.delete("/{unit_id}", response_model=StatusResponse)
def delete_unit(
    unit_id: int,
    request: Request,
    mode: str = Query(MODE_TRASH, pattern=MODE_PATTERN,
                      description="trash=整个文件夹移至回收站（默认）；record=仅移除媒体库记录"),
):
    """删除资源单元（文件夹）。

    统一走 `unit_service.delete_unit`：先判卷（磁盘没连不删库）、再按 mode
    处理磁盘、最后删库并清缩略图。默认与桌面端「删除文件夹」一致：把
    **整个文件夹**移至回收站。
    """
    try:
        cfg = getattr(request.app.state, "config", None)
        result = unit_service.delete_unit(unit_id, mode=mode, config=cfg)
        if not result.ok:
            status = 404 if "找不到资源单元" in result.message else 409
            raise HTTPException(status_code=status, detail=result.message)
        return StatusResponse(success=True, message=result.message)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")
