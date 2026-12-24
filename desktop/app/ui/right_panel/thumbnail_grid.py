# -*- coding: utf-8 -*-
"""
缩略图网格视图 —— 右侧面板的媒体文件/文件夹卡片展示区域。
缩略图通过后台线程异步加载，不阻塞 UI。
"""

import logging
import os
from pathlib import Path
from typing import Optional

from PySide6.QtCore import (
    Qt, QAbstractListModel, QModelIndex, Signal, Slot, QSize, QThread,
)
from PySide6.QtGui import QAction, QPixmap
from PySide6.QtWidgets import QListView, QAbstractItemView, QMenu, QMenu

from config import AppConfig
from app.db.engine import DatabaseManager
from app.db import queries as q
from app.core.thumbnail_generator import ThumbnailGenerator
from app.ui.right_panel.thumbnail_delegate import ThumbnailDelegate
from app.utils.file_helpers import format_size

logger = logging.getLogger(__name__)


# ============================================================
# 后台缩略图加载线程
# ============================================================

class ThumbLoadWorker(QThread):
    thumb_ready = Signal(int, str)
    all_done = Signal(int)

    def __init__(self, files: list[dict], cache_dir: Path,
                 config: AppConfig, visible_range: tuple[int, int] = (0, 0),
                 preferred_ms_map: Optional[dict[int, int]] = None,
                 parent=None) -> None:
        super().__init__(parent)
        self._files = files
        self._cache_dir = Path(cache_dir)
        self._visible_range = visible_range
        self._preferred_ms_map = preferred_ms_map or {}
        self._generator = ThumbnailGenerator(
            max_size=config.thumbnail_max_size,
            format=config.thumbnail_format,
            quality=config.thumbnail_quality,
        )

    def run(self) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        total = len(self._files)
        first, last = self._visible_range
        # 构建可见优先的加载顺序
        visible_set = set(range(max(0, first), min(last + 1, total)))
        order = list(visible_set) + [i for i in range(total) if i not in visible_set]

        count = 0
        processed_visible = 0
        for idx in order:
            if self.isInterruptionRequested():
                break
            is_visible = idx in visible_set
            fdict = self._files[idx]
            fid = fdict["id"]
            fpath = Path(fdict["path"])
            if not fpath.is_file():
                continue

            pref_ms = self._preferred_ms_map.get(fid) if fdict.get("media_type") == "video" else None
            cache_file = self._generator.valid_cache_path(
                fid, self._cache_dir, fpath, preferred_ms=pref_ms,
            )
            if cache_file is not None:
                self.thumb_ready.emit(fid, str(cache_file))
                count += 1
            else:
                try:
                    thumb_info = self._generator.generate(
                        fpath, self._cache_dir, file_id=fid, preferred_ms=pref_ms,
                    )
                    if thumb_info.thumbnail_path.exists():
                        self.thumb_ready.emit(fid, str(thumb_info.thumbnail_path))
                        count += 1
                except Exception:
                    if self.isInterruptionRequested():
                        break

            # 可见区域加载完后，后续项每 15 批 yield 一次，让 UI 信号有时间处理
            if is_visible:
                processed_visible += 1
            elif processed_visible > 0 and (idx % 15 == 0):
                self.msleep(8)

        self.all_done.emit(count)


class FolderPreviewWorker(QThread):
    preview_ready = Signal(int, str)

    def __init__(self, unit_data: list[dict], cache_dir: Path,
                 config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._data = unit_data
        self._cache_dir = Path(cache_dir)
        self._gen = ThumbnailGenerator(
            max_size=config.thumbnail_max_size,
            format=config.thumbnail_format,
            quality=config.thumbnail_quality,
        )

    def run(self) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        for row, d in enumerate(self._data):
            if self.isInterruptionRequested():
                break
            src = Path(d["preview_path"])
            if not src.is_file():
                continue
            try:
                fid = d.get("preview_file_id")
                info = self._gen.generate(
                    src, self._cache_dir, file_id=fid,
                    preferred_ms=d.get("preview_preferred_ms"),
                )
                if info.thumbnail_path.exists():
                    self.preview_ready.emit(row, str(info.thumbnail_path))
            except Exception:
                pass


# ============================================================
# 文件列表模型
# ============================================================

class ThumbnailGridModel(QAbstractListModel):
    def __init__(self, config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._config = config
        self._files: list[dict] = []
        self._full_files: list[dict] = []  # 未过滤的完整列表
        self._thumb_cache: dict[int, QPixmap] = {}
        self._max_cache_size = 500  # 缩略图缓存上限
        self._search_text: str = ""
        self._media_filter: str = ""
        self._sort_field: str = ""     # ""=默认文件名顺序, "name"=名称, "size"=大小
        self._sort_asc: bool = True
        self._tag_filter_ids: list[int] = []  # 选中的 tag_id 列表
        self._tag_mappings: dict[int, list[int]] = {}  # file_id → [tag_id, ...]
        self._subdir_filter: Optional[str] = None  # None=全部, ""=本目录, 其他=相对子目录

    def set_files(self, files: list, unit_path: str = "") -> None:
        from app.core.tree_builder import compute_file_sub_dir

        self.beginResetModel()
        self._files = []
        self._full_files = []
        self._thumb_cache.clear()
        self._tag_mappings.clear()
        self._subdir_filter = None
        file_ids = []
        for f in files:
            fid = f.id if hasattr(f, 'id') else f.get("id")
            fpath = f.path if hasattr(f, 'id') else f.get("path", "")
            duration = getattr(f, "duration_ms", None) if hasattr(f, 'id') else f.get("duration_ms")
            sub_dir = (
                compute_file_sub_dir(fpath, unit_path)
                if unit_path else ("" if hasattr(f, 'id') else f.get("sub_dir", ""))
            )
            entry = (
                {"id": f.id, "filename": f.filename, "path": f.path,
                 "media_type": f.media_type, "size_bytes": f.size_bytes,
                 "width": getattr(f, "width", None),
                 "height": getattr(f, "height", None),
                 "duration_ms": duration,
                 "sub_dir": sub_dir}
                if hasattr(f, 'id') else {**f, "sub_dir": sub_dir}
            )
            self._full_files.append(entry)
            if fid:
                file_ids.append(fid)
        # 批量加载标签映射
        if file_ids:
            try:
                from app.db.engine import DatabaseManager
                from app.db.queries import get_all_mapped_files
                with DatabaseManager.session() as session:
                    all_mapped = get_all_mapped_files(session, file_ids=file_ids)
                    for fid in file_ids:
                        if fid in all_mapped:
                            self._tag_mappings[fid] = [t["id"] for t in all_mapped[fid]]
            except Exception:
                pass
        self._sort_in_place()
        self._apply_filter_in_place()
        self.endResetModel()

    def _sort_in_place(self) -> None:
        """对完整列表排序（在过滤前执行）。"""
        field = self._sort_field
        if not field:
            return
        rev = not self._sort_asc
        if field == "name":
            self._full_files.sort(key=lambda x: x.get("filename", "").lower(), reverse=rev)
        elif field == "size":
            self._full_files.sort(key=lambda x: x.get("size_bytes", 0), reverse=rev)

    def set_sort(self, field: str, ascending: bool = True) -> None:
        """设置排序字段并刷新。field: ''=默认, 'name'=名称, 'size'=大小。"""
        self._sort_field = field
        self._sort_asc = ascending
        self.beginResetModel()
        self._sort_in_place()
        self._apply_filter_in_place()
        self.endResetModel()

    def _apply_filter_in_place(self) -> None:
        """根据当前搜索/筛选条件过滤文件列表。"""
        filtered = self._full_files
        if self._search_text:
            keyword = self._search_text.lower()
            filtered = [f for f in filtered if keyword in f["filename"].lower()]
        if self._media_filter == "image":
            filtered = [f for f in filtered if f.get("media_type") == "image"]
        elif self._media_filter == "video":
            filtered = [f for f in filtered if f.get("media_type") == "video"]
        if self._subdir_filter is not None:
            filtered = [f for f in filtered if f.get("sub_dir", "") == self._subdir_filter]
        # 标签筛选：选中的标签取 AND 交集
        if self._tag_filter_ids:
            filtered = [
                f for f in filtered
                if all(tid in self._tag_mappings.get(f["id"], []) for tid in self._tag_filter_ids)
            ]
        self._files = filtered

    def apply_filter(self, search_text: str | None = None,
                     media_filter: str | None = None) -> None:
        """应用搜索/媒体类型筛选。None 参数表示保持原值不变。"""
        if search_text is not None:
            self._search_text = search_text
        if media_filter is not None:
            self._media_filter = media_filter
        self.beginResetModel()
        self._apply_filter_in_place()
        self.endResetModel()

    def set_subdir_filter(self, subdir: Optional[str]) -> None:
        """按单元内相对子目录筛选文件（None=全部，''=本目录）。"""
        self._subdir_filter = subdir
        self.beginResetModel()
        self._apply_filter_in_place()
        self.endResetModel()

    def set_tag_filter(self, tag_ids: list[int]) -> None:
        """按标签筛选文件。"""
        self._tag_filter_ids = tag_ids
        self.beginResetModel()
        self._apply_filter_in_place()
        self.endResetModel()

    def reload_tags(self) -> None:
        """重新加载所有文件的标签映射并刷新显示。"""
        file_ids = [f["id"] for f in self._full_files if f.get("id")]
        self._tag_mappings.clear()
        if file_ids:
            try:
                from app.db.queries import get_all_mapped_files
                with DatabaseManager.session() as session:
                    all_mapped = get_all_mapped_files(session, file_ids=file_ids)
                    for fid in file_ids:
                        if fid in all_mapped:
                            self._tag_mappings[fid] = [t["id"] for t in all_mapped[fid]]
            except Exception:
                pass
        self.beginResetModel()
        self._apply_filter_in_place()
        self.endResetModel()

    @Slot(int, str)
    def on_thumb_ready(self, file_id: int, thumb_path: str) -> None:
        pixmap = QPixmap(thumb_path)
        if pixmap.isNull():
            return
        # 缓存淘汰：超过上限时移除最旧的条目
        if len(self._thumb_cache) >= self._max_cache_size:
            oldest_keys = list(self._thumb_cache.keys())[:self._max_cache_size // 4]
            for k in oldest_keys:
                del self._thumb_cache[k]
        self._thumb_cache[file_id] = pixmap
        for row, f in enumerate(self._files):
            if f["id"] == file_id:
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])
                break

    @property
    def file_list(self) -> list[dict]:
        return self._files

    @property
    def sort_field(self) -> str:
        return self._sort_field

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self._files)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = index.row()
        if row < 0 or row >= len(self._files):
            return None
        mf = self._files[row]
        fid = mf["id"]

        if role == Qt.ItemDataRole.DisplayRole:
            return mf["filename"]
        if role == Qt.ItemDataRole.ToolTipRole:
            parts = [f"文件名: {mf['filename']}",
                     f"类型: {'视频' if mf.get('media_type') == 'video' else '图片'}",
                     f"大小: {format_size(mf.get('size_bytes', 0))}"]
            if mf.get("width") and mf.get("height"):
                parts.append(f"分辨率: {mf['width']} x {mf['height']}")
            return "\n".join(parts)
        if role == Qt.ItemDataRole.UserRole:
            return mf["path"]
        if role == Qt.ItemDataRole.UserRole + 1:
            return fid
        if role == Qt.ItemDataRole.UserRole + 2:
            return mf.get("media_type", "")
        if role == Qt.ItemDataRole.UserRole + 3:
            parts = [format_size(mf.get("size_bytes", 0))]
            mt = mf.get("media_type")
            if mt == "image":
                w, h = mf.get("width"), mf.get("height")
                if w and h:
                    parts.append(f"{w}×{h}")
            elif mt == "video":
                ms = mf.get("duration_ms")
                if ms and ms > 0:
                    s = ms // 1000
                    parts.append(f"{s//60:02d}:{s%60:02d}")
            return " | ".join(parts)
        if role == Qt.ItemDataRole.DecorationRole:
            return self._thumb_cache.get(fid)
        return None


# ============================================================
# 文件夹卡片模型
# ============================================================

def _short_date(iso_str: Optional[str]) -> str:
    if not iso_str:
        return ""
    text = str(iso_str)
    if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
        return text[2:10]
    return text[:10]


class FolderCardModel(QAbstractListModel):
    def __init__(self, data: list[dict], parent=None) -> None:
        super().__init__(parent)
        self._data = data
        self._pixmaps: dict[int, QPixmap] = {}

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self._data)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = index.row()
        if row < 0 or row >= len(self._data):
            return None
        d = self._data[row]
        raw_date = d.get("content_modified_at") or d.get("created_at") or ""

        if role == Qt.ItemDataRole.DisplayRole:
            return d["name"]
        if role == Qt.ItemDataRole.ToolTipRole:
            parts = [
                d["name"],
                f"{d['file_count']} 个文件",
                f"共 {format_size(d['total_size'])}",
            ]
            if raw_date:
                parts.append(f"日期: {str(raw_date)[:10]}")
            return "\n".join(parts)
        if role == Qt.ItemDataRole.UserRole:
            return d["path"]
        if role == Qt.ItemDataRole.UserRole + 1:
            return d["unit_id"]
        if role == Qt.ItemDataRole.UserRole + 2:
            return "folder"
        if role == Qt.ItemDataRole.UserRole + 3:
            size_text = format_size(d.get("total_size", 0))
            short_dt = _short_date(raw_date)
            return f"{size_text} · {short_dt}" if short_dt else size_text
        if role == Qt.ItemDataRole.DecorationRole:
            return self._pixmaps.get(row)
        return None

    def set_sort(self, field: str, ascending: bool = True) -> None:
        """按字段排序: 'name'/'size'/'date'。"""
        if not self._data:
            return
        self.beginResetModel()
        rev = not ascending
        if field == "name":
            self._data.sort(key=lambda x: x.get("name", "").lower(), reverse=rev)
        elif field == "size":
            self._data.sort(key=lambda x: x.get("total_size", 0), reverse=rev)
        elif field == "date":
            # 优先内容真实日期；旧数据无值时回退导入时间
            self._data.sort(
                key=lambda x: (x.get("content_modified_at")
                               or x.get("created_at", "")),
                reverse=rev,
            )
        self.endResetModel()

    def add_thumb(self, row: int, pixmap: QPixmap) -> None:
        self._pixmaps[row] = pixmap
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])


# ============================================================
# 网格视图
# ============================================================

class ThumbnailGridView(QListView):
    """缩略图网格视图。支持文件列表和文件夹卡片两种模式。"""

    file_double_clicked = Signal(int)
    file_selected = Signal(int)
    folder_selected = Signal(int)  # 单击文件夹卡片 → 左侧高亮
    folder_entered = Signal(int)  # 双击文件夹卡片 → 进入该单元
    back_requested = Signal()     # 空白区域双击 → 返回上一级
    preview_requested = Signal(int, str, str)  # file_id, file_path, media_type
    cover_from_file_requested = Signal(str)    # 右键图片 → 设为此单元封面
    file_selected_in_grid = Signal(int)        # file_id — 网格中单击文件时发射
    file_deleted = Signal()                    # 文件已删除，请求刷新

    def __init__(self, model: ThumbnailGridModel, config: AppConfig,
                 parent=None) -> None:
        super().__init__(parent)
        self._file_model = model       # 始终持有文件模型引用
        self._config = config
        self._thumb_worker: Optional[QThread] = None
        self._folder_worker: Optional[QThread] = None

        self.setModel(model)
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setUniformItemSizes(False)
        self.setWordWrap(True)
        self.setWrapping(True)
        self.setFlow(QListView.Flow.LeftToRight)
        self._delegate = ThumbnailDelegate(config)
        self.setItemDelegate(self._delegate)
        # ScrollPerPixel：连续平滑滚动；singleStep 设小让每齿移动更细腻
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(20)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._last_responsive_grid: Optional[tuple[int, int, int]] = None

        ts = config.thumbnail_max_size
        spacing = max(6, config.grid_spacing)
        self.setIconSize(QSize(ts, ts))
        # 卡片 = 缩略图 + 7px 内边距 + 两行文字；gridSize 留出卡片间距。
        self.setGridSize(QSize(ts + 28, ts + 62))
        self.setSpacing(spacing)

        self.doubleClicked.connect(self._on_double_clicked)
        self.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.selectionModel().selectionChanged.connect(self._on_any_selection_changed)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)
        self._saved_scroll = 0  # 返回文件夹卡片时恢复的滚动位置
        self._folder_card_scroll = 0  # 文件夹卡片视图的滚动位置（进入单元前保存）

    # ---- 响应式网格计算 ----

    def _compute_responsive_grid(self, avail_w: int, is_folder: bool) -> tuple[int, int, int]:
        """根据可用宽度与目标缩略图尺寸计算 (cell_w, cell_h, eff_ts)。

        预留 QListView padding 与垂直滚动条宽度（约 16px），避免恰好差几像素
        触发 Qt IconMode 换行而留出大片右侧空白。
        """
        pad_w = 24 if is_folder else 28
        pad_h = 52 if is_folder else 62
        target_ts = max(96, int(self._config.thumbnail_max_size or 256))
        target_cell_w = target_ts + pad_w
        usable_w = max(1, int(avail_w) - 16)
        cols = max(1, round(usable_w / target_cell_w))
        if usable_w >= 320 and cols < 2:
            cols = 2
        cell_w = max(110, usable_w // cols)
        eff_ts = max(80, cell_w - pad_w)
        cell_h = eff_ts + pad_h
        return (cell_w, cell_h, eff_ts)

    def _update_responsive_grid(self) -> None:
        if not self.isVisible():
            return
        vp_w = self.viewport().width()
        if vp_w < 240:
            return
        is_folder = isinstance(self.model(), FolderCardModel)
        grid = self._compute_responsive_grid(vp_w, is_folder)
        if grid == self._last_responsive_grid:
            return
        self._last_responsive_grid = grid
        cell_w, cell_h, eff_ts = grid
        self._delegate.set_thumb_size(eff_ts)
        self.setIconSize(QSize(eff_ts, eff_ts))
        self.setGridSize(QSize(cell_w, cell_h))
        self.doItemsLayout()
        self.viewport().update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_responsive_grid()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._update_responsive_grid()

    # ---- 公开方法 ----

    def load_unit(self, unit_id: int, restore_scroll: bool = False) -> None:
        """加载指定单元的文件列表。

        Args:
            restore_scroll: True=加载后恢复到之前的滚动位置（删除后刷新用）；
                           False=重置滚动到顶部（进入新单元时用）。
        """
        self._cancel_all_workers()
        # 进入文件视图前，保存当前卡片视图的滚动位置
        scrollbar = self.verticalScrollBar()
        self._folder_card_scroll = scrollbar.value() if scrollbar else 0
        # 保存当前滚动位置（文件夹卡片视图的位置或文件视图的位置）
        if restore_scroll:
            self._saved_scroll = scrollbar.value() if scrollbar else 0
        else:
            self._saved_scroll = 0
        self.setModel(self._file_model)  # 恢复文件模型
        self._reconnect_selection_signals()
        self._last_responsive_grid = None
        ts = self._config.thumbnail_max_size
        self._delegate.set_thumb_size(ts)
        self.setIconSize(QSize(ts, ts))
        self.setGridSize(QSize(ts + 28, ts + 62))
        self._update_responsive_grid()
        try:
            with DatabaseManager.session() as session:
                files = q.get_files_by_unit(session, unit_id)
                unit = q.get_unit_by_id(session, unit_id)
                unit_path = unit.path if unit else ""
                video_ids = [f.id for f in files if f.media_type == "video"]
                preferred_ms_map = (
                    q.get_best_face_frame_ms_map(session, video_ids) if video_ids else {}
                )
            self._file_model.set_files(files, unit_path=unit_path)
            self._start_thumb_worker(unit_path, preferred_ms_map=preferred_ms_map)
            # 删除后刷新：恢复滚动位置
            if restore_scroll and self._saved_scroll > 0:
                from PySide6.QtCore import QTimer
                scrollbar = self.verticalScrollBar()
                QTimer.singleShot(50, lambda: scrollbar.setValue(
                    min(self._saved_scroll, scrollbar.maximum())
                ))
            logger.info(f"加载单元 {unit_id}: {len(files)} 个文件")
        except Exception as e:
            logger.error(f"加载单元失败 {unit_id}: {e}")
            self._file_model.set_files([])

    def load_folder_cards(self, unit_data: list[dict], config: AppConfig,
                          reset_scroll: bool = True) -> None:
        """显示文件夹卡片视图。

        Args:
            reset_scroll: True=重置滚动到顶部（主动导航时用）；
                         False=恢复上次滚动位置（面包屑返回时用）。
        """
        self._cancel_all_workers()

        folder_model = FolderCardModel(unit_data)
        self.setModel(folder_model)
        self._reconnect_selection_signals()

        # 主动导航时重置滚动，面包屑返回时恢复上次位置
        if reset_scroll:
            self._folder_card_scroll = 0
        elif self._folder_card_scroll > 0:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(50, lambda: self.verticalScrollBar().setValue(
                min(self._folder_card_scroll, self.verticalScrollBar().maximum())
            ))

        self._last_responsive_grid = None
        ts = config.thumbnail_max_size
        self._delegate.set_thumb_size(ts)
        self.setIconSize(QSize(ts, ts))
        self.setGridSize(QSize(ts + 24, ts + 52))
        self._update_responsive_grid()

        cache_dir = config.thumbnail_cache_dir
        self._folder_worker = FolderPreviewWorker(unit_data, cache_dir, config)
        self._folder_worker.preview_ready.connect(
            lambda row, path: self.model().add_thumb(row, QPixmap(path)) if self.model() is folder_model else None
        )
        self._folder_worker.start()

    def apply_config(self, config: AppConfig) -> None:
        """运行期热更新配置（缩略图尺寸/画质/缓存目录/间距），无需重启。"""
        self._config = config
        self._file_model._config = config
        self._last_responsive_grid = None
        self._delegate.set_thumb_size(config.thumbnail_max_size)
        ts = config.thumbnail_max_size
        spacing = max(6, config.grid_spacing)
        self.setIconSize(QSize(ts, ts))
        if isinstance(self.model(), FolderCardModel):
            self.setGridSize(QSize(ts + 24, ts + 52))
        else:
            self.setGridSize(QSize(ts + 28, ts + 62))
        self.setSpacing(spacing)
        self._update_responsive_grid()
        self.doItemsLayout()
        self.viewport().update()

    def clear(self) -> None:
        """清空视图。"""
        self._cancel_all_workers()
        self.setModel(self._file_model)
        self._reconnect_selection_signals()
        self._file_model.set_files([])

    def select_file_by_id(self, file_id: int) -> None:
        """选中指定 ID 的文件缩略图。"""
        model = self.model()
        if isinstance(model, FolderCardModel):
            return
        for row in range(model.rowCount()):
            idx = model.index(row, 0)
            if model.data(idx, Qt.ItemDataRole.UserRole + 1) == file_id:
                sel = self.selectionModel()
                if sel:
                    sel.blockSignals(True)
                self.setCurrentIndex(idx)
                self.scrollTo(idx)
                self.setFocus()  # 确保键盘焦点在网格，空格预览生效
                if sel:
                    sel.blockSignals(False)
                return

    def select_folder_card_by_unit_id(self, unit_id: int) -> None:
        """在文件夹卡片模式中选中指定 unit_id 的卡片并滚动到可视位置。"""
        model = self.model()
        if not isinstance(model, FolderCardModel):
            return
        for row in range(model.rowCount()):
            idx = model.index(row, 0)
            if model.data(idx, Qt.ItemDataRole.UserRole + 1) == unit_id:
                sel = self.selectionModel()
                if sel:
                    sel.blockSignals(True)
                self.setCurrentIndex(idx)
                self.scrollTo(idx)
                if sel:
                    sel.blockSignals(False)
                return

    def refresh(self) -> None:
        self.update()
        self.viewport().update()

    # ---- 内部 ----

    def _compute_visible_range(self) -> tuple[int, int]:
        """返回当前视口中可见的模型行索引范围 (first_row, last_row)。"""
        model = self.model()
        if not model or model.rowCount() == 0:
            return (0, 0)
        vp = self.viewport()
        rect = vp.rect()
        top_idx = self.indexAt(rect.topLeft())
        bot_idx = self.indexAt(rect.bottomRight())
        n = model.rowCount() - 1
        first = top_idx.row() if top_idx.isValid() else 0
        last = bot_idx.row() if bot_idx.isValid() else n
        return (max(0, first), min(n, last))

    def _start_thumb_worker(
        self,
        unit_path: str,
        preferred_ms_map: Optional[dict[int, int]] = None,
    ) -> None:
        files = self._file_model.file_list
        if not files:
            return
        cache_dir = self._config.thumbnail_cache_dir
        if not cache_dir:
            cache_dir = Path(unit_path) / ".thumbnails" if unit_path else Path(".thumbnails")
        visible_range = self._compute_visible_range()
        self._thumb_worker = ThumbLoadWorker(
            files, cache_dir, self._config,
            visible_range=visible_range,
            preferred_ms_map=preferred_ms_map,
        )
        self._thumb_worker.thumb_ready.connect(self._file_model.on_thumb_ready)
        self._thumb_worker.start()

    def _cancel_all_workers(self) -> None:
        for w in (self._thumb_worker, self._folder_worker):
            if w and w.isRunning():
                w.requestInterruption()
                w.quit()
                w.wait(5000)
        self._thumb_worker = None
        self._folder_worker = None

    def _reconnect_selection_signals(self) -> None:
        """setModel 会替换 selectionModel，需要重新连接信号（先断开防重复）。"""
        sm = self.selectionModel()
        if sm is None:
            return
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for slot in (self._on_selection_changed, self._on_any_selection_changed):
                try:
                    sm.selectionChanged.disconnect(slot)
                except TypeError:
                    pass
        sm.selectionChanged.connect(self._on_selection_changed)
        sm.selectionChanged.connect(self._on_any_selection_changed)

    @Slot(QModelIndex)
    def _on_double_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        # 使用视图当前模型（非 self._file_model）
        model = index.model() or self.model()
        media_type = model.data(index, Qt.ItemDataRole.UserRole + 2)

        if media_type == "folder":
            unit_id = model.data(index, Qt.ItemDataRole.UserRole + 1)
            if unit_id:
                self.folder_entered.emit(unit_id)
            return

        # 普通文件
        fp = model.data(index, Qt.ItemDataRole.UserRole)
        if fp and os.path.exists(fp):
            try:
                os.startfile(fp)
            except Exception as e:
                logger.error(f"打开失败: {fp} - {e}")
        fid = model.data(index, Qt.ItemDataRole.UserRole + 1)
        if fid:
            self.file_double_clicked.emit(fid)

    @Slot()
    def _on_selection_changed(self) -> None:
        idxs = self.selectedIndexes()
        if not idxs:
            return
        model = self.model()
        fid = model.data(idxs[0], Qt.ItemDataRole.UserRole + 1)
        if fid:
            self.file_selected.emit(fid)
            if not isinstance(model, FolderCardModel):
                self.file_selected_in_grid.emit(fid)

    @Slot()
    def _on_any_selection_changed(self, selected, deselected) -> None:
        """监听选中变化：文件夹卡片模式 → 发射 folder_selected。"""
        indexes = selected.indexes()
        if not indexes:
            return
        model = self.model()
        if isinstance(model, FolderCardModel):
            unit_id = model.data(indexes[0], Qt.ItemDataRole.UserRole + 1)
            if unit_id:
                self.folder_selected.emit(unit_id)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            idxs = self.selectedIndexes()
            if idxs:
                model = self.model()
                fid = model.data(idxs[0], Qt.ItemDataRole.UserRole + 1)
                fp = model.data(idxs[0], Qt.ItemDataRole.UserRole)
                mt = model.data(idxs[0], Qt.ItemDataRole.UserRole + 2)
                if fid and fp and mt:
                    self.preview_requested.emit(fid, fp, mt)
                    event.accept()
                    return

        # Delete 键 → 删除选中文件
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            idxs = self.selectedIndexes()
            if idxs:
                model = self.model()
                if isinstance(model, FolderCardModel):
                    super().keyPressEvent(event)
                    return
                fid = model.data(idxs[0], Qt.ItemDataRole.UserRole + 1)
                fp = model.data(idxs[0], Qt.ItemDataRole.UserRole)
                if fid and fp:
                    self._delete_file(fp, fid)
                    event.accept()
                    return

        super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        """双击：左键正常处理，右键弹菜单不打开文件。"""
        if event.button() == Qt.MouseButton.RightButton:
            self._on_context_menu(event.pos())
            event.accept()
            return
        idx = self.indexAt(event.pos())
        if not idx.isValid():
            self.back_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    @Slot()
    def _on_context_menu(self, pos) -> None:
        """右键菜单：预览、设封面、删除。"""
        from PySide6.QtWidgets import QMenu
        idx = self.indexAt(pos)
        if not idx.isValid():
            return
        model = idx.model()
        media_type = model.data(idx, Qt.ItemDataRole.UserRole + 2) or ""
        file_path = model.data(idx, Qt.ItemDataRole.UserRole)
        if not file_path:
            return
        fid = model.data(idx, Qt.ItemDataRole.UserRole + 1)

        menu = QMenu(self)

        # 预览（图片 & 视频）
        if media_type in ("image", "video") and fid:
            act_preview = menu.addAction("预览")
            act_preview.triggered.connect(
                lambda *args, fid=fid, fp=file_path, mt=media_type:
                    self.preview_requested.emit(fid, fp, mt)
            )

        # 设为此文件夹封面（图片和视频都可以）
        if media_type in ("image", "video"):
            menu.addSeparator()
            act_cover = menu.addAction("设为此文件夹封面")
            act_cover.triggered.connect(
                lambda *args, fp=file_path: self.cover_from_file_requested.emit(fp)
            )

        # HEIC 转换
        ext = os.path.splitext(file_path)[1].lower()
        if ext in (".heic", ".heif"):
            menu.addSeparator()
            act_heic = menu.addAction("转换为 JPG")
            from app.core.heic_converter import is_heic_file
            if not is_heic_file(Path(file_path)):
                act_heic.setEnabled(False)
                act_heic.setToolTip("文件头不是 HEIC 格式")
            act_heic.triggered.connect(
                lambda *args, fp=file_path: self._convert_heic_file(fp)
            )

        # 分配标签
        if fid:
            menu.addSeparator()
            tag_menu = QMenu("分配标签", self)
            try:
                with DatabaseManager.session() as session:
                    all_tags = q.get_all_tags(session)
                    file_tag_ids = [t.id for t in q.get_file_tags(session, fid)]
            except Exception:
                all_tags = []
                file_tag_ids = []

            for tag in all_tags:
                tag_action = QAction(f" {tag.name}", tag_menu)
                tag_action.setCheckable(True)
                tag_action.setChecked(tag.id in file_tag_ids)
                tag_action.setData((fid, tag.id))
                tag_action.triggered.connect(self._on_tag_toggle)
                tag_menu.addAction(tag_action)

            if all_tags:
                menu.addMenu(tag_menu)
            else:
                no_tag_action = QAction("（暂无标签）", tag_menu)
                no_tag_action.setEnabled(False)
                tag_menu.addAction(no_tag_action)
                menu.addMenu(tag_menu)

        # 删除文件
        if file_path and fid:
            menu.addSeparator()
            del_action = menu.addAction("删除文件")
            del_action.setToolTip("将文件移至回收站并从媒体库移除")
            del_action.triggered.connect(
                lambda *args, fp=file_path, fid=fid: self._delete_file(fp, fid)
            )

        menu.exec(self.viewport().mapToGlobal(pos))

    def _convert_heic_file(self, file_path: str) -> None:
        """右键菜单触发单个 HEIC 文件转换（走与批量相同的检查/转换对话框）。"""
        from app.ui.dialogs.heic_convert import HeicConvertDialog
        HeicConvertDialog.run_for_files([file_path], self, self._config)
        self.refresh()

    def _on_tag_toggle(self) -> None:
        """切换文件标签。"""
        action = self.sender()
        if not action:
            return
        fid, tag_id = action.data()
        checked = action.isChecked()

        try:
            with DatabaseManager.session() as session:
                current_ids = [t.id for t in q.get_file_tags(session, fid)]
                if checked and tag_id not in current_ids:
                    current_ids.append(tag_id)
                elif not checked and tag_id in current_ids:
                    current_ids.remove(tag_id)
                q.set_file_tags(session, fid, current_ids)
        except Exception as e:
            logger.warning(f"标签更新失败: {e}")
            action.setChecked(not checked)  # 回滚

        self._file_model.reload_tags()

    def _delete_file(self, file_path: str, file_id: int) -> None:
        """删除单个文件：统一走 unit_service（判卷 / 清缩略图 / 删库）。"""
        from PySide6.QtWidgets import QMessageBox
        reply = QMessageBox.question(
            self, "确认删除",
            f"确定要将此文件移至回收站？\n{os.path.basename(file_path)}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            from app.services import unit_service
            result = unit_service.delete_file(file_id, config=self._config)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "删除失败", f"删除时发生异常: {e}")
            return
        if not result.ok:
            err_msg = result.message or "删除失败"
            if "未连接" in err_msg:
                hint = "磁盘未连接，请先连接该磁盘后再删除。"
            elif "占用" in err_msg or "used by another process" in err_msg:
                hint = "文件被其他程序占用，请关闭可能正在使用该文件的程序后重试。"
            else:
                hint = err_msg
            QMessageBox.critical(self, "删除失败", f"无法删除文件:\n{hint}")
            return

        self.file_deleted.emit()
