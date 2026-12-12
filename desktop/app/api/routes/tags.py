# -*- coding: utf-8 -*-
"""
标签路由 —— /api/tags CRUD。
"""

import logging
import re
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from app.api.schemas import StatusResponse
from app.db.engine import DatabaseManager
from app.db import queries as q

logger = logging.getLogger(__name__)

_TAG_NAME_MAX_LEN = 64
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

router = APIRouter(prefix="/api/tags", tags=["标签"])


@router.get("")
def list_tags():
    """获取所有标签。"""
    try:
        with DatabaseManager.session() as session:
            tags = q.get_all_tags(session)
            return {"tags": [
                {"id": t.id, "name": t.name, "color": t.color}
                for t in tags
            ]}
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.post("")
def create_tag(name: str, color: Optional[str] = None):
    """创建新标签。"""
    clean_name = (name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="标签名称不能为空")
    if len(clean_name) > _TAG_NAME_MAX_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"标签名称不能超过 {_TAG_NAME_MAX_LEN} 个字符",
        )
    clean_color: Optional[str] = None
    if color is not None:
        stripped_color = color.strip()
        if stripped_color:
            if not _HEX_COLOR_RE.match(stripped_color):
                raise HTTPException(
                    status_code=400,
                    detail="标签颜色格式无效，请使用 #RRGGBB",
                )
            clean_color = stripped_color
    try:
        with DatabaseManager.session() as session:
            existing = q.get_tag_by_name(session, clean_name)
            if existing:
                raise HTTPException(status_code=409, detail=f"标签已存在: {clean_name}")
            tag = q.create_tag(session, clean_name, clean_color)
            return {"id": tag.id, "name": tag.name, "color": tag.color}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.delete("/{tag_id}")
def delete_tag(tag_id: int):
    """删除标签。"""
    try:
        with DatabaseManager.session() as session:
            ok = q.delete_tag(session, tag_id)
            if not ok:
                raise HTTPException(status_code=404, detail=f"标签不存在: {tag_id}")
            return StatusResponse(success=True, message="标签已删除")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/by-file/{file_id}")
def get_file_tags(file_id: int):
    """获取指定文件的所有标签。"""
    try:
        with DatabaseManager.session() as session:
            tags = q.get_file_tags(session, file_id)
            return {"file_id": file_id, "tags": [
                {"id": t.id, "name": t.name, "color": t.color}
                for t in tags
            ]}
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.put("/by-file/{file_id}")
def set_file_tags(file_id: int, tag_ids: list[int]):
    """设置文件的标签（全量替换）。"""
    unique_ids = list(dict.fromkeys(tag_ids))
    try:
        with DatabaseManager.session() as session:
            if not q.get_file_by_id(session, file_id):
                raise HTTPException(status_code=404, detail=f"文件不存在: {file_id}")
            if unique_ids:
                existing = q.get_existing_tag_ids(session, unique_ids)
                missing = [tid for tid in unique_ids if tid not in existing]
                if missing:
                    raise HTTPException(status_code=404, detail=f"标签不存在: {missing}")
            q.set_file_tags(session, file_id, unique_ids)
            return StatusResponse(success=True, message="标签已更新")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/mapped-files")
def get_mapped_files(
    tag_ids: Optional[str] = Query(None, description="逗号分隔的标签ID列表"),
    unit_id: Optional[int] = Query(None, description="仅查询指定资源单元的文件"),
):
    """批量查询文件标签映射。可选按标签和资源单元筛选。"""
    try:
        tids = None
        if tag_ids:
            try:
                tids = [int(x) for x in tag_ids.split(",")]
            except ValueError:
                raise HTTPException(status_code=422, detail="标签ID参数格式无效，请使用逗号分隔的数字列表")

        with DatabaseManager.session() as session:
            result = q.get_all_mapped_files(session, tids, unit_id=unit_id)
            return {"mappings": result}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"操作失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")
