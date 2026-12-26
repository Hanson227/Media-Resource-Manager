# -*- coding: utf-8 -*-
"""桌面端查重工作区 —— 二级分组列表 ↔ 内嵌对比详情视图。

完整对齐 Web 端 DedupPage 核心交互：
  - 操作栏 + 人脸阈值下拉 + 多帧精查开关
  - 待补扫旧策略视频提示条 + 旧规则结果提示条
  - 三分栏 Tab（疑似重复 / 疑似相关 / 同演员线索）
  - 按左侧单元折叠的二级分组列表（每页 50 组 + 加载更多，避免截断）
  - 分组与子项异步封面缩略图（人脸优先帧，走 ThumbnailGenerator 校验）
  - 记住每个 Tab 的展开分组与滚动条位置，从详情返回无缝恢复
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from config import AppConfig
from app.db import queries as q
from app.db.engine import DatabaseManager
from app.ui import theme
from app.ui.dedup.detail_widget import DedupDetailWidget
from app.ui.dedup.thumb_loader import DedupThumbLoader
from app.ui.icons import icon
from app.utils.constants import DEDUP_RESULT_VERSION, FACE_SCAN_VERSION

logger = logging.getLogger(__name__)

_GROUPS_PER_PAGE = 50
_CHILDREN_PER_GROUP = 200
_FACE_THRESHOLD_OPTIONS = (
    (0.363, "0.363 官方（线索最多）"),
    (0.45, "0.45 推荐"),
    (0.50, "0.50 更严"),
    (0.60, "0.60 最严"),
)


class _CoverLabel(QLabel):
    """分组/子项圆角缩略图封面占位与异步替换。"""

    def __init__(self, size: int = 44, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setObjectName("dedupCover")
        self._size = size
        self._has_thumb = False
        self._apply_placeholder_icon()

    def _apply_placeholder_icon(self) -> None:
        ico_size = max(16, int(self._size * 0.45))
        self.setPixmap(icon("folder", theme.SUBTEXT_0, ico_size).pixmap(ico_size, ico_size))
        self.setText("")

    def set_pixmap_path(self, path: str) -> None:
        pix = QPixmap(path)
        if pix.isNull():
            if not self._has_thumb:
                self._apply_placeholder_icon()
            return
        scaled = pix.scaled(
            self._size - 2,
            self._size - 2,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        # 居中裁剪成正方形，避免宽图拉伸
        if scaled.width() > self._size or scaled.height() > self._size:
            x = max(0, (scaled.width() - self._size) // 2)
            y = max(0, (scaled.height() - self._size) // 2)
            scaled = scaled.copy(x, y, self._size, self._size)
        self._has_thumb = True
        self.setPixmap(scaled)
        self.setText("")


class _ClickableGroupHeader(QFrame):
    """可点击展开/收起的分组头容器。"""

    toggled = Signal()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggled.emit()
        super().mousePressEvent(event)


class _ClickableChildCard(QFrame):
    """支持双击打开对比详情的子项卡片。"""

    activated = Signal()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.activated.emit()
        super().mouseDoubleClickEvent(event)


def _is_row_stale(dr, files_a: int, files_b: int) -> bool:
    if int(getattr(dr, "computed_version", 0) or 0) < DEDUP_RESULT_VERSION:
        return True
    min_files = max(0, min(files_a, files_b))
    return int(getattr(dr, "match_count", 0) or 0) > min_files


def _tab_query_params(tab_key: str) -> tuple[str, Optional[str]]:
    if tab_key == "duplicate":
        return "duplicate", None
    if tab_key == "face":
        return "related", "face"
    return "related", "file"


class DedupWorkspaceWidget(QWidget):
    """查重一级页面核心工作区。"""

    start_dedup_requested = Signal(float, bool)
    rescan_faces_requested = Signal(str)
    open_unit_requested = Signal(int)
    preview_requested = Signal(list, int)
    resolve_pair_requested = Signal(int, int, str)
    data_mutated = Signal()

    def __init__(self, config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._config = config
        self._tab: str = "duplicate"  # "duplicate" | "related" | "face"
        self._pages_loaded_by_tab: dict[str, int] = {
            "duplicate": 1, "related": 1, "face": 1,
        }
        self._expanded_by_tab: dict[str, set[int]] = {
            "duplicate": set(), "related": set(), "face": set(),
        }
        self._scroll_by_tab: dict[str, int] = {
            "duplicate": 0, "related": 0, "face": 0,
        }
        self._groups: list[dict] = []
        self._groups_total: int = 0
        self._tab_counts: dict[str, int] = {
            "duplicate": 0, "related": 0, "face_only": 0, "stale": 0, "total": 0,
        }
        self._cover_labels: dict[int, list[_CoverLabel]] = {}
        self._cover_items: dict[int, dict] = {}
        self._cover_pref_ms: dict[int, int] = {}
        self._thumb_worker: Optional[DedupThumbLoader] = None
        self._child_containers: dict[int, QVBoxLayout] = {}
        self._child_wrappers: dict[int, QWidget] = {}
        self._group_arrows: dict[int, QLabel] = {}
        self._running = False
        self._detail_dirty = False

        self._setup_ui()
        self.refresh_stats()

    # ------------------------------------------------------------
    # 兼容属性与公共接口
    # ------------------------------------------------------------

    @property
    def stale_banner(self) -> QFrame:
        return self._stale_banner

    @property
    def current_tab(self) -> str:
        return self._tab

    @property
    def detail_widget(self) -> DedupDetailWidget:
        return self._detail

    def selected_face_threshold(self) -> float:
        data = self._face_thresh_combo.currentData()
        try:
            return float(data)
        except (TypeError, ValueError):
            return float(self._config.face_similarity_threshold)

    def refine_faces_enabled(self) -> bool:
        return bool(self._refine_faces_check.isChecked())

    def update_config(self, config: AppConfig) -> None:
        self._config = config
        self._detail.update_config(config)

    def set_running(self, running: bool, phase_text: str = "") -> None:
        self._running = bool(running)
        self._start_btn.setEnabled(not running)
        self._start_btn.setText("查重中…" if running else "开始查重")
        self._recompute_btn.setEnabled(not running)
        self._face_thresh_combo.setEnabled(not running)
        self._refine_faces_check.setEnabled(not running)
        self._face_scan_btn.setEnabled(not running)
        self._rescan_btn.setEnabled(not running)
        if running:
            self._run_phase_label.setText(phase_text or "正在查重…")
            self._run_phase_bar.show()
        else:
            self._run_phase_bar.hide()

    def stop_workers(self) -> None:
        DedupThumbLoader.stop_worker(self._thumb_worker)
        self._thumb_worker = None
        self._detail.stop_workers()

    # ------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._stack = QStackedWidget()
        outer.addWidget(self._stack, 1)

        # ==== Page 0：分组列表页 ====
        list_page = QWidget()
        list_layout = QVBoxLayout(list_page)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(10)

        # 操作栏
        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self._start_btn = QPushButton("开始查重")
        self._start_btn.setObjectName("primaryBtn")
        self._start_btn.setToolTip("执行查重（Ctrl+D）")
        self._start_btn.clicked.connect(self._emit_start_dedup)
        action_row.addWidget(self._start_btn)

        self._rescan_btn = QPushButton("重扫视频人脸")
        self._rescan_btn.clicked.connect(lambda: self.rescan_faces_requested.emit(""))
        action_row.addWidget(self._rescan_btn)

        refresh_btn = QPushButton("刷新列表")
        refresh_btn.clicked.connect(self.refresh_stats)
        action_row.addWidget(refresh_btn)
        action_row.addStretch(1)
        list_layout.addLayout(action_row)

        # 运行参数栏
        opt_row = QHBoxLayout()
        opt_row.setSpacing(14)
        thresh_lbl = QLabel("人脸线索阈值")
        thresh_lbl.setObjectName("pageHint")
        opt_row.addWidget(thresh_lbl)

        self._face_thresh_combo = QComboBox()
        best_idx = 1
        best_diff = 999.0
        cur_t = float(getattr(self._config, "face_similarity_threshold", 0.45) or 0.45)
        for i, (val, label) in enumerate(_FACE_THRESHOLD_OPTIONS):
            self._face_thresh_combo.addItem(label, val)
            diff = abs(val - cur_t)
            if diff < best_diff:
                best_diff = diff
                best_idx = i
        self._face_thresh_combo.setCurrentIndex(best_idx)
        opt_row.addWidget(self._face_thresh_combo)

        self._refine_faces_check = QCheckBox("精查疑似同演员视频（多帧重扫，约 2~3 分钟）")
        self._refine_faces_check.setChecked(True)
        opt_row.addWidget(self._refine_faces_check)
        opt_row.addStretch(1)
        list_layout.addLayout(opt_row)

        # 运行阶段条
        self._run_phase_bar = QFrame()
        self._run_phase_bar.setObjectName("dedupInfoBlue")
        rpl = QHBoxLayout(self._run_phase_bar)
        rpl.setContentsMargins(12, 7, 12, 7)
        rpl.setSpacing(10)
        self._run_phase_label = QLabel("正在查重…")
        self._run_phase_label.setObjectName("dedupInfoBlueText")
        rpl.addWidget(self._run_phase_label)
        pbar = QProgressBar()
        pbar.setRange(0, 0)
        pbar.setMaximumWidth(220)
        rpl.addWidget(pbar, 1)
        self._run_phase_bar.hide()
        list_layout.addWidget(self._run_phase_bar)

        # 旧策略人脸视频待补扫提示条
        self._face_scan_banner = QFrame()
        self._face_scan_banner.setObjectName("dedupInfoBlue")
        fs_row = QHBoxLayout(self._face_scan_banner)
        fs_row.setContentsMargins(12, 8, 12, 8)
        fs_row.setSpacing(10)
        self._face_scan_label = QLabel("")
        self._face_scan_label.setObjectName("dedupInfoBlueText")
        self._face_scan_label.setWordWrap(True)
        fs_row.addWidget(self._face_scan_label, 1)
        self._face_scan_btn = QPushButton("补扫全部")
        self._face_scan_btn.clicked.connect(lambda: self.rescan_faces_requested.emit("all"))
        fs_row.addWidget(self._face_scan_btn)
        self._face_scan_banner.hide()
        list_layout.addWidget(self._face_scan_banner)

        # 旧规则结果提示条
        self._stale_banner = QFrame()
        self._stale_banner.setObjectName("staleBanner")
        stale_row = QHBoxLayout(self._stale_banner)
        stale_row.setContentsMargins(12, 8, 12, 8)
        stale_row.setSpacing(10)
        self._stale_label = QLabel("")
        self._stale_label.setObjectName("staleBannerText")
        self._stale_label.setWordWrap(True)
        stale_row.addWidget(self._stale_label, 1)
        self._recompute_btn = QPushButton("立即重算")
        self._recompute_btn.clicked.connect(self._emit_start_dedup)
        stale_row.addWidget(self._recompute_btn)
        self._stale_banner.hide()
        list_layout.addWidget(self._stale_banner)

        # 三个分栏标签
        tab_row = QHBoxLayout()
        tab_row.setSpacing(8)
        self._tab_btns: dict[str, QPushButton] = {}
        for key, label in (
            ("duplicate", "疑似重复 (0)"),
            ("related", "疑似相关 (0)"),
            ("face", "同演员线索 (0)"),
        ):
            btn = QPushButton(label)
            btn.setObjectName("dedupTabBtn")
            btn.setCheckable(True)
            btn.setChecked(key == self._tab)
            btn.clicked.connect(lambda _=False, k=key: self.set_tab(k))
            self._tab_btns[key] = btn
            tab_row.addWidget(btn)
        tab_row.addStretch(1)
        list_layout.addLayout(tab_row)

        # 分组列表滚动区
        self._list_scroll = QScrollArea()
        self._list_scroll.setWidgetResizable(True)
        self._list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._list_scroll.setObjectName("pageScroll")
        self._list_scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._list_scroll.setMinimumHeight(240)
        self._groups_host = QWidget()
        self._groups_host.setObjectName("pageContent")
        self._groups_layout = QVBoxLayout(self._groups_host)
        self._groups_layout.setContentsMargins(0, 2, 4, 12)
        self._groups_layout.setSpacing(8)
        self._list_scroll.setWidget(self._groups_host)
        list_layout.addWidget(self._list_scroll, 1)

        # 底部状态与分页
        bottom_row = QHBoxLayout()
        self._load_more_btn = QPushButton("加载更多分组")
        self._load_more_btn.clicked.connect(self._on_load_more)
        self._load_more_btn.hide()
        bottom_row.addWidget(self._load_more_btn)
        bottom_row.addStretch(1)
        self._summary_label = QLabel("")
        self._summary_label.setObjectName("pageHint")
        bottom_row.addWidget(self._summary_label)
        list_layout.addLayout(bottom_row)

        self._stack.addWidget(list_page)

        # ==== Page 1：内嵌对比详情页 ====
        self._detail = DedupDetailWidget(self._config, self, embedded=True)
        self._detail.back_requested.connect(self._back_to_list)
        self._detail.open_unit_requested.connect(self.open_unit_requested.emit)
        self._detail.preview_requested.connect(self.preview_requested.emit)
        self._detail.resolve_requested.connect(self._on_detail_resolved)
        self._detail.merged.connect(self._on_detail_mutated)
        self._detail.files_deleted.connect(self._on_detail_mutated)
        self._stack.addWidget(self._detail)

    # ------------------------------------------------------------
    # 状态刷新与 Tab
    # ------------------------------------------------------------

    @Slot()
    def _emit_start_dedup(self) -> None:
        self.start_dedup_requested.emit(
            self.selected_face_threshold(),
            self.refine_faces_enabled(),
        )

    def set_tab(self, tab_key: str) -> None:
        if tab_key not in ("duplicate", "related", "face"):
            return
        if self._stack.currentIndex() == 0:
            self._scroll_by_tab[self._tab] = self._list_scroll.verticalScrollBar().value()
        self._tab = tab_key
        for k, btn in self._tab_btns.items():
            btn.setChecked(k == tab_key)
        self._stack.setCurrentIndex(0)
        self._reload_groups(restore_scroll=True)

    def refresh_stats(self) -> None:
        try:
            with DatabaseManager.session() as session:
                counts = q.count_dedup_results_by_level(session)
                pending_videos = q.count_videos_needing_face_scan(session, FACE_SCAN_VERSION)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"加载查重统计失败: {e}")
            return

        self._tab_counts = counts
        self._tab_btns["duplicate"].setText(f"疑似重复 ({counts.get('duplicate', 0)})")
        self._tab_btns["related"].setText(f"疑似相关 ({counts.get('related', 0)})")
        self._tab_btns["face"].setText(f"同演员线索 ({counts.get('face_only', 0)})")

        stale_n = int(counts.get("stale", 0))
        recomputable_stale_n = int(counts.get("stale_recomputable", stale_n))
        outside_scope_n = max(0, stale_n - recomputable_stale_n)
        if stale_n > 0:
            if recomputable_stale_n > 0:
                message = (
                    f"有 {recomputable_stale_n} 条活跃单元结果由旧规则计算，"
                    "为避免误导已隐藏旧数字。"
                )
                if outside_scope_n:
                    message += (
                        f"另有 {outside_scope_n} 条涉及已排除或合并单元，"
                        "当前重算不会覆盖。"
                    )
            else:
                message = (
                    f"有 {outside_scope_n} 条旧规则结果涉及已排除或合并单元，"
                    "当前重算不会覆盖。"
                )
            self._stale_label.setText(message)
            self._recompute_btn.setVisible(recomputable_stale_n > 0)
            self._stale_banner.show()
        else:
            self._stale_banner.hide()

        if pending_videos > 0:
            est_min = max(1, round(pending_videos * 10 * 0.082 / 60))
            self._face_scan_label.setText(
                f"还有 {pending_videos} 个视频的人脸是旧策略扫的（只取中间一帧，正脸不在中点就漏检）。"
            )
            self._face_scan_btn.setText(f"补扫全部（约 {est_min} 分钟）")
            self._face_scan_banner.show()
        else:
            self._face_scan_banner.hide()

        if self._stack.currentIndex() == 0:
            self._reload_groups(restore_scroll=True)
        else:
            self._detail_dirty = True

    def _on_load_more(self) -> None:
        self._scroll_by_tab[self._tab] = self._list_scroll.verticalScrollBar().value()
        self._pages_loaded_by_tab[self._tab] = self._pages_loaded_by_tab.get(self._tab, 1) + 1
        self._reload_groups(restore_scroll=True)

    # ------------------------------------------------------------
    # 二级分组列表
    # ------------------------------------------------------------

    def _clear_groups_ui(self) -> None:
        self._cover_labels.clear()
        self._cover_items.clear()
        self._cover_pref_ms.clear()
        self._child_containers.clear()
        self._child_wrappers.clear()
        self._group_arrows.clear()
        while self._groups_layout.count():
            item = self._groups_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _reload_groups(self, *, restore_scroll: bool = False) -> None:
        DedupThumbLoader.stop_worker(self._thumb_worker)
        self._thumb_worker = None
        if restore_scroll:
            target_scroll = self._scroll_by_tab.get(self._tab, 0)
        else:
            target_scroll = 0

        level, evidence = _tab_query_params(self._tab)
        pages_loaded = max(1, self._pages_loaded_by_tab.get(self._tab, 1))
        per_page = pages_loaded * _GROUPS_PER_PAGE

        try:
            with DatabaseManager.session() as session:
                groups, total = q.get_dedup_groups(
                    session,
                    unresolved_only=True,
                    level=level,
                    evidence=evidence,
                    page=1,
                    per_page=per_page,
                )
                anchors = [g["anchor_unit_id"] for g in groups]
                unit_map = {
                    u.id: u.name for u in q.get_units_by_ids(session, anchors)
                } if anchors else {}
                covers = q.get_unit_cover_files(session, anchors) if anchors else {}
                cover_fids = [fid for fid, _ in covers.values()]
                pref_map = q.get_best_face_frame_ms_map(session, cover_fids) if cover_fids else {}
        except Exception as e:  # noqa: BLE001
            logger.warning(f"加载查重分组失败: {e}")
            groups, total, unit_map, covers, pref_map = [], 0, {}, {}, {}

        self._groups = groups
        self._groups_total = total
        self._clear_groups_ui()

        if not groups:
            empty_msg = {
                "duplicate": "当前没有待处置的疑似重复记录。",
                "related": "当前没有待查看的疑似相关记录。",
                "face": "当前没有待查看的同演员线索。",
            }.get(self._tab, "暂无记录")
            empty_lbl = QLabel(empty_msg)
            empty_lbl.setObjectName("emptyHint")
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_lbl.setContentsMargins(0, 48, 0, 48)
            self._groups_layout.addWidget(empty_lbl)
        else:
            expanded = self._expanded_by_tab.setdefault(self._tab, set())
            for g in groups:
                anchor_id = int(g["anchor_unit_id"])
                name = unit_map.get(anchor_id, f"单元 {anchor_id}")
                cover_info = covers.get(anchor_id)
                self._groups_layout.addWidget(
                    self._build_group_widget(g, name, cover_info, pref_map, anchor_id in expanded)
                )
                if anchor_id in expanded:
                    self._populate_group_children(anchor_id)

        self._groups_layout.addStretch(1)
        self._start_cover_loading()

        # 更新分页按钮与底部摘要
        remaining = total - len(groups)
        if remaining > 0:
            self._load_more_btn.setText(f"加载更多分组（已显示 {len(groups)} / {total} 组）")
            self._load_more_btn.show()
        else:
            self._load_more_btn.hide()

        if self._tab == "duplicate":
            tab_total = self._tab_counts.get("duplicate", 0)
        elif self._tab == "face":
            tab_total = self._tab_counts.get("face_only", 0)
        else:
            tab_total = self._tab_counts.get("related", 0)
        self._summary_label.setText(
            f"共 {total} 组（{tab_total} 条待处理）" if total else "当前分栏暂无待处理记录"
        )

        QTimer.singleShot(
            0, lambda v=target_scroll: self._list_scroll.verticalScrollBar().setValue(v)
        )

    def _register_cover(
        self,
        label: _CoverLabel,
        cover_info: Optional[tuple[int, str]],
        pref_map: dict[int, int],
    ) -> None:
        if not cover_info:
            return
        fid, fpath = cover_info
        if not fid or not fpath:
            return
        self._cover_labels.setdefault(int(fid), []).append(label)
        if int(fid) not in self._cover_items:
            ext = Path(fpath).suffix.lower()
            is_video = ext in {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".ts", ".m2ts", ".flv", ".wmv", ".mpg", ".mpeg"}
            self._cover_items[int(fid)] = {
                "id": int(fid),
                "path": fpath,
                "media_type": "video" if is_video else "image",
            }
        if int(fid) in pref_map:
            self._cover_pref_ms[int(fid)] = int(pref_map[int(fid)])

    def _build_group_widget(
        self,
        g: dict,
        anchor_name: str,
        cover_info: Optional[tuple[int, str]],
        pref_map: dict[int, int],
        is_expanded: bool,
    ) -> QWidget:
        anchor_id = int(g["anchor_unit_id"])
        box = QWidget()
        vl = QVBoxLayout(box)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(4)

        header = _ClickableGroupHeader()
        header.setObjectName("dedupGroupCard")
        header.setCursor(Qt.CursorShape.PointingHandCursor)
        hl = QHBoxLayout(header)
        hl.setContentsMargins(12, 10, 12, 10)
        hl.setSpacing(10)

        arrow = QLabel("▼" if is_expanded else "▶")
        arrow.setObjectName("pageHint")
        arrow.setFixedWidth(16)
        self._group_arrows[anchor_id] = arrow
        hl.addWidget(arrow)

        cover = _CoverLabel(46)
        self._register_cover(cover, cover_info, pref_map)
        hl.addWidget(cover)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        unit_btn = QPushButton(anchor_name)
        unit_btn.setObjectName("dedupUnitLink")
        unit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        unit_btn.setToolTip("打开该资源单元")
        unit_btn.clicked.connect(lambda _=False, uid=anchor_id: self.open_unit_requested.emit(uid))
        title_col.addWidget(unit_btn, 0, Qt.AlignmentFlag.AlignLeft)

        sub_parts = [f"{g['pair_count']} 组待处理"]
        if g.get("stale"):
            sub_parts.append("含旧规则结果")
        elif self._tab == "face":
            sub_parts.append("同演员线索")
        elif g.get("match_types"):
            sub_parts.append(str(g["match_types"]))
        sub_lbl = QLabel(" · ".join(sub_parts))
        sub_lbl.setObjectName("pageHint")
        title_col.addWidget(sub_lbl)
        hl.addLayout(title_col, 1)

        if g.get("stale"):
            badge = QLabel("待重算")
            badge.setObjectName("dedupPillAmber")
        elif self._tab == "face":
            badge = QLabel(f"{g['pair_count']} 个相关单元")
            badge.setObjectName("dedupPillHint")
        else:
            badge = QLabel(f"{g['pair_count']} 条")
            badge.setObjectName("dedupPill")
        hl.addWidget(badge)

        header.toggled.connect(lambda aid=anchor_id: self._toggle_group(aid))
        vl.addWidget(header)

        child_wrap = QWidget()
        child_layout = QVBoxLayout(child_wrap)
        child_layout.setContentsMargins(28, 2, 0, 4)
        child_layout.setSpacing(6)
        child_wrap.setVisible(is_expanded)
        self._child_wrappers[anchor_id] = child_wrap
        self._child_containers[anchor_id] = child_layout
        vl.addWidget(child_wrap)
        return box

    def expand_group(self, anchor_unit_id: int) -> None:
        """程序化展开指定分组（供外部与自动化测试调用）。"""
        expanded = self._expanded_by_tab.setdefault(self._tab, set())
        if anchor_unit_id in expanded:
            return
        expanded.add(anchor_unit_id)
        wrap = self._child_wrappers.get(anchor_unit_id)
        arrow = self._group_arrows.get(anchor_unit_id)
        if wrap is not None:
            wrap.setVisible(True)
        if arrow is not None:
            arrow.setText("▼")
        self._populate_group_children(anchor_unit_id)
        self._start_cover_loading()

    def _toggle_group(self, anchor_unit_id: int) -> None:
        expanded = self._expanded_by_tab.setdefault(self._tab, set())
        wrap = self._child_wrappers.get(anchor_unit_id)
        arrow = self._group_arrows.get(anchor_unit_id)
        if anchor_unit_id in expanded:
            expanded.discard(anchor_unit_id)
            if wrap is not None:
                wrap.setVisible(False)
            if arrow is not None:
                arrow.setText("▶")
            return
        expanded.add(anchor_unit_id)
        if wrap is not None:
            wrap.setVisible(True)
        if arrow is not None:
            arrow.setText("▼")
        self._populate_group_children(anchor_unit_id)
        self._start_cover_loading()

    def _populate_group_children(self, anchor_unit_id: int) -> None:
        layout = self._child_containers.get(anchor_unit_id)
        if layout is None:
            return
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        level, evidence = _tab_query_params(self._tab)
        try:
            with DatabaseManager.session() as session:
                rows, total = q.get_dedup_results_page(
                    session,
                    unresolved_only=True,
                    page=1,
                    per_page=_CHILDREN_PER_GROUP,
                    level=level,
                    evidence=evidence,
                    unit_a_id=anchor_unit_id,
                )
                rids = [r.id for r in rows]
                hint_counts = q.get_face_hint_counts(session, rids) if rids else {}
                b_ids = list({r.unit_b_id for r in rows})
                unit_map = {
                    u.id: u for u in q.get_units_by_ids(session, b_ids)
                } if b_ids else {}
                covers = q.get_unit_cover_files(session, b_ids) if b_ids else {}
                cover_fids = [fid for fid, _ in covers.values()]
                pref_map = q.get_best_face_frame_ms_map(session, cover_fids) if cover_fids else {}
        except Exception as e:  # noqa: BLE001
            logger.warning(f"加载分组子项失败 anchor={anchor_unit_id}: {e}")
            return

        for dr in rows:
            ub = unit_map.get(dr.unit_b_id)
            ub_name = ub.name if ub else f"单元 {dr.unit_b_id}"
            files_a = int(dr.total_files_a or 0)
            files_b = int(dr.total_files_b or (ub.file_count if ub else 0) or 0)
            stale = _is_row_stale(dr, files_a, files_b)
            min_f = max(1, min(files_a, files_b)) if (files_a and files_b) else 1
            mc = int(dr.match_count or 0)
            hint_n = int(hint_counts.get(dr.id, 0))

            card = _ClickableChildCard()
            card.setObjectName("dedupSubCard")
            row_l = QHBoxLayout(card)
            row_l.setContentsMargins(10, 8, 10, 8)
            row_l.setSpacing(10)

            cover = _CoverLabel(38)
            self._register_cover(cover, covers.get(dr.unit_b_id), pref_map)
            row_l.addWidget(cover)

            info = QVBoxLayout()
            info.setSpacing(2)
            ub_btn = QPushButton(ub_name)
            ub_btn.setObjectName("dedupUnitLink")
            ub_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            ub_btn.setToolTip("打开该资源单元")
            ub_btn.clicked.connect(
                lambda _=False, uid=dr.unit_b_id: self.open_unit_requested.emit(uid)
            )
            info.addWidget(ub_btn, 0, Qt.AlignmentFlag.AlignLeft)

            if stale:
                stat_text = "旧规则待重算"
                pill_obj = "dedupPillAmber"
            elif (dr.evidence_kind or "") == "face":
                stat_text = f"{hint_n} 处人脸线索" if hint_n else "人脸线索"
                pill_obj = "dedupPillHint"
            else:
                stat_text = f"{mc}/{min_f} ({(mc / min_f) * 100:.0f}%)"
                if hint_n:
                    stat_text += f" · 人脸 {hint_n}"
                pill_obj = "dedupPill"

            stat_lbl = QLabel(stat_text)
            stat_lbl.setObjectName(pill_obj)
            info.addWidget(stat_lbl, 0, Qt.AlignmentFlag.AlignLeft)
            row_l.addLayout(info, 1)

            cmp_btn = QPushButton("对比处置")
            cmp_btn.setObjectName("primaryBtn")
            cmp_btn.clicked.connect(
                lambda _=False, rid=dr.id, st=stale: self.open_result(rid, stale=st)
            )
            row_l.addWidget(cmp_btn)

            wl_btn = QPushButton("白名单")
            wl_btn.clicked.connect(
                lambda _=False, a=dr.unit_a_id, b=dr.unit_b_id: self.resolve_pair_requested.emit(a, b, "whitelist")
            )
            row_l.addWidget(wl_btn)

            ign_btn = QPushButton("忽略")
            ign_btn.clicked.connect(
                lambda _=False, a=dr.unit_a_id, b=dr.unit_b_id: self.resolve_pair_requested.emit(a, b, "ignore")
            )
            row_l.addWidget(ign_btn)

            card.activated.connect(
                lambda rid=dr.id, st=stale: self.open_result(rid, stale=st)
            )
            layout.addWidget(card)

        if total > len(rows):
            more = QLabel(f"（本组共 {total} 条，已显示前 {len(rows)} 条）")
            more.setObjectName("pageHint")
            layout.addWidget(more)

    def _start_cover_loading(self) -> None:
        cache_dir = getattr(self._config, "thumbnail_cache_dir", None)
        if not cache_dir or not self._cover_items:
            return
        DedupThumbLoader.stop_worker(self._thumb_worker)
        self._thumb_worker = DedupThumbLoader(
            list(self._cover_items.values()),
            Path(cache_dir),
            self._config,
            self._cover_pref_ms,
            self,
        )
        self._thumb_worker.thumb_ready.connect(self._on_cover_ready)
        self._thumb_worker.start()

    @Slot(int, str)
    def _on_cover_ready(self, file_id: int, thumb_path: str) -> None:
        for lbl in self._cover_labels.get(file_id, ()):
            lbl.set_pixmap_path(thumb_path)

    # ------------------------------------------------------------
    # 详情切换与回调
    # ------------------------------------------------------------

    def open_result(self, result_id: int, *, stale: bool = False) -> bool:
        if stale:
            QMessageBox.information(
                self,
                "旧规则结果",
                "该记录由旧版查重规则生成，请先点击「立即重算」或「开始查重」更新结论。",
            )
            return False
        self._scroll_by_tab[self._tab] = self._list_scroll.verticalScrollBar().value()
        ok = self._detail.load_result_id(result_id)
        if not ok:
            self.refresh_stats()
            return False
        self._detail_dirty = False
        self._stack.setCurrentIndex(1)
        return True

    @Slot()
    def _back_to_list(self) -> None:
        self._detail.stop_workers()
        self._stack.setCurrentIndex(0)
        if self._detail_dirty:
            self._detail_dirty = False
            self.refresh_stats()
        else:
            v = self._scroll_by_tab.get(self._tab, 0)
            QTimer.singleShot(0, lambda pos=v: self._list_scroll.verticalScrollBar().setValue(pos))

    @Slot(int, int, str)
    def _on_detail_resolved(self, unit_a_id: int, unit_b_id: int, resolution: str) -> None:
        self.resolve_pair_requested.emit(unit_a_id, unit_b_id, resolution)
        self._detail_dirty = True
        self._back_to_list()
        self.refresh_stats()

    @Slot()
    def _on_detail_mutated(self) -> None:
        self._detail_dirty = True
        self.data_mutated.emit()
        self.refresh_stats()
