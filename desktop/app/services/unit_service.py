# -*- coding: utf-8 -*-
"""资源单元操作服务 —— GUI 与 HTTP API 的**唯一实现**。

为什么要有这一层：桌面端左栏右键菜单（合并/拆分/标记/排除/封面）与 Web 端
（单元卡片菜单、批量合并）必须做同一件事。历史上这类逻辑直接写在
`main_window` 的槽函数里，Web 想用就只能照抄一遍 —— 两份实现必然漂移
（"产生与清理必须同源"的同类问题）。
因此规则是：**单元级写操作只在这里实现**，GUI 槽函数与 API 路由都调用它。

返回：
    统一的 `UnitActionResult`（frozen dataclass）：ok / message / 受影响单元 id 列表。
    失败不抛异常（GUI 槽函数抛出等于"点了没反应"，API 侧还要转 500），
    调用方只看 ok 与 message。
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from app.db.engine import DatabaseManager
from app.db import queries as q
from app.services import file_ops
from app.utils.constants import ExcludeReason, FolderRuleType
from app.utils.file_helpers import normalize_path
from app.utils.media_types import is_media_file

logger = logging.getLogger(__name__)

__all__ = [
    "UnitActionResult", "merge_units", "split_unit", "mark_manual_unit",
    "unmark_manual_unit", "exclude_unit", "restore_excluded_unit",
    "set_cover", "clear_cover", "rename_unit", "delete_unit", "delete_file",
    "set_folder_rule", "clear_folder_rule",
]


@dataclass(frozen=True)
class UnitActionResult:
    """单元操作结果（不可变，GUI 与 API 共用）。"""

    ok: bool
    message: str = ""
    unit_ids: tuple = ()
    changed: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "message": self.message,
                "unit_ids": list(self.unit_ids), "changed": dict(self.changed)}


def _fail(message: str) -> UnitActionResult:
    logger.warning(f"单元操作失败: {message}")
    return UnitActionResult(ok=False, message=message)


def merge_units(parent_id: int, child_ids: Sequence[int],
                *, config=None) -> UnitActionResult:
    """把若干子单元并入父单元（只改库：子单元标 merged，父单元重算统计）。

    内容日期取父/子中的最新值 —— 否则合并后排序会退回到父单元自己的旧日期。
    """
    children = [int(c) for c in child_ids if int(c) != int(parent_id)]
    if not parent_id or not children:
        return _fail("合并需要 1 个父单元与至少 1 个子单元")
    try:
        with DatabaseManager.session() as session:
            parent = q.get_unit_by_id(session, parent_id)
            if parent is None:
                return _fail(f"找不到父单元 (ID={parent_id})")
            latest = parent.content_modified_at
            child_units = q.get_units_by_ids(session, children) or []
            for cu in child_units:
                if cu.content_modified_at is not None and (
                        latest is None or cu.content_modified_at > latest):
                    latest = cu.content_modified_at
            merged = []
            for cid in children:
                q.mark_unit_merged(session, cid, parent_id)
                merged.append(cid)
            total_files = 0
            total_size = 0
            for uid in [parent_id] + children:
                files = q.get_files_by_unit(session, uid)
                total_files += len(files)
                total_size += sum(f.size_bytes for f in files)
            q.update_unit_stats(session, parent_id, total_files, total_size,
                                content_modified_at=latest)
        return UnitActionResult(ok=True, unit_ids=(parent_id, *children),
                                changed={"merged": len(children),
                                         "file_count": total_files,
                                         "total_size": total_size},
                                message=f"已合并 {len(children)} 个单元")
    except Exception as e:  # noqa: BLE001 — 见模块 docstring
        logger.error(f"合并单元异常: {e}", exc_info=True)
        return _fail(f"合并失败: {e}")


def split_unit(unit_id: int, *, config=None) -> UnitActionResult:
    """拆分子元（把该单元及其子单元的 merged 标记清掉）。"""
    if not unit_id:
        return _fail("无效的单元 ID")
    try:
        with DatabaseManager.session() as session:
            children = q.get_child_units(session, unit_id) or []
            for child in children:
                q.unmerge_unit(session, child.id)
            q.unmerge_unit(session, unit_id)
        return UnitActionResult(
            ok=True, unit_ids=(unit_id, *[c.id for c in children]),
            changed={"children": len(children)},
            message=f"已拆分（释放 {len(children)} 个子单元）" if children else "已拆分")
    except Exception as e:  # noqa: BLE001
        logger.error(f"拆分单元异常: {e}", exc_info=True)
        return _fail(f"拆分失败: {e}")


def _find_owning_root(session, folder_path: str):
    """查找包含 folder_path 的最深已注册媒体库根目录（Windows 大小写不敏感）。"""
    target = str(normalize_path(Path(folder_path))).rstrip("\\/").lower()
    if not target:
        return None
    best = None
    best_len = -1
    for root in q.get_all_roots(session) or ():
        r = str(normalize_path(Path(root.path))).rstrip("\\/").lower()
        if not r:
            continue
        if target == r or target.startswith(r + "\\") or target.startswith(r + "/"):
            if len(r) > best_len:
                best = root
                best_len = len(r)
    return best


def _is_files_only_delete_unit(session, unit, unit_path: str, file_paths: Sequence[str]) -> bool:
    """高危防护：判断删除该单元时是否必须“只删文件、绝不删目录”。

    任一条件成立即返回 True：
      1. 显式标记为散落文件单元（is_loose）；
      2. unit_path 恰好是某个媒体库根目录；
      3. 数据库中存在位于 unit_path 下的其他子单元；
      4. 磁盘目录包含非隐藏子目录，且单元名下所有文件都直接位于 unit_path 本层。
    """
    if bool(getattr(unit, "is_loose", False)):
        return True
    norm_u = str(unit_path or "").rstrip("\\/").lower()
    for root in q.get_all_roots(session) or ():
        if str(root.path or "").rstrip("\\/").lower() == norm_u:
            return True
    if q.has_descendant_units(session, unit_path, exclude_unit_id=unit.id):
        return True
    p = Path(unit_path)
    if file_paths and p.is_dir():
        try:
            all_direct = all(
                str(Path(fp).parent).rstrip("\\/").lower() == norm_u
                for fp in file_paths
            )
            if all_direct and any(
                e.is_dir() and not e.name.startswith(".") for e in p.iterdir()
            ):
                return True
        except OSError:
            pass
    return False


def set_folder_rule(folder_path: str, rule_type: str, *, config=None,
                    note: Optional[str] = None,
                    rescan: bool = True) -> UnitActionResult:
    """设置人工目录识别规则并按需重扫所属根目录（GUI 与 API 唯一实现）。"""
    valid_types = (FolderRuleType.FORCE_UNIT.value, FolderRuleType.FORCE_CONTAINER.value)
    if rule_type not in valid_types:
        return _fail(f"不支持的目录规则类型: {rule_type}")
    raw = str(folder_path or "").strip()
    if not raw:
        return _fail("目录路径为空")
    norm_path = str(normalize_path(Path(raw)))
    folder = Path(norm_path)
    if not folder.is_dir():
        return _fail(f"目录不存在: {folder}")
    try:
        with DatabaseManager.session() as session:
            owner = _find_owning_root(session, norm_path)
            if owner is None:
                return _fail("该目录不属于任何已注册的媒体库根目录")
            owner_path = owner.path
            q.upsert_folder_rule(session, norm_path, rule_type, note=note)
    except Exception as e:  # noqa: BLE001
        logger.error(f"写入目录规则失败: {e}", exc_info=True)
        return _fail(f"设置目录规则失败: {e}")

    rescan_info = {}
    if rescan and config is not None:
        try:
            from app.services.scan_service import run_scan
            outcome = run_scan(config, Path(owner_path), enforce_root_guard=False)
            if outcome.saved:
                rescan_info = {
                    "unit_count": len(outcome.result.units) if outcome.result else 0,
                    "new_files": outcome.saved.new_files,
                    "moved_files": outcome.saved.moved_files,
                }
        except Exception as e:  # noqa: BLE001
            logger.error(f"设置规则后重扫失败: {e}", exc_info=True)
            return _fail(f"规则已保存，但重新扫描失败: {e}")

    label = "锁定为整单元" if rule_type == FolderRuleType.FORCE_UNIT.value else "拆分为分类目录"
    return UnitActionResult(
        ok=True,
        message=f"已将「{folder.name or folder}」设为：{label}",
        changed={"path": norm_path, "rule_type": rule_type, **rescan_info},
    )


def clear_folder_rule(folder_path: str, *, config=None,
                      rescan: bool = True) -> UnitActionResult:
    """清除人工目录识别规则并按需重扫恢复自动判定。"""
    raw = str(folder_path or "").strip()
    if not raw:
        return _fail("目录路径为空")
    norm_path = str(normalize_path(Path(raw)))
    try:
        with DatabaseManager.session() as session:
            owner = _find_owning_root(session, norm_path)
            owner_path = owner.path if owner else None
            removed = q.delete_folder_rule(session, norm_path)
    except Exception as e:  # noqa: BLE001
        logger.error(f"清除目录规则失败: {e}", exc_info=True)
        return _fail(f"清除目录规则失败: {e}")

    if not removed:
        return UnitActionResult(ok=True, message="该目录当前没有自定义规则",
                                changed={"path": norm_path, "removed": False})

    rescan_info = {}
    if rescan and config is not None and owner_path and Path(owner_path).is_dir():
        try:
            from app.services.scan_service import run_scan
            outcome = run_scan(config, Path(owner_path), enforce_root_guard=False)
            if outcome.saved:
                rescan_info = {
                    "unit_count": len(outcome.result.units) if outcome.result else 0,
                    "moved_files": outcome.saved.moved_files,
                }
        except Exception as e:  # noqa: BLE001
            logger.error(f"清除规则后重扫失败: {e}", exc_info=True)
            return _fail(f"规则已清除，但重新扫描失败: {e}")

    name = Path(norm_path).name or norm_path
    return UnitActionResult(
        ok=True,
        message=f"已恢复「{name}」为自动识别",
        changed={"path": norm_path, "removed": True, **rescan_info},
    )


def mark_manual_unit(folder_path: str, *, config=None) -> UnitActionResult:
    """把某个文件夹标记为资源单元（不存在则新建手动单元）。

    手动标记通常意味着"我想留着它"，因此同时加星标（与桌面端行为一致）。
    """
    path_text = str(folder_path or "").strip()
    if not path_text:
        return _fail("路径为空")
    folder = Path(path_text)
    if not folder.is_dir():
        return _fail(f"目录不存在: {folder}")
    try:
        with DatabaseManager.session() as session:
            unit = q.get_unit_by_path(session, path_text)
            owner = _find_owning_root(session, path_text)
            if owner is not None:
                q.upsert_folder_rule(
                    session, str(normalize_path(folder)),
                    FolderRuleType.FORCE_UNIT.value,
                )
            if unit is not None:
                q.mark_unit_manual(session, unit.id, True)
                q.set_unit_starred(session, unit.id, True)
                return UnitActionResult(ok=True, unit_ids=(unit.id,),
                                        message=f"已标记: {unit.name}")
            roots = q.get_all_roots(session) or []
            root_id = owner.id if owner is not None else (roots[0].id if roots else None)
            if not root_id:
                return _fail("还没有媒体库根目录，请先添加媒体库")
            # 采集目录内媒体文件的真实最新修改时间（排序要用）
            extensions = getattr(config, "media_extensions", None)
            latest: Optional[float] = None
            for entry in folder.rglob("*"):
                try:
                    if not entry.is_file():
                        continue
                    if extensions and not is_media_file(entry, extensions):
                        continue
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                latest = mtime if latest is None else max(latest, mtime)
            content_dt = datetime.fromtimestamp(latest) if latest is not None else None
            created = q.create_unit(session, path_text, folder.name, root_id,
                                    is_manual=True, file_count=0, total_size=0,
                                    content_modified_at=content_dt)
            unit_id = getattr(created, "id", None)
            if unit_id:
                q.set_unit_starred(session, unit_id, True)
        return UnitActionResult(ok=True,
                                unit_ids=(unit_id,) if unit_id else (),
                                message=f"已标记: {folder.name}")
    except Exception as e:  # noqa: BLE001
        logger.error(f"标记单元异常: {e}", exc_info=True)
        return _fail(f"标记失败: {e}")


def unmark_manual_unit(unit_id: int, *, config=None) -> UnitActionResult:
    """取消手动标记（同时取消星标）。"""
    if not unit_id:
        return _fail("无效的单元 ID")
    try:
        with DatabaseManager.session() as session:
            q.mark_unit_manual(session, unit_id, False)
            q.set_unit_starred(session, unit_id, False)
        return UnitActionResult(ok=True, unit_ids=(unit_id,), message="已取消标记")
    except Exception as e:  # noqa: BLE001
        logger.error(f"取消标记异常: {e}", exc_info=True)
        return _fail(f"取消标记失败: {e}")


def exclude_unit(unit_id: int, *, config=None) -> UnitActionResult:
    """把单元标为已排除（**起因记成 user**）。

    起因必须是 user：扫描自动排除（missing/empty）才会被下一次扫描自动恢复，
    用户的选择不能被扫描抹掉（见 constants.ExcludeReason）。
    """
    if not unit_id:
        return _fail("无效的单元 ID")
    try:
        with DatabaseManager.session() as session:
            unit = q.get_unit_by_id(session, unit_id)
            if unit is None:
                return _fail(f"找不到资源单元 (ID={unit_id})")
            name = unit.name
            q.mark_unit_excluded(session, unit_id, reason=ExcludeReason.USER.value)
        return UnitActionResult(ok=True, unit_ids=(unit_id,),
                                message=f"已排除: {name}")
    except Exception as e:  # noqa: BLE001
        logger.error(f"排除单元异常: {e}", exc_info=True)
        return _fail(f"排除失败: {e}")


def restore_excluded_unit(unit_id: int, *, config=None) -> UnitActionResult:
    """取消排除（恢复为 active）。"""
    if not unit_id:
        return _fail("无效的单元 ID")
    try:
        with DatabaseManager.session() as session:
            unit = q.get_unit_by_id(session, unit_id)
            if unit is None:
                return _fail(f"找不到资源单元 (ID={unit_id})")
            q.unexclude_unit(session, unit_id)
        return UnitActionResult(ok=True, unit_ids=(unit_id,), message="已恢复")
    except Exception as e:  # noqa: BLE001
        logger.error(f"恢复单元异常: {e}", exc_info=True)
        return _fail(f"恢复失败: {e}")


def set_cover(unit_id: int, cover_path: str, *, config=None) -> UnitActionResult:
    """设置单元封面（并让旧封面的缩略图缓存失效）。"""
    path_text = str(cover_path or "").strip()
    if not unit_id or not path_text:
        return _fail("封面路径为空")
    try:
        with DatabaseManager.session() as session:
            old = q.get_unit_by_id(session, unit_id)
            old_cover = old.cover_path if old else None
            q.set_unit_cover(session, unit_id, path_text)
        if old_cover and old_cover != path_text:
            from app.db.models import MediaFile
            from app.services.cleanup_service import CleanupService
            with DatabaseManager.session() as session:
                old_file = session.query(MediaFile).filter(
                    MediaFile.path == old_cover,
                    MediaFile.resource_unit_id == unit_id,
                ).first()
                if old_file:
                    CleanupService.invalidate_thumbnail(old_file.id)
        return UnitActionResult(ok=True, unit_ids=(unit_id,), message="封面已设置")
    except Exception as e:  # noqa: BLE001
        logger.error(f"设置封面异常: {e}", exc_info=True)
        return _fail(f"设置封面失败: {e}")


def clear_cover(unit_id: int, *, config=None) -> UnitActionResult:
    """清除手动封面（回到自动取第一张）。"""
    if not unit_id:
        return _fail("无效的单元 ID")
    try:
        with DatabaseManager.session() as session:
            q.clear_unit_cover(session, unit_id)
        return UnitActionResult(ok=True, unit_ids=(unit_id,), message="封面已清除")
    except Exception as e:  # noqa: BLE001
        logger.error(f"清除封面异常: {e}", exc_info=True)
        return _fail(f"清除封面失败: {e}")


def rename_unit(unit_id: int, new_name: str, *, config=None) -> UnitActionResult:
    """只改库内显示名，不动磁盘目录（与桌面端右键重命名一致）。"""
    name = str(new_name or "").strip()
    if not unit_id:
        return _fail("无效的单元 ID")
    if not name:
        return _fail("名称不能为空")
    if len(name) > 200:
        return _fail("名称过长（最多 200 字）")
    try:
        with DatabaseManager.session() as session:
            unit = q.get_unit_by_id(session, unit_id)
            if unit is None:
                return _fail(f"找不到资源单元 (ID={unit_id})")
            q.rename_unit(session, unit_id, name)
        return UnitActionResult(ok=True, unit_ids=(unit_id,), message=f"已改名为: {name}")
    except Exception as e:  # noqa: BLE001
        logger.error(f"重命名单元异常: {e}", exc_info=True)
        return _fail(f"重命名失败: {e}")


def _purge_thumbnails(file_ids, unit_path, config) -> None:
    """删除这些文件的缩略图缓存（含 `.meta` sidecar）。

    实现统一在 `CleanupService.remove_thumbnails_for_files`：集中缓存与旧版
    单元内 `.thumbnails` 都要处理，图与 meta 成对删除。
    """
    from app.services.cleanup_service import CleanupService

    cache_dir = getattr(config, "thumbnail_cache_dir", None) if config else None
    CleanupService.remove_thumbnails_for_files(
        file_ids, cache_dir=cache_dir, unit_path=unit_path,
    )


def _refresh_unit_stats(unit_id: int) -> None:
    """按库内实际文件重算单元统计（删除文件后快照列不会自己变）。

    直接复用 `queries.refresh_unit_stats()`：它会同时更新 file_count /
    total_size / content_modified_at（删掉最新文件后内容日期必须回退，
    否则按日期排序会一直停在旧值）。
    """
    if not unit_id:
        return
    with DatabaseManager.session() as session:
        q.refresh_unit_stats(session, [unit_id])


def delete_unit(unit_id: int, *, mode: str = file_ops.MODE_TRASH,
                config=None) -> UnitActionResult:
    """删除整个资源单元（磁盘 + 库记录），GUI/API 的唯一实现。

    先判卷再动磁盘：磁盘没连时绝不删库记录（否则重扫又回来，且用户以为
    数据没了）。mode 语义见 `file_ops.DELETE_MODES`。
    """
    if mode not in file_ops.DELETE_MODES:
        return _fail(f"未知删除模式: {mode}")
    if not unit_id:
        return _fail("无效的单元 ID")

    try:
        with DatabaseManager.session() as session:
            unit = q.get_unit_by_id(session, unit_id)
            if unit is None:
                return _fail(f"找不到资源单元 (ID={unit_id})")
            unit_path = unit.path
            files = q.get_files_by_unit(session, unit_id) or []
            file_entries = [(f.id, f.path) for f in files]
            file_ids = [fid for fid, _ in file_entries]
            file_count = len(file_entries)
            files_only = _is_files_only_delete_unit(
                session, unit, unit_path, [fp for _, fp in file_entries],
            )
    except Exception as e:  # noqa: BLE001
        logger.error(f"查询待删除单元失败: {e}", exc_info=True)
        return _fail(f"查询单元信息失败: {e}")

    if not file_ops.volume_available(unit_path):
        return _fail(
            f"磁盘{file_ops.OFFLINE_REASON}: {file_ops.volume_label(unit_path)}"
            "（请先连接该磁盘再删除）")

    if mode != file_ops.MODE_RECORD and file_ids:
        from app.services import transcode_service
        transcode_service.cancel_running_for_files(file_ids)

    if files_only and mode != file_ops.MODE_RECORD:
        # 散落单元/根目录/含子目录的混合目录：严禁删除目录本身，只逐个删名下文件！
        deleted_ids: list[int] = []
        failed: list[str] = []
        for fid, fpath in file_entries:
            fok, freason = file_ops.apply_mode(fpath, mode)
            if fok:
                deleted_ids.append(fid)
            else:
                failed.append(f"{Path(fpath).name}: {freason}")
        if deleted_ids:
            try:
                _purge_thumbnails(deleted_ids, unit_path, config)
                with DatabaseManager.session() as session:
                    for fid in deleted_ids:
                        q.delete_media_file(session, fid)
                    if not failed:
                        q.delete_resource_unit(session, unit_id)
                    else:
                        q.refresh_unit_stats(session, [unit_id])
            except Exception as e:  # noqa: BLE001
                logger.error(f"散落文件已删盘但删库失败 unit_id={unit_id}: {e}", exc_info=True)
                return _fail(f"数据库记录更新失败: {e}")
        elif not file_entries:
            with DatabaseManager.session() as session:
                q.delete_resource_unit(session, unit_id)
        if failed:
            return UnitActionResult(
                ok=False, unit_ids=(unit_id,),
                message=f"部分散落文件删除失败（已删 {len(deleted_ids)}/{file_count} 个，目录已保留）: {'; '.join(failed[:3])}",
                changed={"file_count": len(deleted_ids), "mode": mode, "files_only": True},
            )
        verb = (
            "已将本层散落文件移至回收站（子目录已保留）"
            if mode == file_ops.MODE_TRASH
            else "已永久删除本层散落文件（子目录已保留）"
        )
        return UnitActionResult(
            ok=True, unit_ids=(unit_id,),
            message=f"{verb}（{file_count} 个文件）",
            changed={"file_count": file_count, "mode": mode, "files_only": True},
        )

    ok, reason = file_ops.apply_mode(unit_path, mode)
    if not ok:
        return _fail(reason or "磁盘删除失败")

    try:
        _purge_thumbnails(file_ids, unit_path, config)
        with DatabaseManager.session() as session:
            q.delete_resource_unit(session, unit_id)
    except Exception as e:  # noqa: BLE001
        logger.error(f"磁盘已处理但删库失败 unit_id={unit_id}: {e}", exc_info=True)
        return UnitActionResult(
            ok=False,
            message=(f"磁盘已{('移出媒体库' if mode == file_ops.MODE_RECORD else '删除')}，"
                     f"但数据库记录删除失败: {e}"),
            unit_ids=(unit_id,),
        )

    verb = {
        file_ops.MODE_TRASH: "已移至回收站",
        file_ops.MODE_RECORD: "已移出媒体库（磁盘文件保留）",
        file_ops.MODE_DELETE: "已永久删除",
    }.get(mode, "已删除")
    return UnitActionResult(
        ok=True, unit_ids=(unit_id,), message=f"{verb}（{file_count} 个文件）",
        changed={"file_count": file_count, "mode": mode},
    )


def delete_file(file_id: int, *, mode: str = file_ops.MODE_TRASH,
                config=None) -> UnitActionResult:
    """删除单个文件（磁盘 + 库记录），GUI/API 的唯一实现。"""
    if mode not in file_ops.DELETE_MODES:
        return _fail(f"未知删除模式: {mode}")
    if not file_id:
        return _fail("无效的文件 ID")

    try:
        with DatabaseManager.session() as session:
            f = q.get_file_by_id(session, file_id)
            if f is None:
                return _fail(f"文件不存在 (ID={file_id})")
            file_path = f.path
            unit_id = f.resource_unit_id
            is_cover = False
            if unit_id:
                unit = q.get_unit_by_id(session, unit_id)
                is_cover = bool(unit and unit.cover_path == file_path)
    except Exception as e:  # noqa: BLE001
        logger.error(f"查询待删除文件失败: {e}", exc_info=True)
        return _fail(f"查询文件信息失败: {e}")

    if not file_ops.volume_available(file_path):
        return _fail(
            f"磁盘{file_ops.OFFLINE_REASON}: {file_ops.volume_label(file_path)}"
            "（请先连接该磁盘再删除）")

    if mode != file_ops.MODE_RECORD:
        from app.services import transcode_service
        transcode_service.cancel_running_for_files([file_id])

    ok, reason = file_ops.apply_mode(file_path, mode)
    if not ok:
        return _fail(reason or "磁盘删除失败")

    try:
        _purge_thumbnails([file_id], Path(file_path).parent, config)
        with DatabaseManager.session() as session:
            q.delete_media_file(session, file_id)
            if is_cover and unit_id:
                q.clear_unit_cover(session, unit_id)
        if unit_id:
            _refresh_unit_stats(unit_id)
    except Exception as e:  # noqa: BLE001
        logger.error(f"磁盘已处理但删库失败 file_id={file_id}: {e}", exc_info=True)
        return UnitActionResult(ok=False, message=f"数据库记录删除失败: {e}")

    verb = {
        file_ops.MODE_TRASH: "已移至回收站",
        file_ops.MODE_RECORD: "已移出媒体库（磁盘文件保留）",
        file_ops.MODE_DELETE: "已永久删除",
    }.get(mode, "已删除")
    return UnitActionResult(
        ok=True, message=f"{verb}: {Path(file_path).name}",
        changed={"unit_id": unit_id, "mode": mode},
    )
