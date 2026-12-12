# -*- coding: utf-8 -*-
"""
主窗口 —— 应用主界面框架，GUI 信号总中枢。

连接所有组件：
- 左侧：FolderTreeView（文件夹树 + 右键菜单）
- 右侧：ThumbnailGridView（缩略图网格）
- 状态栏：进度、API 状态、扫描时间
- 工作线程：扫描、哈希、查重
"""

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from PySide6.QtCore import Qt, QSize, QTimer, QThread, Signal, Slot
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QMainWindow, QMenu, QSplitter, QWidget, QVBoxLayout,
    QHBoxLayout, QGridLayout, QStackedWidget, QListWidget, QListWidgetItem,
    QLabel, QMessageBox, QSystemTrayIcon, QApplication,
    QFileDialog, QPushButton, QLineEdit, QComboBox,
    QInputDialog, QAbstractItemView, QScrollArea, QFrame,
)

from config import AppConfig
from app.db.engine import DatabaseManager
from app.db import queries as q
from app.ui import theme
from app.ui.icons import icon
from app.ui.widgets.accordion_manager import AccordionManager
from app.ui.widgets.navigation_rail import NavigationRail
from app.ui.widgets.nav_card import NavCard
from app.ui.widgets.status_bar import MainStatusBar
from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView
from app.ui.right_panel.thumbnail_grid import (
    ThumbnailGridModel, ThumbnailGridView, FolderCardModel,
)
from app.ui.workers.scan_worker import ScanWorker
from app.ui.workers.hash_worker import HashWorker
from app.ui.workers.dedup_worker import DedupWorker
from app.services.file_ops import volume_available, volume_label
from app.core.watcher import FileWatcher, MediaFileEventHandler
from app.utils.constants import ExcludeReason, MediaType
from app.utils.file_helpers import format_size

logger = logging.getLogger(__name__)


class _CleanupWorker(QThread):
    """后台执行路径复核（启动时对整库逐个 stat，放 GUI 线程会卡窗口）。"""

    done = Signal(object)
    failed = Signal(str)

    def __init__(self, root_ids=None, parent=None) -> None:
        super().__init__(parent)
        self._root_ids = root_ids

    def run(self) -> None:
        try:
            self.done.emit(cleanup_missing_paths(self._root_ids))
        except Exception as e:  # noqa: BLE001 — 后台线程不能把异常抛给 Qt
            logger.error(f"路径清理失败: {e}", exc_info=True)
            self.failed.emit(str(e))


def cleanup_missing_paths(root_ids: Optional[Sequence[int]] = None) -> tuple[int, int, int]:
    """路径复核：把"确实不在了"的根目录/单元关掉或排除。

    参数:
        root_ids: 只复核这些根目录（None = 全部）。

    返回:
        (被关闭的根数, 被排除的单元数, 被自愈的根数)。

    与删除语义同源（见 `file_ops.volume_available`）：路径不可达有两种原因，
    必须区分 ——
      ① 内容被删/被移走（卷可达）→ 根目录置为不参与扫描、单元标 excluded；
      ② 磁盘没插 / 网络盘掉线（卷不可达）→ **原样保留**。按 ① 处理会让整个库
         瞬间"消失"：忘插盘启动一次，全部单元进"已忽略"，插回盘也回不来
         （实测事故，见 `docs/active/pitfalls.md`）。
    另外顺带自愈：之前被 ① 关掉的根，路径回来后重新参与扫描 —— 否则
    「刷新全部」只扫 `enabled` 的根，没有任何代码会把它改回 True，
    用户看到的永远是"刷新没用"。
    """
    cleaned_roots = 0
    cleaned_units = 0
    healed_roots = 0
    from app.services.path_remap_service import detect_letter_change

    with DatabaseManager.session() as session:
        roots = q.get_all_roots(session)
        if root_ids is not None:
            wanted = set(root_ids)
            roots = [r for r in roots if r.id in wanted]
        for root in roots:
            if not Path(root.path).is_dir():
                if not volume_available(root.path):
                    # 整根跳过：单元都在这个不可达的卷上，逐个判也没意义
                    logger.warning(
                        f"磁盘{volume_label(root.path)}未连接，保留全部记录: {root.path}")
                    continue
                logger.info(f"根目录已不存在，标记不参与扫描: {root.path}")
                q.set_root_enabled(session, root.id, False)
                cleaned_roots += 1
            elif not root.enabled:
                logger.info(f"根目录已恢复，重新参与扫描: {root.path}")
                q.set_root_enabled(session, root.id, True)
                healed_roots += 1
            # 盘符被另一块磁盘占用时"根路径可达"、但库里内容其实全不在（实测事故）：
            # 这种情况绝不能按"内容没了"批量排除 —— 否则界面全空，而对话框里又
            # 没有可改库的条目。保留原样，交给扫描守卫弹「修复媒体库路径」。
            if detect_letter_change(root.path) is not None:
                logger.warning(f"疑似盘符变化，保留全部单元不排除: {root.path}")
                continue
            for stale in q.get_units_by_root(session, root.id):
                if stale.status != "active" or Path(stale.path).is_dir():
                    continue
                if not volume_available(stale.path):
                    continue
                logger.info(f"单元路径已不存在，标记排除: {stale.name}")
                q.mark_unit_excluded(session, stale.id,
                                     reason=ExcludeReason.AUTO_MISSING.value)
                cleaned_units += 1
    if healed_roots:
        logger.info(f"根目录自愈: {healed_roots} 个重新参与扫描")
    return cleaned_roots, cleaned_units, healed_roots


class MainWindow(QMainWindow):
    """应用主窗口 —— GUI 信号总中枢。"""

    # ---- 信号 ----
    scan_requested = Signal(str)
    root_added = Signal(str)
    dedup_requested = Signal()
    refresh_requested = Signal()
    filesystem_changed = Signal(str)

    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        self._config = config
        self._current_unit_id: Optional[int] = None
        self._last_sort_field: str = ""
        self._last_sort_asc: bool = True
        self._scan_worker: Optional[ScanWorker] = None
        self._hash_worker: Optional[HashWorker] = None
        self._dedup_worker: Optional[DedupWorker] = None
        self._scan_queue: list[str] = []  # 串行扫描队列
        self._cleanup_worker: Optional[_CleanupWorker] = None
        self._watcher = None
        self._fs_pending_paths: set[str] = set()
        self._fs_refresh_timer = QTimer(self)
        self._fs_refresh_timer.setSingleShot(True)
        self._fs_refresh_timer.setInterval(500)
        self._fs_refresh_timer.timeout.connect(self._flush_filesystem_changes)

        # 搜索防抖定时器 — 每次按键重置，150ms 空闲后触发放行
        self._filter_timer = QTimer()
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(150)
        self._filter_timer.timeout.connect(self._apply_current_filter)

        # 窗口基本属性
        self.setWindowTitle(config.window_title)
        self.resize(config.window_width, config.window_height)

        # 构建 UI 组件
        self._setup_menu_bar()
        self._setup_central_area()
        self._setup_status_bar()
        self._setup_system_tray()
        self._restore_window_geometry()

        # 手风琴管理器（需在 _tree_view 创建后初始化）
        self._accordion = AccordionManager(self._tree_view)

        # 核心：信号连线
        self._connect_signals()

        # 初始加载文件夹树 + 自动清理已删除的路径
        self._tree_view.refresh_model()
        QTimer.singleShot(120, self._select_initial_unit)
        QTimer.singleShot(100, self._cleanup_missing_paths)
        self.filesystem_changed.connect(self._on_filesystem_changed)
        self._setup_file_watcher()

        logger.info("主窗口初始化完成")

    # ============================================================
    # 菜单栏
    # ============================================================

    def _setup_menu_bar(self) -> None:
        menubar = self.menuBar()

        # 文件
        file_menu = menubar.addMenu("文件(&F)")
        add_root_action = QAction("添加媒体库(&A)...", self)
        add_root_action.setShortcut(QKeySequence("Ctrl+O"))
        add_root_action.setStatusTip("选择一个文件夹作为媒体库根目录")
        add_root_action.triggered.connect(self._on_add_root)
        file_menu.addAction(add_root_action)

        rescan_action = QAction("重新扫描(&R)", self)
        rescan_action.setShortcut(QKeySequence("F5"))
        rescan_action.setStatusTip("重新扫描所有媒体库")
        rescan_action.triggered.connect(self._on_refresh_all)
        file_menu.addAction(rescan_action)
        file_menu.addSeparator()

        exit_action = QAction("退出(&X)", self)
        exit_action.setShortcut(QKeySequence("Alt+F4"))
        exit_action.triggered.connect(self._on_exit)
        file_menu.addAction(exit_action)

        # 工具（按用途分组，避免 13 项平铺）
        tools_menu = menubar.addMenu("工具(&T)")

        organize_menu = tools_menu.addMenu("查重与整理")
        dedup_action = QAction("查重(&D)...", self)
        dedup_action.setShortcut(QKeySequence("Ctrl+D"))
        dedup_action.setStatusTip("对选中的资源单元执行查重比对")
        dedup_action.triggered.connect(self._on_start_dedup)
        organize_menu.addAction(dedup_action)

        tag_action = QAction("管理标签(&T)...", self)
        tag_action.setStatusTip("创建、编辑或删除文件标签")
        tag_action.triggered.connect(self._on_manage_tags)
        organize_menu.addAction(tag_action)

        face_rescan_action = QAction("重扫视频人脸(&F)...", self)
        face_rescan_action.setStatusTip(
            "按定间隔多帧重新检测视频人脸（旧数据只取了中间一帧，线索不准）")
        face_rescan_action.triggered.connect(self._on_rescan_faces)
        organize_menu.addAction(face_rescan_action)

        media_menu = tools_menu.addMenu("文件与媒体")
        heic_action = QAction("HEIC 检查与转换(&H)...", self)
        heic_action.setStatusTip("检查媒体库里全部 HEIC 文件并批量转换为 JPG")
        heic_action.triggered.connect(self._on_heic_convert)
        media_menu.addAction(heic_action)

        excluded_action = QAction("管理已排除文件夹(&L)...", self)
        excluded_action.setStatusTip("查看和管理已被排除的文件夹列表")
        excluded_action.triggered.connect(self._on_manage_excluded)
        media_menu.addAction(excluded_action)

        repair_action = QAction("修复媒体库路径(&P)...", self)
        repair_action.setStatusTip(
            "移动盘换了盘符后，把库里失效的绝对路径改到新位置（改前自动备份数据库）")
        repair_action.triggered.connect(self._on_repair_paths)
        media_menu.addAction(repair_action)

        maintenance_menu = tools_menu.addMenu("网络与维护")
        smb_action = QAction("SMB 共享(&S)...", self)
        smb_action.setStatusTip("设置局域网 SMB 文件共享，供手机访问媒体库")
        smb_action.triggered.connect(self._on_open_smb)
        maintenance_menu.addAction(smb_action)

        reset_db_action = QAction("重置数据库(&Z)...", self)
        reset_db_action.setStatusTip("删除所有扫描数据并重新初始化数据库")
        reset_db_action.triggered.connect(self._on_reset_db)
        maintenance_menu.addAction(reset_db_action)

        tools_menu.addSeparator()
        settings_action = QAction("设置(&E)...", self)
        settings_action.setShortcut(QKeySequence("Ctrl+,"))
        settings_action.triggered.connect(self._on_open_settings)
        tools_menu.addAction(settings_action)

        # 帮助
        help_menu = menubar.addMenu("帮助(&H)")
        messages_action = QAction("消息中心(&M)", self)
        messages_action.setShortcut(QKeySequence("Ctrl+M"))
        messages_action.triggered.connect(self._on_open_messages)
        help_menu.addAction(messages_action)
        help_menu.addSeparator()
        about_action = QAction("关于(&A)", self)
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

    # ============================================================
    # 工具栏
    # ============================================================

    @Slot()
    def _select_initial_unit(self) -> None:
        """启动时自动选中第一个可见单元。

        旧行为是一进来右侧网格全空、左树占满整个窗口，看起来像「坏了」。
        自动选中后直接铺满缩略图，也顺便给左侧树一个明确的当前项。
        """
        if self._current_unit_id is not None:
            return
        unit_id = self._tree_view.find_first_visible_unit()
        if unit_id is None:
            return
        self._tree_view.select_unit(unit_id)

    # ============================================================
    # 中央区域：左树 + 右网格
    # ============================================================

    def _setup_central_area(self) -> None:
        """构建「一级导航 + 页面栈」。

        五个一级入口固定在最左侧；原来散落在菜单/工具栏/对话框里的功能
        分别归入对应页面的操作卡片，页面本身只做入口，不复制业务逻辑。
        """
        self._nav_rail = NavigationRail()
        self._nav_rail.add_item(
            "媒体库", icon("library", theme.SUBTEXT_1),
            "媒体库根目录、扫描与数据位置")
        self._nav_rail.add_item(
            "单元", icon("units", theme.SUBTEXT_1),
            "资源单元与文件浏览")
        self._nav_rail.add_item(
            "查重", icon("dedup", theme.SUBTEXT_1),
            "查重、合并与清理")
        self._nav_rail.add_item(
            "工具", icon("tools", theme.SUBTEXT_1),
            "HEIC、标签、路径与维护工具")
        self._nav_rail.add_item(
            "设置", icon("settings", theme.SUBTEXT_1),
            "应用设置与关于")
        self._nav_rail.page_changed.connect(self._switch_page)

        # 消息是全局入口，不占一级页面；放在 rail 底部常驻。
        self._msg_btn = self._nav_rail.add_footer_action(
            "消息", icon("message", theme.SUBTEXT_1),
            "打开消息中心 (Ctrl+M)")
        self._msg_btn.clicked.connect(self._on_open_messages)

        self._page_contents: list[QWidget] = []
        self._pages = QStackedWidget()
        self._pages.addWidget(self._build_library_page())
        self._pages.addWidget(self._build_unit_page())
        self._pages.addWidget(self._build_dedup_page())
        self._pages.addWidget(self._build_tools_page())
        self._pages.addWidget(self._build_settings_page())

        central = QWidget()
        central.setObjectName("mainShell")
        shell = QHBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        shell.addWidget(self._nav_rail)
        shell.addWidget(self._pages, 1)
        self.setCentralWidget(central)
        self._sync_page_widths()

        # 默认落在「单元」页，保留启动即看到库内容的习惯
        self._pages.setCurrentIndex(1)
        self._nav_rail.set_current(1, emit=False)

    # ---- 页面骨架 -------------------------------------------------

    def _page_shell(self, title: str, subtitle: str):
        """非单元页的统一骨架：可滚动、内容最大宽度 1120 居中。"""
        page = QWidget()
        page.setObjectName("sectionPage")
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setObjectName("pageScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        host = QWidget()
        host.setObjectName("pageHost")
        host_layout = QHBoxLayout(host)
        host_layout.setContentsMargins(0, 0, 0, 0)
        host_layout.setSpacing(0)
        host_layout.addStretch(1)

        content = QWidget()
        content.setObjectName("pageContent")
        content.setMaximumWidth(1120)
        self._page_contents.append(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(8, 42, 8, 36)
        layout.setSpacing(18)

        title_label = QLabel(title)
        title_label.setObjectName("pageTitle")
        subtitle_label = QLabel(subtitle)
        subtitle_label.setObjectName("pageSubtitle")
        subtitle_label.setWordWrap(True)
        layout.addWidget(title_label)
        layout.addWidget(subtitle_label)
        layout.addSpacing(6)

        host_layout.addWidget(content, 0, Qt.AlignmentFlag.AlignTop)
        host_layout.addStretch(1)
        scroll.setWidget(host)
        outer.addWidget(scroll)
        return page, layout

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self._sync_page_widths()

    def _sync_page_widths(self) -> None:
        """让非单元页的内容列在大屏上居中、在窄屏上不溢出。

        QHBoxLayout 两侧 stretch 只能把「sizeHint 宽度」的控件居中；这里把
        内容列固定为 min(1120, 可用宽度)，才能在 1440 宽屏幕上得到设计稿的
        版心，而不是缩成左上角一小块。
        """
        contents = getattr(self, "_page_contents", None)
        rail = getattr(self, "_nav_rail", None)
        if not contents or rail is None:
            return
        available = max(560, self.width() - rail.width() - 72)
        target = min(1120, available)
        for content in contents:
            if content.width() != target:
                content.setFixedWidth(target)

    def _add_nav_card(self, layout, title: str, desc: str, handler,
                      icon_name: str = "folder") -> NavCard:
        card = NavCard(title, desc, icon_name)
        card.clicked.connect(handler)
        layout.addWidget(card)
        return card

    def _add_nav_card_grid(self, layout,
                           cards: list[tuple[str, str, object, str]]) -> None:
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)
        for index, (title, desc, handler, icon_name) in enumerate(cards):
            card = NavCard(title, desc, icon_name)
            card.clicked.connect(handler)
            grid.addWidget(card, index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

    # ---- 媒体库页 -------------------------------------------------

    def _build_library_page(self):
        page, layout = self._page_shell(
            "媒体库",
            "管理媒体库根目录与扫描。数据位置、迁移和缩略图缓存在「设置 → 存储」中。")

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        add_btn = QPushButton("＋ 添加媒体库")
        add_btn.setObjectName("primaryBtn")
        add_btn.clicked.connect(self._on_add_root)
        action_row.addWidget(add_btn)
        scan_btn = QPushButton("扫描选中")
        scan_btn.clicked.connect(self._on_library_scan_selected)
        action_row.addWidget(scan_btn)
        refresh_btn = QPushButton("刷新列表")
        refresh_btn.clicked.connect(self._reload_library_roots)
        action_row.addWidget(refresh_btn)
        action_row.addStretch(1)
        layout.addLayout(action_row)

        self._library_roots = QListWidget()
        self._library_roots.setObjectName("libraryRoots")
        self._library_roots.setMinimumHeight(120)
        self._library_roots.setMaximumHeight(340)
        self._library_roots.setIconSize(QSize(26, 26))
        self._library_roots.setSpacing(2)
        self._library_roots.itemDoubleClicked.connect(self._on_library_root_activated)
        layout.addWidget(self._library_roots)

        hint = QLabel("双击根目录开始扫描；盘符变化后请到「工具 → 修复媒体库路径」。")
        hint.setObjectName("pageHint")
        layout.addWidget(hint)
        layout.addStretch(1)
        return page

    def _reload_library_roots(self) -> None:
        if not hasattr(self, "_library_roots"):
            return
        self._library_roots.clear()
        try:
            with DatabaseManager.session() as session:
                roots = q.get_all_roots(session)
        except Exception as exc:  # noqa: BLE001 — 页面刷新不能把异常抛到 Qt
            logger.warning(f"刷新媒体库列表失败: {exc}")
            return
        for root in roots:
            prefix = "" if root.enabled else "已停用 · "
            name = Path(root.path).name or root.path
            item = QListWidgetItem(
                icon("folder", theme.ACCENT if root.enabled else theme.OVERLAY_1, 20),
                f"{prefix}{name}\n{root.path}")
            item.setToolTip(root.path)
            item.setData(Qt.ItemDataRole.UserRole, root.id)
            item.setData(Qt.ItemDataRole.UserRole + 1, root.path)
            item.setSizeHint(QSize(0, 54))
            self._library_roots.addItem(item)
        if not roots:
            placeholder = QListWidgetItem("还没有媒体库根目录。点击「＋ 添加媒体库」开始。")
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            placeholder.setSizeHint(QSize(0, 54))
            self._library_roots.addItem(placeholder)
        # 列表高度随条目数收缩，避免只有一两个根目录时留下大片空白。
        rows = max(1, len(roots))
        self._library_roots.setFixedHeight(min(340, 58 * rows + 8))

    def _on_library_root_activated(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.ItemDataRole.UserRole + 1)
        if path:
            self._switch_page(1)
            self._start_scan(path)

    def _on_library_scan_selected(self) -> None:
        item = self._library_roots.currentItem()
        if item is None:
            QMessageBox.information(self, "扫描", "请先在列表中选择一个媒体库根目录。")
            return
        self._on_library_root_activated(item)

    # ---- 单元页（原有左树 + 右网格） -------------------------------

    def _build_unit_page(self):
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("unitSplitter")
        splitter.setChildrenCollapsible(False)

        # ---- 左侧：文件夹树 ----
        left_panel = QWidget()
        left_panel.setObjectName("leftPanel")
        left_panel.setMinimumWidth(340)
        left_panel.setMaximumWidth(480)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(12, 10, 6, 10)
        left_layout.setSpacing(6)

        self._tree_model = FolderTreeModel(self._config)
        self._tree_view = FolderTreeView(self._tree_model)
        left_layout.addWidget(self._tree_view)

        splitter.addWidget(left_panel)

        # ---- 右侧：标题 + 工具栏 + 缩略图网格 ----
        right_panel = QWidget()
        right_panel.setObjectName("rightPanel")
        right_panel.setMinimumWidth(560)
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(16, 10, 18, 10)
        right_layout.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(10)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self._right_header = QLabel("资源单元")
        self._right_header.setObjectName("unitTitle")
        self._right_subheader = QLabel("从左侧选择一个资源单元")
        self._right_subheader.setObjectName("unitSubtitle")
        title_col.addWidget(self._right_header)
        title_col.addWidget(self._right_subheader)
        header.addLayout(title_col, 1)

        self._search_input = QLineEdit()
        self._search_input.setObjectName("unitSearch")
        self._search_input.setPlaceholderText("搜索文件名…")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setMaximumWidth(210)
        self._search_input.textChanged.connect(self._on_search)
        header.addWidget(self._search_input)

        self._filter_combo = QComboBox()
        self._filter_combo.addItem("全部", None)
        self._filter_combo.addItem("仅图片", MediaType.IMAGE.value)
        self._filter_combo.addItem("仅视频", MediaType.VIDEO.value)
        self._filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        self._filter_combo.setMaximumWidth(92)
        header.addWidget(self._filter_combo)

        self._sort_name_btn = QPushButton("名称↑")
        self._sort_name_btn.setObjectName("chipBtn")
        self._sort_name_btn.setCheckable(True)
        self._sort_name_btn.setToolTip("按文件名排序")
        self._sort_name_btn.clicked.connect(lambda: self._on_sort("name"))
        header.addWidget(self._sort_name_btn)

        self._sort_size_btn = QPushButton("大小↑")
        self._sort_size_btn.setObjectName("chipBtn")
        self._sort_size_btn.setCheckable(True)
        self._sort_size_btn.setToolTip("按文件大小排序")
        self._sort_size_btn.clicked.connect(lambda: self._on_sort("size"))
        header.addWidget(self._sort_size_btn)
        right_layout.addLayout(header)

        # 面包屑导航栏（返回按钮）
        self._breadcrumb = QPushButton("← 返回文件夹列表")
        self._breadcrumb.setObjectName("breadcrumb")
        self._breadcrumb.clicked.connect(self._on_breadcrumb_back)
        self._breadcrumb.hide()
        right_layout.addWidget(self._breadcrumb)

        # 标签筛选栏（只在文件模式显示）
        from app.ui.widgets.tag_filter import TagFilterBar
        self._tag_bar = TagFilterBar()
        self._tag_bar.tag_filter_changed.connect(self._on_tag_filter_changed)
        right_layout.addWidget(self._tag_bar)

        self._grid_model = ThumbnailGridModel(self._config)
        self._grid_view = ThumbnailGridView(self._grid_model, self._config)

        # 未选中单元时的空状态：比一整块纯黑更像"这里应该有内容"。
        self._grid_empty = QWidget()
        self._grid_empty.setObjectName("gridEmpty")
        empty_layout = QVBoxLayout(self._grid_empty)
        empty_layout.setContentsMargins(24, 24, 24, 24)
        empty_layout.setSpacing(10)
        empty_layout.addStretch(1)
        empty_icon = QLabel()
        empty_icon.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        empty_icon.setPixmap(icon("image", theme.OVERLAY_0, 52).pixmap(52, 52))
        empty_layout.addWidget(empty_icon)
        empty_title = QLabel("从一个资源单元开始")
        empty_title.setObjectName("emptyTitle")
        empty_title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addWidget(empty_title)
        empty_hint = QLabel("从左侧选择单元；还没有内容时，先到「媒体库」添加根目录并扫描。")
        empty_hint.setObjectName("emptyHint")
        empty_hint.setWordWrap(True)
        empty_hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addWidget(empty_hint)
        empty_layout.addStretch(1)

        self._grid_stack = QStackedWidget()
        self._grid_stack.addWidget(self._grid_empty)
        self._grid_stack.addWidget(self._grid_view)
        right_layout.addWidget(self._grid_stack, 1)

        self._right_footer = QLabel("0 个项目 | 共 0 B")
        self._right_footer.setObjectName("rightFooter")
        right_layout.addWidget(self._right_footer)

        splitter.addWidget(right_panel)
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        # setSizes 必须在 addWidget 之后调用；否则 Qt 会以「只有一个子控件」
        # 的方式分配，右侧详情面板被压成 0 宽（树占满整页）。
        left_pct = self._config.splitter_ratio_left
        left_width = max(360, min(480, int(self.width() * left_pct / 100) or 380))
        splitter.setSizes([left_width, max(560, self.width() - left_width)])

        self._splitter = splitter
        return splitter

    def _show_grid(self, visible: bool) -> None:
        """切换右侧「空状态 / 缩略图网格」。"""
        if hasattr(self, "_grid_stack"):
            self._grid_stack.setCurrentIndex(1 if visible else 0)

    def _set_unit_subtitle(self, text: str) -> None:
        if hasattr(self, "_right_subheader"):
            self._right_subheader.setText(text)

    # ---- 查重页 ---------------------------------------------------

    def _build_dedup_page(self):
        page, layout = self._page_shell(
            "查重",
            "先建立哈希索引，再按 MD5 / 视频帧 / 感知哈希比对。"
            "查重结果会在完成后以列表打开，可逐对查看并处置。")
        self._add_nav_card_grid(layout, [
            ("开始查重", "对当前选中的单元或全库执行查重（Ctrl+D）", self._on_start_dedup, "scan"),
            ("重扫视频人脸", "按定间隔多帧重新检测人脸，提升同演员线索准确度", self._on_rescan_faces, "face"),
        ])
        self._dedup_stat_labels = self._add_stat_strip(layout, [
            ("duplicate", "疑似重复"),
            ("related", "疑似相关"),
            ("face_only", "同演员线索"),
            ("stale", "旧规则待重算"),
        ])
        self._refresh_dedup_stats()
        layout.addStretch(1)
        return page

    def _add_stat_strip(self, layout, items) -> dict:
        """一行指标卡（查重页用：结果为空时也不至于整页空荡）。"""
        strip = QFrame()
        strip.setObjectName("statStrip")
        row = QHBoxLayout(strip)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        labels = {}
        for key, text in items:
            card = QFrame()
            card.setObjectName("statCard")
            col = QVBoxLayout(card)
            col.setContentsMargins(16, 12, 16, 12)
            col.setSpacing(2)
            value = QLabel("—")
            value.setObjectName("statValue")
            caption = QLabel(text)
            caption.setObjectName("statLabel")
            col.addWidget(value)
            col.addWidget(caption)
            row.addWidget(card, 1)
            labels[key] = value
        layout.addWidget(strip)
        return labels

    def _refresh_dedup_stats(self) -> None:
        labels = getattr(self, "_dedup_stat_labels", None)
        if not labels:
            return
        try:
            with DatabaseManager.session() as session:
                counts = q.count_dedup_results_by_level(session)
            for key, label in labels.items():
                label.setText(str(counts.get(key, 0)))
        except Exception as e:  # noqa: BLE001 — 指标卡失败不应影响页面
            logger.warning(f"加载查重统计失败: {e}")

    # ---- 工具页 ---------------------------------------------------

    def _build_tools_page(self):
        page, layout = self._page_shell(
            "工具",
            "媒体处理与维护类工具。设置项统一收在「设置」页，避免同一功能多个入口。")
        self._add_nav_card_grid(layout, [
            ("HEIC 检查与转换", "扫描媒体库中的 HEIC 并批量转换为 JPG", self._on_heic_convert, "image"),
            ("管理标签", "创建、编辑、删除标签并分配给文件", self._on_manage_tags, "tag"),
            ("已排除文件夹", "查看并恢复被用户或扫描排除的单元", self._on_manage_excluded, "folder"),
            ("修复媒体库路径", "换盘符后把失效绝对路径改到新位置（先备份数据库）", self._on_repair_paths, "path"),
            ("SMB 共享", "设置局域网 SMB 共享，供手机/平板访问", self._on_open_smb, "network"),
            ("重扫视频人脸", "按定间隔多帧重新检测视频人脸", self._on_rescan_faces, "face"),
            ("重置数据库", "删除所有扫描数据并重新初始化（危险操作）", self._on_reset_db, "database"),
            ("消息中心", "查看扫描、查重、HEIC 等任务产生的消息", self._on_open_messages, "message"),
        ])
        layout.addStretch(1)
        return page

    # ---- 设置页 ---------------------------------------------------

    def _build_settings_page(self):
        page, layout = self._page_shell(
            "设置",
            "媒体库、存储、网络、播放与维护分区；同一功能只保留一个入口。")
        self._add_nav_card_grid(layout, [
            ("打开完整设置", "媒体库、存储、缩略图、网络、文件监控、播放、转换", self._on_open_settings, "settings"),
            ("存储与数据位置", "数据根目录、数据库与缩略图缓存位置、迁移", lambda: self._open_settings_tab(1), "database"),
            ("缩略图与缓存", "缩略图尺寸、质量、缓存清理", lambda: self._open_settings_tab(2), "image"),
            ("网络与安全", "监听地址、端口与 PIN 访问", lambda: self._open_settings_tab(3), "network"),
            ("文件监控", "媒体库变化时自动刷新", lambda: self._open_settings_tab(4), "refresh"),
            ("播放与预览", "预览窗口与手势相关设置", lambda: self._open_settings_tab(5), "play"),
            ("转换与维护", "HEIC 转换质量、源文件处理与冲突策略", lambda: self._open_settings_tab(6), "tools"),
            ("关于", "版本与项目说明", self._show_about, "message"),
        ])
        layout.addStretch(1)
        return page

    def _switch_page(self, index: int) -> None:
        """切换一级页面，并同步导航栏选中态。"""
        if not hasattr(self, "_pages"):
            return
        if index < 0 or index >= self._pages.count():
            return
        self._pages.setCurrentIndex(index)
        self._nav_rail.set_current(index, emit=False)
        if index == 0:
            self._reload_library_roots()
        elif index == 2:
            self._refresh_dedup_stats()

    def _open_settings_tab(self, index: int) -> None:
        from app.ui.dialogs.settings import SettingsDialog
        dialog = SettingsDialog(self._config, self)
        dialog.settings_saved.connect(self._on_settings_saved)
        dialog.data_root_migrated.connect(self._on_settings_saved)
        dialog.set_current_tab(index)
        dialog.exec()

    # ============================================================
    # 状态栏
    # ============================================================

    def _setup_status_bar(self) -> None:
        self._status_bar = MainStatusBar(self._config)
        self.setStatusBar(self._status_bar)
        # 先按配置给个初值；main.py 在 API 真正启动后会再调
        # apply_api_status(True/False)，避免"启动失败仍显示运行中"。
        self._status_bar.set_api_status(self._config.api_enabled)
        self._status_bar.cancel_requested.connect(self._on_cancel_current_task)

    def apply_api_status(self, running: bool, port: int | None = None) -> None:
        """由入口在 API 服务器真实启动/失败后调用，状态栏不再硬编码。"""
        self._status_bar.set_api_status(bool(running))
        if port:
            from app.ui.widgets.status_bar import _get_local_ip
            self._status_bar._ip_label.setText(
                f"📋 {_get_local_ip()}:{port}")

    # ============================================================
    # 系统托盘
    # ============================================================

    def _setup_system_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self._tray_icon = QSystemTrayIcon(self)
        self._tray_icon.setToolTip(self._config.window_title)
        app_icon = self.windowIcon()
        if not app_icon.isNull():
            self._tray_icon.setIcon(app_icon)
        tray_menu = QMenu()
        show_a = QAction("显示主窗口", tray_menu)
        show_a.triggered.connect(self._on_tray_show)
        tray_menu.addAction(show_a)
        tray_menu.addSeparator()
        quit_a = QAction("退出", tray_menu)
        quit_a.triggered.connect(self._on_exit)
        tray_menu.addAction(quit_a)
        self._tray_icon.setContextMenu(tray_menu)
        self._tray_icon.activated.connect(self._on_tray_activated)
        self._tray_icon.show()

    # ============================================================
    # 信号连线（核心）
    # ============================================================

    def _connect_signals(self) -> None:
        """连接所有组件之间的信号。"""
        # ---- 主窗口信号 → 扫描 ----
        self.root_added.connect(self._start_scan)

        # ---- 文件树 → 缩略图网格 ----
        self._tree_view.unit_selected.connect(self._on_unit_selected)
        self._tree_view.unit_double_clicked.connect(self._on_unit_double_clicked)
        

        # ---- 网格文件夹卡片 → 进入单元 ----
        self._grid_view.folder_entered.connect(self._on_unit_double_clicked)
        self._grid_view.folder_selected.connect(self._tree_view.select_unit_silent)
        self._grid_view.back_requested.connect(self._on_breadcrumb_back)

        # ---- 空格键预览 ----
        self._grid_view.preview_requested.connect(self._on_show_preview)

        # ---- 网格右键 → 封面设置 ----
        self._grid_view.cover_from_file_requested.connect(self._on_set_cover_from_file)

        # ---- 文件级联动 ----
        self._tree_view.file_selected_from_tree.connect(self._grid_view.select_file_by_id)
        self._grid_view.file_selected_in_grid.connect(self._on_file_selected_in_grid)
        self._grid_view.file_deleted.connect(self._on_reload_current_unit)

        # ---- 右键菜单：合并/拆分 ----
        self._tree_view.merge_requested.connect(self._on_merge_units)
        self._tree_view.split_requested.connect(self._on_split_unit)
        self._tree_view.mark_requested.connect(self._on_mark_unit)
        self._tree_view.unmark_requested.connect(self._on_unmark_unit)
        self._tree_view.star_requested.connect(self._on_star_unit)
        self._tree_view.unstar_requested.connect(self._on_unstar_unit)
        self._tree_view.exclude_requested.connect(self._on_exclude_unit)
        self._tree_view.cover_requested.connect(self._on_set_cover)
        self._tree_view.clear_cover_requested.connect(self._on_clear_cover)
        self._tree_view.delete_requested.connect(self._on_delete_unit)
        self._tree_view.heic_convert_requested.connect(self._on_unit_heic_convert)
        self._tree_view.remove_root_requested.connect(self._on_remove_root)

        # ---- F2 重命名 / Ctrl+C 复制路径 ----
        self._tree_view.rename_requested.connect(self._on_rename_unit)
        self._tree_view.copy_path_requested.connect(self._on_copy_path)

        # ---- 刷新 ----
        self.refresh_requested.connect(self._on_refresh_all)

    # ============================================================
    # 扫描流程
    # ============================================================

    @Slot(str)
    def _start_scan(self, folder: str) -> None:
        """启动后台扫描线程。"""
        root_path = Path(folder)
        if not root_path.is_dir():
            QMessageBox.warning(self, "错误", f"目录不存在: {folder}")
            return

        self._status_bar.set_status(f"正在扫描: {root_path.name}...")
        self._status_bar.set_progress(0, 0)
        self._status_bar.set_cancellable(True)

        # 取消旧 worker 避免信号冲突
        if self._scan_worker and self._scan_worker.isRunning():
            self._scan_worker.cancel()
            self._scan_worker.wait(5000)

        self._scan_worker = ScanWorker(self._config, root_path)
        self._scan_worker.progress.connect(self._status_bar.set_progress)
        self._scan_worker.unit_found.connect(
            lambda name, cnt: self._status_bar.set_status(f"发现: {name} ({cnt} 个文件)")
        )
        self._scan_worker.finished.connect(self._on_scan_finished)
        self._scan_worker.error_occurred.connect(self._on_scan_error)
        self._scan_worker.cancelled.connect(self._on_scan_cancelled)
        self._scan_worker.start()

    @Slot(object)
    def _on_scan_finished(self, result) -> None:
        """扫描完成：刷新树，立即显示内容，后台启动哈希索引。"""
        self._status_bar.set_status(f"扫描完成: {result.total_files} 个文件")
        self._status_bar.hide_progress()
        self._status_bar.record_scan_time()

        # 刷新文件夹树
        self._tree_view.refresh_model()

        # 如果还有积压的扫描队列，继续下一个
        self._start_next_scan()

        # 续行：无积压时自动选中第一个根目录
        if not self._scan_queue:
            root_idx = self._tree_view.model().index(0, 0)
            if root_idx.isValid():
                self._tree_view.setCurrentIndex(root_idx)

        # 缩略图由 ThumbnailGenerator/网格按需生成，后台不自动启动哈希/人脸索引

    @Slot()
    def _on_scan_cancelled(self) -> None:
        """扫描被取消：收起进度与取消按钮，并丢弃待扫描队列。

        ScanWorker 取消时不 emit finished（避免把不完整的扫描结果写库），
        因此必须由这个专用处理器收尾，否则取消按钮会一直留在状态栏上。
        """
        self._scan_queue = []
        self._status_bar.set_status("扫描已取消")
        self._status_bar.hide_progress()

    def _start_next_scan(self) -> None:
        """从扫描队列中弹出下一个路径并开始扫描。"""
        if not self._scan_queue:
            return
        next_path = self._scan_queue.pop(0)
        self._start_scan(next_path)

    @Slot(int)
    def _on_hash_finished(self, count: int) -> None:
        """哈希索引完成。"""
        self._status_bar.set_status(f"索引完成: {count} 个文件")
        self._status_bar.hide_progress()
        self._tree_view.refresh_model()

    @Slot(str)
    def _on_scan_error(self, msg: str) -> None:
        # 扫描被"路径守卫"拦下（盘符变了）：直接给出修复入口，而不是只报错。
        # 不修就重扫会在库里多出一套同名根+单元，旧记录永远清不掉。
        if "路径可能已变化" in msg or "路径修复" in msg or "RootRemapRequired" in str(msg):
            reply = QMessageBox.question(
                self, "媒体库路径可能已变化",
                f"{msg}\n\n现在打开「修复媒体库路径」吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            self._status_bar.set_status("扫描已中止：需要先修复媒体库路径")
            self._status_bar.hide_progress()
            if reply == QMessageBox.StandardButton.Yes:
                self._on_repair_paths()
            return
        QMessageBox.critical(self, "扫描错误", msg)
        self._status_bar.set_status("扫描失败")
        self._status_bar.hide_progress()

    @Slot()
    def _on_repair_paths(self) -> None:
        """打开媒体库路径修复对话框（盘符变化后的改库入口）。"""
        from app.ui.dialogs.path_repair import PathRepairDialog

        dialog = PathRepairDialog(self._config, self)
        dialog.paths_repaired.connect(self._on_paths_repaired)
        dialog.exec()

    @Slot(object)
    def _on_paths_repaired(self, result) -> None:
        """改库完成后刷新界面（树/网格都基于单元路径）。"""
        logger.info(f"媒体库路径已修复: {result.get('updated')}")
        self._tree_view.refresh_model()
        self._current_unit_id = None
        self._accordion.reset()
        self._grid_view.load_unit(0)
        self._show_grid(False)
        self._right_header.setText("资源单元")
        self._set_unit_subtitle("从左侧选择一个资源单元")
        self._right_footer.setText("0 个项目 | 共 0 B")
        self._status_bar.set_status("媒体库路径已修复，建议重新扫描一次")

    # ============================================================
    # 文件夹树交互
    # ============================================================

    @Slot(int)
    def _on_unit_double_clicked(self, unit_id: int) -> None:
        """双击进入文件夹：手风琴展开 + 加载文件 + 自动选中首文件。"""
        # 从媒体库页进入单元时，保证用户看到的是「单元」页
        self._switch_page(1)
        # 高亮树中的文件夹节点
        self._tree_view.select_unit_silent(unit_id)

        # 手风琴展开（收起同根旧单元 + 折叠其他根）
        if not self._accordion.expand_unit(unit_id):
            return

        # 加载文件和 UI 更新
        self._current_unit_id = unit_id
        self._grid_view.load_unit(unit_id)
        self._show_grid(True)
        self._breadcrumb.show()
        self._tag_bar.reload_tags()

        # 展开树文件子节点
        self._load_tree_files(unit_id)

        # 自动选中第一个文件（仅网格高亮，树保持文件夹高亮）
        if self._grid_model.file_list:
            first_id = self._grid_model.file_list[0]["id"]
            # 50ms 延迟确保 load_unit 后的模型切换完成布局
            QTimer.singleShot(50, lambda fid=first_id: self._grid_view.select_file_by_id(fid))

        # 更新头/脚信息
        self._update_unit_header_footer(unit_id)

    def _update_unit_header_footer(self, unit_id: int) -> None:
        """更新右侧头/脚信息：单元名称、文件数、总大小。"""
        try:
            with DatabaseManager.session() as session:
                unit = q.get_unit_by_id(session, unit_id)
                if unit:
                    self._right_header.setText(unit.name)
                    self._set_unit_subtitle(
                        f"{unit.file_count} 个项目 · {format_size(unit.total_size)}")
                    self._right_footer.setText(
                        f"{unit.file_count} 个项目 | 共 {format_size(unit.total_size)}"
                    )
        except Exception as e:
            logger.error(f"加载单元详情失败: {e}")


    # ============================================================
    # 双向联动：网格 ↔ 树同步
    # ============================================================

    def _load_tree_files(self, unit_id: int) -> list[dict]:
        """加载单元文件到树节点（含标签+日期）。返回 file_dicts。"""
        try:
            with DatabaseManager.session() as session:
                files = q.get_files_by_unit(session, unit_id)
                # 树只展示前 200 个，标签与磁盘 stat 也只处理这 200 个：
                # 大单元（几千个文件）逐个 stat 会卡住 UI 线程。
                tree_ids = [f.id for f in files[:200]]
                all_mapped = q.get_all_mapped_files(session, file_ids=tree_ids)
                file_dicts = []
                for idx, f in enumerate(files):
                    tags_list = all_mapped.get(f.id, [])
                    tags_str = ", ".join(t["name"] for t in tags_list) if tags_list else ""
                    file_date = ""
                    if idx < 200:
                        try:
                            # 用修改时间而非创建时间：跨盘移动后 ctime 同样会失真
                            ts = Path(f.path).stat().st_mtime
                            file_date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
                        except OSError:
                            file_date = ""
                    file_dicts.append({
                        "id": f.id, "filename": f.filename,
                        "path": f.path, "size_bytes": f.size_bytes,
                        "created_at": file_date,
                        "tags_str": tags_str,
                    })
        except Exception as e:
            logger.error(f"加载树文件节点失败: {e}")
            return []

        tree_model = self._tree_view.model()
        # 先折叠旧数据再展开（刷新文件节点）
        # 禁用动画防止展开期间 scrollTo 定位错误
        self._tree_view.setAnimated(False)
        tree_model.collapse_unit(unit_id)
        tree_model.expand_unit(unit_id, file_dicts)
        # 找到单元节点并展开
        for root_row, root in enumerate(tree_model.get_roots()):
            root_idx = tree_model.index(root_row, 0)
            for child_row, child in enumerate(root.children):
                if child.node_id == unit_id and child.node_type == "unit" and child.node_subtype != "file":
                    unit_idx = tree_model.index(child_row, 0, root_idx)
                    self._tree_view.expand(unit_idx)
                    # 展开后将单元节点滚动到视口顶部，防止被大量文件子节点顶出视口
                    self._tree_view.scrollTo(unit_idx, QAbstractItemView.ScrollHint.PositionAtTop)
                    break
        self._tree_view.setAnimated(True)
        return file_dicts

    @Slot(int)
    def _on_file_selected_in_grid(self, file_id: int) -> None:
        """右侧网格点击文件 → 左侧树同步高亮。树未展开则自动加载后选中。"""
        if self._tree_view.select_tree_node_by_file_id(file_id):
            return
        if self._current_unit_id is not None:
            self._load_tree_files(self._current_unit_id)
            self._tree_view.select_tree_node_by_file_id(file_id)

    @Slot()
    def _on_reload_current_unit(self) -> None:
        """重新加载当前单元（删除文件后刷新网格+树），保持滚动位置。"""
        uid = self._current_unit_id
        if uid is None:
            return
        self._grid_view.load_unit(uid, restore_scroll=True)
        self._show_grid(True)
        self._load_tree_files(uid)

    # ============================================================
    # 面包屑导航
    # ============================================================

    def _on_breadcrumb_back(self) -> None:
        """点击面包屑 → 返回当前单元所属媒体库的文件夹卡片。"""
        if not self._breadcrumb.isVisible():
            return
        self._breadcrumb.hide()

        # 收起当前展开的单元
        unit_id = self._current_unit_id
        root_id = self._accordion.current_root_id
        if unit_id:
            # 折叠前先清除选择，避免子节点移除后选择指向无效索引
            sel = self._tree_view.selectionModel()
            if sel:
                sel.clearSelection()
        self._accordion.collapse_current()
        self._current_unit_id = None

        # 通过 root_id 直接定位目标根（避免遍历 + fallback 到第一个根）
        model = self._tree_view.model()
        target_root_idx = None
        target_unit_ids = None
        roots = model.get_roots()
        for row in range(model.rowCount()):
            root_idx = model.index(row, 0)
            root = roots[row]
            if root and root.node_id == root_id:
                target_root_idx = root_idx
                target_unit_ids = model.get_selected_units(root_idx)
                break

        # 回退：通过 unit_id 遍历查找
        if target_root_idx is None and unit_id:
            for row in range(model.rowCount()):
                root_idx = model.index(row, 0)
                unit_ids = model.get_selected_units(root_idx)
                if unit_id in unit_ids:
                    target_root_idx = root_idx
                    target_unit_ids = unit_ids
                    break

        if target_root_idx is not None and target_root_idx.isValid():
            # 仅展开目标根（保持手风琴一致性，不展开其他根）
            self._tree_view.expand(target_root_idx)
            sel = self._tree_view.selectionModel()
            if sel:
                sel.blockSignals(True)
            try:
                self._tree_view.setCurrentIndex(target_root_idx)
            finally:
                if sel:
                    sel.blockSignals(False)
            if target_unit_ids:
                self._show_folder_cards(target_unit_ids, reset_scroll=False)

    @Slot(list)
    def _on_unit_selected(self, unit_ids: list[int]) -> None:
        """根/收藏节点单击 → 显示文件夹卡片。"""
        if not unit_ids:
            return

        self._breadcrumb.hide()

        # 收起当前展开的单元
        self._accordion.collapse_current()
        self._current_unit_id = None

        # 折叠其他根节点，只展开当前选中的根
        model = self._tree_view.model()
        target_set = set(unit_ids)
        roots = model.get_roots()
        for row in range(model.rowCount()):
            root_idx = model.index(row, 0)
            root = roots[row]
            root_unit_ids = set(model.get_selected_units(root_idx))
            if root_unit_ids == target_set or root_unit_ids.issuperset(target_set):
                self._tree_view.expand(root_idx)
                if root:
                    self._accordion.expand_root_only(root.node_id)
            else:
                self._tree_view.collapse(root_idx)

        self._show_folder_cards(unit_ids)

    @Slot(int, list)
    def _on_merge_units(self, parent_id: int, child_ids: list[int]) -> None:
        """合并资源单元（实现见 app/services/unit_service，GUI 与 API 共用）。"""
        from app.services import unit_service
        result = unit_service.merge_units(parent_id, child_ids, config=self._config)
        if not result.ok:
            QMessageBox.critical(self, "合并失败", result.message)
            return
        self._tree_view.refresh_model()
        self._status_bar.set_status(result.message)

    @Slot(int)
    def _on_split_unit(self, unit_id: int) -> None:
        """拆分资源单元（实现见 unit_service）。"""
        from app.services import unit_service
        result = unit_service.split_unit(unit_id, config=self._config)
        if not result.ok:
            QMessageBox.critical(self, "拆分失败", result.message)
            return
        self._tree_view.refresh_model()
        self._status_bar.set_status(result.message)

    @Slot(str)
    def _on_mark_unit(self, folder_path: str) -> None:
        """标记为资源单元（实现见 unit_service）。"""
        from app.services import unit_service
        result = unit_service.mark_manual_unit(folder_path, config=self._config)
        if not result.ok:
            QMessageBox.critical(self, "标记失败", result.message)
            return
        self._tree_view.refresh_model()
        self._status_bar.set_status(result.message)

    @Slot(int)
    def _on_unmark_unit(self, unit_id: int) -> None:
        """取消标记（实现见 unit_service）。"""
        from app.services import unit_service
        result = unit_service.unmark_manual_unit(unit_id, config=self._config)
        if not result.ok:
            QMessageBox.critical(self, "取消标记失败", result.message)
            return
        self._tree_view.refresh_model()
        self._status_bar.set_status(result.message)

    @Slot(int)
    def _on_star_unit(self, unit_id: int) -> None:
        """添加到收藏。"""
        try:
            with DatabaseManager.session() as session:
                unit = q.get_unit_by_id(session, unit_id)
                name = unit.name if unit else str(unit_id)
                q.set_unit_starred(session, unit_id, True)
            self._tree_view.refresh_model()
            self._status_bar.set_status(f"已收藏: {name}")
        except Exception as e:
            QMessageBox.critical(self, "收藏失败", str(e))

    @Slot(int)
    def _on_unstar_unit(self, unit_id: int) -> None:
        """取消收藏。"""
        try:
            with DatabaseManager.session() as session:
                unit = q.get_unit_by_id(session, unit_id)
                name = unit.name if unit else str(unit_id)
                q.set_unit_starred(session, unit_id, False)
            self._tree_view.refresh_model()
            self._status_bar.set_status(f"已取消收藏: {name}")
        except Exception as e:
            QMessageBox.critical(self, "取消收藏失败", str(e))

    @Slot(int)
    def _on_rename_unit(self, unit_id: int) -> None:
        """重命名资源单元。"""
        try:
            with DatabaseManager.session() as session:
                unit = q.get_unit_by_id(session, unit_id)
                if not unit:
                    return
                old_name = unit.name
        except Exception as e:
            logger.error(f"获取单元信息失败: {e}")
            return

        new_name, ok = QInputDialog.getText(
            self, "重命名", "新名称:", text=old_name,
        )
        if not ok or not new_name.strip() or new_name.strip() == old_name:
            return

        try:
            with DatabaseManager.session() as session:
                q.rename_unit(session, unit_id, new_name.strip())
            self._tree_view.refresh_model()
            self._status_bar.set_status(f"已重命名: {old_name} → {new_name.strip()}")
        except Exception as e:
            QMessageBox.critical(self, "重命名失败", str(e))

    @Slot(str)
    def _on_copy_path(self, path: str) -> None:
        """复制文件夹路径到剪贴板。"""
        clipboard = QApplication.clipboard()
        clipboard.setText(path)
        self._status_bar.set_status(f"已复制路径: {path}")

    @Slot(int)
    def _on_exclude_unit(self, unit_id: int) -> None:
        """排除资源单元（实现见 unit_service；起因记 user，扫描不会抹掉）。"""
        from app.services import unit_service
        result = unit_service.exclude_unit(unit_id, config=self._config)
        if not result.ok:
            logger.error(f"排除失败: {result.message}")
            QMessageBox.critical(self, "排除失败", result.message)
            return
        self._grid_view.clear()
        self._show_grid(False)
        self._breadcrumb.hide()
        self._current_unit_id = None
        self._accordion.reset()
        self._tree_view.refresh_model()
        root_idx = self._tree_view.model().index(0, 0)
        if root_idx.isValid():
            self._tree_view.setCurrentIndex(root_idx)
        self._status_bar.set_status(result.message)

    @Slot(int)
    def _on_set_cover(self, unit_id: int) -> None:
        """为资源单元设置封面图片。"""
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, "选择封面图片", "",
            "媒体文件 (*.jpg *.jpeg *.png *.bmp *.webp *.mp4 *.mkv *.avi *.mov);;所有文件 (*)",
        )
        if not path:
            return
        self._apply_cover(unit_id, path)

    @Slot(str)
    def _on_set_cover_from_file(self, file_path: str) -> None:
        """从网格右键直接将某图片设为当前单元的封面。"""
        if self._current_unit_id is None:
            return
        self._apply_cover(self._current_unit_id, file_path)

    def _apply_cover(self, unit_id: int, cover_path: str) -> None:
        """通用：将指定路径设为单元的封面（实现见 unit_service）。"""
        from app.services import unit_service
        result = unit_service.set_cover(unit_id, cover_path, config=self._config)
        if not result.ok:
            QMessageBox.critical(self, "设置封面失败", result.message)
            return
        self._tree_view.refresh_model()
        self._status_bar.set_status(result.message)

    @Slot(int)
    def _on_clear_cover(self, unit_id: int) -> None:
        """清除资源单元的手动封面（实现见 unit_service）。"""
        from app.services import unit_service
        result = unit_service.clear_cover(unit_id, config=self._config)
        if not result.ok:
            QMessageBox.critical(self, "清除封面失败", result.message)
            return
        self._tree_view.refresh_model()
        self._status_bar.set_status(result.message)

    @Slot(int)
    def _on_remove_root(self, root_id: int) -> None:
        """删除媒体库根目录及其所有数据。"""
        reply = QMessageBox.warning(
            self, "确认删除",
            "此操作将删除该媒体库根目录下的所有资源单元和文件记录。\n\n确定继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            from app.services.dedup_gate import is_dedup_busy
            if is_dedup_busy():
                QMessageBox.warning(self, "暂时无法删除", "扫描/查重/改库正在进行，请稍后再试。")
                return
            from app.services.library_service import LibraryError, remove_root_records
            try:
                remove_root_records(root_id)
            except LibraryError as exc:
                QMessageBox.warning(self, "删除失败", exc.detail)
                return
            self._grid_view.clear()
            self._show_grid(False)
            self._current_unit_id = None
            self._accordion.reset()
            self._tree_view.refresh_model()
            self._right_header.setText("资源单元")
            self._set_unit_subtitle("从左侧选择一个资源单元")
            self._right_footer.setText("0 个项目 | 共 0 B")
            self._status_bar.set_status("媒体库已删除")
        except Exception as e:
            QMessageBox.critical(self, "删除失败", str(e))

    # ============================================================
    # 查重流程
    # ============================================================

    def _start_dedup_after_hash(self, unit_ids: list[int]) -> None:
        """哈希索引入口完成后的回调：启动真实查重。"""
        reply = QMessageBox.question(
            self, "确认查重",
            f"哈希索引完成。将对 {len(unit_ids)} 个资源单元执行全量比对。\n"
            f"策略：MD5 → 视频帧 → pHash → dHash\n\n"
            f"确定继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self._status_bar.set_status("查重已取消")
            self._status_bar.hide_progress()
            return

        self._status_bar.set_status("正在查重...")
        self._status_bar.set_progress(0, 0)
        self._status_bar.set_cancellable(True)

        self._dedup_worker = DedupWorker(self._config, unit_ids)
        self._dedup_worker.progress.connect(self._status_bar.set_progress)
        self._dedup_worker.duplicate_found.connect(self._on_duplicate_found)
        self._dedup_worker.finished.connect(self._on_dedup_finished)
        self._dedup_worker.error_occurred.connect(self._on_dedup_error)
        self._dedup_worker.start()

    @Slot()
    def _on_start_dedup(self) -> None:
        """一键查重：先自动计算未索引文件的哈希+人脸，完成后自动进入查重。"""
        try:
            with DatabaseManager.session() as session:
                units = q.get_all_active_units(session)
                unit_ids = [u.id for u in units]
                # 检查未索引文件数量
                unindexed_total = q.get_unindexed_file_count(session)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"无法获取资源单元: {e}")
            return

        if len(unit_ids) < 2:
            QMessageBox.information(self, "提示", "至少需要 2 个资源单元才能执行查重，请先扫描媒体库。")
            return

        # 有未索引文件 → 自动运行哈希索引，完成后自动衔接查重
        if unindexed_total > 0:
            reply = QMessageBox.question(
                self, "需要先计算哈希索引",
                f"还有 {unindexed_total} 个文件未计算哈希值。\n\n"
                f"将先自动计算哈希索引，完成后自动进入查重。\n"
                f"策略：MD5 → 视频帧 → pHash → dHash\n\n"
                f"确定继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

            self._status_bar.set_status(f"正在计算哈希索引（{unindexed_total} 个文件）...")
            self._status_bar.set_progress(0, 0)
            self._status_bar.set_cancellable(True)

            self._hash_worker = HashWorker(self._config)
            self._hash_worker.progress.connect(self._status_bar.set_progress)
            self._hash_worker.finished.connect(
                lambda count: self._start_dedup_after_hash(unit_ids)
            )
            self._hash_worker.error_occurred.connect(
                lambda e: self._status_bar.set_status(f"哈希错误: {e}")
            )
            self._hash_worker.start()
            return

        # 全部已索引 → 直接查重
        self._start_dedup_after_hash(unit_ids)

    @Slot(object)
    def _on_duplicate_found(self, dup) -> None:
        """发现重复单元时弹出系统通知。"""
        self.show_notification(
            "发现重复单元",
            f"{dup.unit_a_name} ⟷ {dup.unit_b_name}\n"
            f"相似度: {dup.jaccard_similarity * 100:.1f}%"
        )

    @Slot(object)
    def _on_dedup_finished(self, session) -> None:
        """查重完成。"""
        dup_count = len(session.duplicates_found)
        related_count = len(getattr(session, "related_found", ()) or ())
        face_only_count = len(getattr(session, "face_only_found", ()) or ())
        status = f"查重完成: {session.total_units_compared} 个单元, 发现 {dup_count} 组重复"
        if related_count:
            status += f", {related_count} 对疑似相关"
        if face_only_count:
            status += f", {face_only_count} 对同演员线索"
        self._status_bar.set_status(status)
        self._status_bar.hide_progress()
        self._refresh_dedup_stats()

        if dup_count > 0:
            # 打开本轮全部重复结果的列表（与 Web 端「查重结果 → 详情处置」一致）
            from app.ui.dialogs.dedup_results import DedupResultsDialog
            dialog = DedupResultsDialog(
                session.duplicates_found, self._config, self
            )
            dialog.action_requested.connect(self._resolve_dedup_pair)
            dialog.exec()
            if related_count:
                QMessageBox.information(
                    self, "另有疑似相关",
                    f"另外发现 {related_count} 对疑似相关单元"
                    f"（同演员 / 同场景 / 部分文件重叠）。\n\n"
                    f"它们不是重复，不需要删除，已汇总到「消息中心」供你查看。"
                )
        elif related_count:
            # 只提醒，不推处置：用户明确表示"可以不删，但要知道"
            QMessageBox.information(
                self, "查重完成",
                f"未发现重复的资源单元。\n\n"
                f"但有 {related_count} 对疑似相关（同演员 / 同场景 / 部分文件重叠），"
                f"已汇总到「消息中心」——仅作了解，不建议删除。"
            )
        else:
            QMessageBox.information(self, "查重完成", "未发现重复的资源单元。")

    @Slot(str)
    def _on_dedup_error(self, msg: str) -> None:
        """查重失败：报错并收起进度与取消按钮。"""
        self._status_bar.set_status(f"查重错误: {msg}")
        self._status_bar.hide_progress()

    def _resolve_dedup_pair(self, unit_a_id: int, unit_b_id: int, resolution: str) -> None:
        """按单元对处置查重结果（keep_a/keep_b/whitelist/ignore）。"""
        try:
            with DatabaseManager.session() as session:
                dr_id = q.resolve_dedup_pair(session, unit_a_id, unit_b_id, resolution)
            if dr_id is None:
                logger.warning(
                    f"未找到单元对 ({unit_a_id}, {unit_b_id}) 的查重记录，处置 {resolution} 已跳过"
                )
                self._status_bar.set_status("未找到对应的查重记录")
                return
            self._status_bar.set_status(f"已处理: {resolution}")
        except Exception as e:
            logger.error(f"处理查重结果失败: {e}")

    # ============================================================
    # 哈希索引（手动触发）
    # ============================================================

    @Slot()
    def _on_start_index(self) -> None:
        """手动启动哈希与索引计算（扫描后不会自动执行）。"""
        self._cancel_all_workers()
        self._status_bar.set_status("正在后台计算文件哈希与人脸索引...")
        self._status_bar.set_progress(0, 0)
        self._status_bar.set_cancellable(True)

        self._hash_worker = HashWorker(self._config)
        self._hash_worker.progress.connect(self._status_bar.set_progress)
        self._hash_worker.finished.connect(self._on_hash_finished)
        self._hash_worker.error_occurred.connect(
            lambda e: self._status_bar.set_status(f"哈希错误: {e}")
        )
        self._hash_worker.start()

    # ============================================================
    # 快速预览
    # ============================================================

    @Slot(int, str, str)
    def _on_show_preview(self, file_id: int, file_path: str, media_type: str) -> None:
        """打开 Quick Look 预览对话框。"""
        from app.ui.dialogs.preview_dialog import QuickLookPreviewDialog
        from app.utils.file_helpers import format_size

        # 从当前网格模型收集文件列表
        model = self._grid_view.model()
        file_list = []
        current_index = -1
        for row in range(model.rowCount()):
            idx = model.index(row, 0)
            fid = model.data(idx, Qt.ItemDataRole.UserRole + 1)
            fp = model.data(idx, Qt.ItemDataRole.UserRole)
            mt = model.data(idx, Qt.ItemDataRole.UserRole + 2)
            fn = model.data(idx, Qt.ItemDataRole.DisplayRole)
            fs = model.data(idx, Qt.ItemDataRole.UserRole + 3)
            if fp and mt:
                item = {
                    "path": fp, "filename": fn, "media_type": mt,
                    "file_id": fid, "size_formatted": fs,
                }
                if fid == file_id:
                    current_index = len(file_list)
                file_list.append(item)

        if not file_list:
            return
        if current_index < 0:
            current_index = 0

        dlg = QuickLookPreviewDialog(
            file_list, current_index,
            seek_percent=self._config.preview_seek_percent,
            parent=self,
        )
        screen = self.screen().availableGeometry()
        dlg.resize(int(screen.width() * 0.75), int(screen.height() * 0.75))
        dlg.move(screen.center() - dlg.rect().center())
        dlg.exec()

    # ============================================================
    # 对话框
    # ============================================================

    @Slot()
    def _on_open_messages(self) -> None:
        from app.ui.dialogs.message_center import MessageCenterDialog
        dlg = MessageCenterDialog(self)
        dlg.messages_updated.connect(self._update_message_badge)
        dlg.exec()

    @Slot()
    def _on_manage_excluded(self) -> None:
        from app.ui.dialogs.excluded_folders import ExcludedFoldersDialog
        dlg = ExcludedFoldersDialog(self)
        dlg.excluded_changed.connect(self._tree_view.refresh_model)
        dlg.exec()

    @Slot()
    def _on_heic_convert(self) -> None:
        """打开 HEIC 检查与转换对话框（默认检查全部媒体库）。"""
        from app.ui.dialogs.heic_batch_convert import HeicBatchConvertDialog
        dlg = HeicBatchConvertDialog(self._config, self)
        dlg.exec()
        # 转换已就地改写 DB 记录（file_id 不变），但仍刷新视图让缩略图/大小更新
        self._refresh_after_heic_convert()

    @Slot(str)
    def _on_unit_heic_convert(self, folder_path: str) -> None:
        """右键菜单触发：只检查指定目录下的 HEIC 文件。"""
        from app.ui.dialogs.heic_batch_convert import HeicBatchConvertDialog
        dlg = HeicBatchConvertDialog(self._config, self, folder=folder_path)
        dlg.exec()
        self._refresh_after_heic_convert()

    def _refresh_after_heic_convert(self) -> None:
        """转换后刷新树与当前单元（文件已被替换为 JPG，不用全库扫描）。"""
        try:
            self._tree_view.refresh_model()
        except Exception as e:
            logger.debug(f"刷新目录树失败: {e}")
        if self._current_unit_id is not None:
            self._on_reload_current_unit()
        else:
            self._on_refresh_all()

    @Slot()
    def _on_manage_tags(self) -> None:
        """打开标签管理对话框。"""
        from app.ui.dialogs.tag_manager import TagManageDialog
        dlg = TagManageDialog(self)
        dlg.exec()
        self._tag_bar.reload_tags()

    @Slot(int)
    def _on_delete_unit(self, unit_id: int) -> None:
        """删除资源单元（移至回收站 + 删 DB）。"""
        try:
            with DatabaseManager.session() as session:
                unit = q.get_unit_by_id(session, unit_id)
                if unit is None:
                    QMessageBox.warning(self, "删除失败", "资源单元不存在")
                    return
                unit_path = unit.path
                file_count = q.get_unit_file_count(session, unit_id)
        except Exception as e:
            QMessageBox.critical(self, "删除失败", f"查询单元信息失败: {e}")
            return

        # 确认对话框
        msg = f"确定要将文件夹「{Path(unit_path).name}」移至回收站？"
        if file_count > 0:
            msg += f"\n\n该文件夹包含 {file_count} 个文件。"
        reply = QMessageBox.question(
            self, "确认删除", msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # 删除语义统一走 unit_service（判卷 / 三模式 / 清缩略图 / 删库）
        try:
            from app.services import unit_service
            result = unit_service.delete_unit(unit_id, config=self._config)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "删除失败", f"删除时发生异常: {e}")
            return
        if not result.ok:
            QMessageBox.warning(self, "删除失败", result.message or "删除失败")
            return

        self._tree_view.refresh_model()
        self._grid_view.clear()
        self._show_grid(False)
        self._current_unit_id = None
        self._tag_bar.clear_selection()
        self._tag_bar.hide()

    def _on_open_settings(self) -> None:
        from app.ui.dialogs.settings import SettingsDialog
        dlg = SettingsDialog(self._config, self)
        dlg.settings_saved.connect(self._on_settings_saved)
        # 迁移成功必须立刻落盘（用户往往只点迁移结果提示框的确定就重启程序）
        dlg.data_root_migrated.connect(self._on_settings_saved)
        dlg.exec()

    @Slot()
    def _on_open_smb(self) -> None:
        """打开 SMB 共享管理对话框。"""
        from app.ui.dialogs.smb_share import SMBDialog
        dlg = SMBDialog(self._config, self)
        dlg.exec()

    @Slot()
    def _on_rescan_faces(self) -> None:
        """重扫视频人脸（定间隔多帧）—— 让"同演员"线索基于全片而不是中间一帧。

        只处理视频：图片的人脸检测本来就是全图检测。范围可选：
        候选（上一轮出现过人脸线索的视频，快）或全部过期视频（慢但覆盖全）。
        """
        from app.utils.constants import FACE_SCAN_VERSION
        from app.db.engine import DatabaseManager
        from app.db import queries as q

        try:
            with DatabaseManager.session() as session:
                pending = q.count_videos_needing_face_scan(session, FACE_SCAN_VERSION)
                candidates = q.count_candidate_videos_for_face_rescan(
                    session, FACE_SCAN_VERSION)
        except Exception as e:
            QMessageBox.warning(self, "重扫视频人脸", f"统计待扫视频失败：{e}")
            return

        if pending == 0:
            QMessageBox.information(
                self, "重扫视频人脸",
                "所有视频都已按最新的多帧策略扫描过，无需重扫。")
            return

        # 单帧约 82ms（长边 1280），这里按 10 帧/视频粗略估算
        est_min = max(1, round(pending * 10 * 0.082 / 60))
        box = QMessageBox(self)
        box.setWindowTitle("重扫视频人脸")
        box.setText(
            f"待重扫视频：{pending} 个（其中出现过人脸线索的候选 {candidates} 个）\n\n"
            f"新策略：定间隔、均匀铺满全片、每个视频最多 "
            f"{self._config.face_video_max_frames} 帧。\n"
            f"旧数据只取了中间一帧，正脸不在中点就整片漏检、且结果不可复现。\n\n"
            f"预计耗时：候选约 {max(1, round(candidates * 10 * 0.082 / 60))} 分钟，"
            f"全部约 {est_min} 分钟。"
        )
        cand_btn = box.addButton("仅精查候选", QMessageBox.ButtonRole.AcceptRole)
        all_btn = box.addButton("全部重扫", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is cand_btn:
            scope = "candidates"
        elif clicked is all_btn:
            scope = "all"
        else:
            return

        self._cancel_all_workers()
        self._status_bar.set_status("正在重扫视频人脸...")
        self._status_bar.set_progress(0, 0)
        self._status_bar.set_cancellable(True)

        self._hash_worker = HashWorker(self._config, face_scan_scope=scope)
        self._hash_worker.progress.connect(self._status_bar.set_progress)
        self._hash_worker.finished.connect(
            lambda n: self._on_face_rescan_finished(n, scope))
        self._hash_worker.error_occurred.connect(
            lambda e: self._status_bar.set_status(f"人脸重扫错误: {e}")
        )
        self._hash_worker.start()

    @Slot(int, str)
    def _on_face_rescan_finished(self, scanned: int, scope: str) -> None:
        """人脸重扫完成：提示需要重新查重才会更新结论。"""
        label = "候选视频" if scope == "candidates" else "全部视频"
        self._status_bar.set_status(f"人脸重扫完成: {scanned} 个{label}")
        self._status_bar.hide_progress()
        QMessageBox.information(
            self, "重扫视频人脸",
            f"已按多帧策略重扫 {scanned} 个{label}。\n\n"
            "请重新执行一次「查重」以更新同演员线索（旧结论仍基于旧向量）。"
        )

    @Slot()
    def _on_reset_db(self) -> None:
        """重置数据库：确认后删除所有数据并重建。"""
        reply = QMessageBox.warning(
            self, "确认重置数据库",
            "此操作将删除所有扫描数据、查重结果和消息记录。\n\n"
            "重置后需要重新添加媒体库并扫描。\n\n"
            "确定继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            from app.db.migrations import reset_db
            # 先停止后台 worker
            if self._scan_worker and self._scan_worker.isRunning():
                self._scan_worker.cancel()
                self._scan_worker.wait(3000)
            if self._hash_worker and self._hash_worker.isRunning():
                self._hash_worker.cancel()
                self._hash_worker.wait(3000)

            reset_db(self._config.db_path)
            # 缩略图缓存随库一起作废：重置后 file_id 从 1 重新分配，旧缓存既不会
            # 再被命中（读取端会校验归属），也没有别的回收时机 → 直接清空回收磁盘
            try:
                from app.services.cleanup_service import CleanupService
                cleaned = CleanupService.clear_thumbnail_cache(
                    self._config.thumbnail_cache_dir)
                if cleaned:
                    logger.info(f"重置数据库：已清空缩略图缓存 {cleaned} 个文件")
            except Exception as e:
                logger.warning(f"清空缩略图缓存失败: {e}")
            self._current_unit_id = None
            self._accordion.reset()
            self._tree_view.refresh_model()
            self._grid_view.load_unit(0)  # 清空网格
            self._show_grid(False)
            self._right_header.setText("资源单元")
            self._set_unit_subtitle("从左侧选择一个资源单元")
            self._right_footer.setText("0 个项目 | 共 0 B")
            self._status_bar.set_status("数据库已重置，请重新添加媒体库并扫描")
            QMessageBox.information(self, "完成", "数据库已重置。\n请重新添加媒体库根目录并执行扫描。")
        except Exception as e:
            QMessageBox.critical(self, "重置失败", f"数据库重置失败:\n{e}")
            logger.error(f"重置数据库失败: {e}")

    def _propagate_config(self, new_config: AppConfig) -> None:
        """将新配置热同步到树模型与缩略图网格视图。"""
        if hasattr(self, "_tree_model") and self._tree_model is not None:
            self._tree_model._config = new_config
        if hasattr(self, "_grid_view") and self._grid_view is not None:
            self._grid_view.apply_config(new_config)

    @Slot(object)
    def apply_external_config(self, new_config: AppConfig) -> None:
        """Web/API 侧改了配置（数据根、缓存目录、PIN）后同步到 GUI。

        只刷新运行态，不再写 config.json —— 配置已由 API 侧落盘，
        桌面端再写一次会在"共享配置"场景下产生竞争。
        """
        old_pin = self._config.web_pin
        self._config = new_config
        self._propagate_config(new_config)
        self._apply_thumbnail_cache_dir(new_config)
        if new_config.web_pin != old_pin:
            from app.api.server import _revoke_all_auth_tokens
            _revoke_all_auth_tokens()
        try:
            self._tree_view.refresh_model()
        except Exception as e:  # noqa: BLE001 — 界面刷新失败不应影响 API
            logger.warning(f"外部配置同步后刷新树失败: {e}")
        self._status_bar.set_status("设置已从 Web 端同步")

    def _apply_thumbnail_cache_dir(self, cfg: AppConfig) -> None:
        """把缩略图缓存目录注入清理服务（模块级全局变量，必须显式同步）。"""
        try:
            from app.services.cleanup_service import configure_thumbnail_cache_dir
            configure_thumbnail_cache_dir(cfg.thumbnail_cache_dir)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"缩略图缓存目录注入失败: {e}")

    @Slot(object)
    def _on_settings_saved(self, new_config: AppConfig) -> None:
        pin_changed = new_config.web_pin != self._config.web_pin
        # 数据位置/库换了：引擎已由切换方切好，这里要把界面从新库重新读一遍，
        # 否则树和网格还挂着旧库的单元 id（点开就是 404）。
        old_db = self._config.db_path
        old_thumb_sig = (
            self._config.thumbnail_max_size,
            self._config.thumbnail_quality,
            self._config.thumbnail_format,
            str(self._config.thumbnail_cache_dir),
        )
        self._config = new_config
        self._propagate_config(new_config)
        # 持久化配置到磁盘（否则退出后密码等设置丢失）
        try:
            from app.utils import paths as app_paths
            error = app_paths.save_config_preserving_profile(new_config)
            if error:
                logger.warning(f"配置保存到文件失败: {error}")
        except Exception as e:
            logger.warning(f"配置保存到文件失败: {e}")
        # 同步更新 API 服务器的配置（否则 PIN 等设置不生效）
        from app.api.server import _app, _revoke_all_auth_tokens
        if _app is not None:
            _app.state.config = new_config
        # 缩略图缓存目录可能被改到别的盘：清理服务用的是模块级全局变量，
        # 不重新注入的话"删文件/失效缓存"仍会打向旧目录（留下孤儿缓存）。
        self._apply_thumbnail_cache_dir(new_config)
        # 改密后旧令牌必须立即失效（API.md 承诺；否则旧会话在 PIN 变更后仍可访问）
        if pin_changed:
            _revoke_all_auth_tokens()
            logger.info("Web 访问密码已变更，全部 API 令牌已吊销")
        # 刷新状态栏 IP 显示（端口可能已变更）
        from app.ui.widgets.status_bar import _get_local_ip
        ip = _get_local_ip()
        self._status_bar._ip_label.setText(f"📋 {ip}:{new_config.api_port}")
        self._status_bar.set_api_status(self._config.api_enabled)
        if str(old_db) != str(new_config.db_path):
            self._tree_view.refresh_model()
            self._current_unit_id = None
            self._accordion.reset()
            self._grid_view.load_unit(0)
            self._show_grid(False)
            self._right_header.setText("资源单元")
            self._set_unit_subtitle("从左侧选择一个资源单元")
            self._right_footer.setText("0 个项目 | 共 0 B")
            self._refresh_dedup_stats()
            logger.info(f"数据位置已切换，界面已重新加载: {new_config.db_path}")
            self._status_bar.set_status("数据位置已切换")
        else:
            new_thumb_sig = (
                new_config.thumbnail_max_size,
                new_config.thumbnail_quality,
                new_config.thumbnail_format,
                str(new_config.thumbnail_cache_dir),
            )
            if new_thumb_sig != old_thumb_sig and self._current_unit_id is not None:
                self._on_reload_current_unit()
            self._status_bar.set_status("设置已保存")

    def _update_message_badge(self) -> None:
        from app.services.message_center import MessageCenter
        count = MessageCenter.get_unread_count()
        self._msg_btn.setText(f"消息 {count}" if count > 0 else "消息")

    # ============================================================
    # 搜索与筛选
    # ============================================================

    def _show_folder_cards(self, unit_ids: list[int], reset_scroll: bool = True) -> None:
        """显示文件夹卡片：将指定 unit_ids 的文件夹显示为缩略图卡片。"""
        try:
            with DatabaseManager.session() as session:
                units_by_id = {u.id: u for u in q.get_units_by_ids(session, unit_ids)}
                cover_map = q.get_unit_cover_files(session, list(units_by_id.keys()))
                cover_fids = [fid for fid, _ in cover_map.values()]
                face_ms_map = q.get_best_face_frame_ms_map(session, cover_fids) if cover_fids else {}

                unit_data = []
                total_files = 0
                total_size = 0
                for uid in unit_ids:
                    u = units_by_id.get(uid)
                    if not u:
                        continue
                    # 封面选取：手动 cover_path > 有人脸优先 > 首个文件
                    preview_file_id = None
                    preview_path = ""
                    covered = cover_map.get(uid)
                    if u.cover_path and (covered is None or covered[1] != u.cover_path):
                        preview_path = u.cover_path
                    elif covered is not None:
                        preview_file_id, preview_path = covered
                    unit_data.append({
                        "unit_id": u.id,
                        "name": u.name,
                        "path": u.path,
                        "cover_path": u.cover_path or "",
                        "file_count": u.file_count or 0,
                        "total_size": u.total_size or 0,
                        "preview_path": preview_path,
                        "preview_file_id": preview_file_id,
                        "preview_preferred_ms": (
                            face_ms_map.get(preview_file_id) if preview_file_id else None
                        ),
                        "created_at": u.created_at.isoformat() if u.created_at else None,
                        "content_modified_at": (
                            u.content_modified_at.isoformat()
                            if u.content_modified_at else None
                        ),
                    })
                    total_files += u.file_count or 0
                    total_size += u.total_size or 0
            if unit_data:
                self._grid_view.load_folder_cards(unit_data, self._config, reset_scroll=reset_scroll)
                self._show_grid(True)
                self._right_header.setText(f"文件夹 ({len(unit_data)} 个片段)")
                self._set_unit_subtitle(f"{total_files} 个项目 · {format_size(total_size)}")
                self._right_footer.setText(
                    f"{total_files} 个项目 | 共 {format_size(total_size)}"
                )
                self._tag_bar.clear_selection()
                self._tag_bar.hide()
        except Exception as e:
            logger.error(f"加载文件夹卡片失败: {e}")

    @Slot(str)
    def _on_search(self, text: str) -> None:
        self._filter_timer.start()

    @Slot(int)
    def _on_filter_changed(self, index: int) -> None:
        self._apply_current_filter()

    @Slot(list)
    def _on_tag_filter_changed(self, tag_ids: list[int]) -> None:
        """按标签筛选文件。"""
        self._grid_model.set_tag_filter(tag_ids)

    def _on_sort(self, field: str) -> None:
        """切换排序。再次点击同字段切换升降序。"""
        current = self._grid_view.model()
        if isinstance(current, FolderCardModel):
            # 文件夹卡片模式
            if current._data:
                asc = True
                if self._last_sort_field == field:
                    asc = not self._last_sort_asc
                current.set_sort(field, asc)
                self._last_sort_field = field
                self._last_sort_asc = asc
            sort_label = {"name": "名称", "size": "大小", "date": "时间"}.get(field, field)
            arrow = "↑" if self._last_sort_asc else "↓"
            self._status_bar.set_status(f"排序: {sort_label}{arrow}")
            self._update_sort_buttons()
            return

        # 文件模式
        model = self._grid_model
        if model.sort_field == field:
            model.set_sort(field, not model._sort_asc)
        else:
            model.set_sort(field, True)
        sort_label = {"name": "名称", "size": "大小", "date": "时间"}.get(field, field)
        arrow = "↑" if model._sort_asc else "↓"
        self._status_bar.set_status(f"排序: {sort_label}{arrow}")
        self._update_sort_buttons()

    def _update_sort_buttons(self) -> None:
        """同步排序按钮的选中状态和图标。"""
        current = self._grid_view.model()
        if isinstance(current, FolderCardModel):
            field = self._last_sort_field
            asc = self._last_sort_asc
        else:
            field = self._grid_model.sort_field
            asc = self._grid_model._sort_asc
        self._sort_name_btn.blockSignals(True)
        self._sort_size_btn.blockSignals(True)
        self._sort_name_btn.setChecked(field == "name")
        self._sort_size_btn.setChecked(field == "size")
        self._sort_name_btn.blockSignals(False)
        self._sort_size_btn.blockSignals(False)
        arrow = "↑" if asc else "↓"
        self._sort_name_btn.setText(f"名称{arrow if field == 'name' else '↑'}")
        self._sort_size_btn.setText(f"大小{arrow if field == 'size' else '↑'}")

    def _apply_current_filter(self) -> None:
        """读取搜索框和筛选下拉的当前值，应用到网格+文件夹树。"""
        media_data = self._filter_combo.currentData()
        search_text = self._search_input.text()
        self._grid_model.apply_filter(
            search_text=search_text,
            media_filter=media_data if media_data else "",
        )
        # 搜索文件夹树：按名称过滤
        self._tree_view.filter_by_name(search_text)
        # 搜索时自动选中第一个可见单元
        if search_text.strip():
            first = self._tree_view.find_first_visible_unit()
            if first:
                self._on_unit_selected([first])
                self._tree_view.select_unit_silent(first)

    # ============================================================
    # 刷新
    # ============================================================

    def _setup_file_watcher(self) -> None:
        """启动实时文件监控（设置里 watcher_enabled 之前只是个空开关）。"""
        if not self._config.watcher_enabled:
            return
        try:
            with DatabaseManager.session() as session:
                roots = [r.path for r in q.get_all_roots(session) if r.enabled]
            handler = MediaFileEventHandler(
                frozenset(self._config.media_extensions),
                lambda ev: self.filesystem_changed.emit(str(ev.path)),
                debounce_ms=self._config.watcher_debounce_ms,
            )
            watcher = FileWatcher(handler)
            for root in roots:
                if Path(root).is_dir():
                    watcher.add_root(Path(root))
            watcher.start()
            self._watcher = watcher
        except Exception as e:  # noqa: BLE001 — 监控不可用不应阻止程序启动
            logger.warning(f"实时文件监控启动失败: {e}")

    @staticmethod
    def _is_path_in_dir(path_str: str, dir_str: str) -> bool:
        """判断 path_str 是否等于或位于 dir_str 目录内（大小写与分隔符安全）。"""
        if not path_str or not dir_str:
            return False
        norm_p = os.path.normcase(os.path.abspath(path_str)).rstrip("\\/")
        norm_d = os.path.normcase(os.path.abspath(dir_str)).rstrip("\\/")
        return norm_p == norm_d or norm_p.startswith(norm_d + os.sep)

    @Slot(str)
    def _on_filesystem_changed(self, path: str) -> None:
        """watchdog 线程通过 Qt 信号投递到这里，合并去抖动后再刷新 UI。"""
        if path:
            self._fs_pending_paths.add(path)
        self._fs_refresh_timer.start()

    @Slot()
    def _flush_filesystem_changes(self) -> None:
        """批量刷新一次树模型，仅当变更位于当前单元内时才重载右侧网格。"""
        if not self._fs_pending_paths:
            return
        paths = sorted(self._fs_pending_paths)
        self._fs_pending_paths.clear()
        if len(paths) == 1:
            logger.info(f"检测到媒体文件变化: {paths[0]}")
        else:
            logger.info(f"检测到 {len(paths)} 个媒体文件变化，示例: {paths[0]}")
        self._status_bar.set_status("检测到文件变化，正在刷新…")
        try:
            self._tree_view.refresh_model()
            if self._current_unit_id is not None:
                unit_path = ""
                with DatabaseManager.session() as session:
                    u = q.get_unit_by_id(session, self._current_unit_id)
                    unit_path = u.path if u and u.path else ""
                if unit_path and any(self._is_path_in_dir(p, unit_path) for p in paths):
                    self._on_reload_current_unit()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"文件变化后刷新失败: {e}")

    def _stop_file_watcher(self) -> None:
        self._fs_refresh_timer.stop()
        self._fs_pending_paths.clear()
        if self._watcher is not None:
            try:
                self._watcher.stop()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"停止文件监控失败: {e}")
            self._watcher = None

    def _cleanup_missing_paths(self, background: bool = True) -> None:
        """检查所有根目录和单元，把路径确实不在了的关掉/排除（磁盘没连则不动）。

        background=True（启动路径）放到 QThread：整库逐个 `Path.is_dir()` +
        卷探测在弱机/移动盘上要几秒，放 GUI 线程会让窗口"白屏几秒"。
        """
        if not background:
            try:
                cleaned_roots, cleaned_units, healed_roots = cleanup_missing_paths()
                if cleaned_roots or cleaned_units or healed_roots:
                    logger.info(
                        f"清理完成: {cleaned_roots} 个根目录, {cleaned_units} 个单元, "
                        f"{healed_roots} 个根目录恢复")
                    self._tree_view.refresh_model()
            except Exception as e:
                logger.error(f"路径清理失败: {e}")
            return

        if self._cleanup_worker is not None and self._cleanup_worker.isRunning():
            return
        worker = _CleanupWorker(parent=self)
        worker.done.connect(self._on_cleanup_finished)
        worker.failed.connect(lambda msg: logger.error(f"路径清理失败: {msg}"))
        worker.finished.connect(worker.deleteLater)
        self._cleanup_worker = worker
        worker.start()

    @Slot(object)
    def _on_cleanup_finished(self, result) -> None:
        self._cleanup_worker = None
        cleaned_roots, cleaned_units, healed_roots = result
        if cleaned_roots or cleaned_units or healed_roots:
            logger.info(
                f"清理完成: {cleaned_roots} 个根目录, {cleaned_units} 个单元, "
                f"{healed_roots} 个根目录恢复")
            self._tree_view.refresh_model()

    @Slot()
    def _on_refresh_all(self) -> None:
        """刷新全部：重新扫描所有媒体库根目录。"""
        # 先停止所有后台线程
        self._cancel_all_workers()

        self._cleanup_missing_paths(background=False)

        try:
            with DatabaseManager.session() as session:
                roots = q.get_all_roots(session)
                enabled = [r for r in roots if r.enabled]
                # 卷不可达的根不扫：根目录留着 enabled=True（插回盘就能自动
                # 恢复），但扫描器对不存在的路径只会抛"目录不存在"。
                paths = [r.path for r in enabled if volume_available(r.path)]
                offline = [volume_label(r.path) for r in enabled
                           if not volume_available(r.path)]
        except Exception as e:
            logger.error(f"获取根目录失败: {e}")
            self._tree_view.refresh_model()
            return

        if offline:
            logger.warning(f"跳过未连接的磁盘: {'、'.join(offline)}")
            self._status_bar.set_status(f"已跳过未连接的磁盘: {'、'.join(offline)}")

        if not paths:
            self._tree_view.refresh_model()
            return

        if len(paths) == 1:
            self._start_scan(paths[0])
        else:
            # 多根目录：逐个串行扫描，避免 worker 覆盖
            self._scan_queue = list(paths)
            self._start_next_scan()

    def _cancel_all_workers(self) -> None:
        """安全停止所有后台工作线程。"""
        # 先解除引用，确保 worker 信号不会访问过期指针
        workers = [self._scan_worker, self._hash_worker, self._dedup_worker]
        self._scan_worker = self._hash_worker = self._dedup_worker = None
        if self._cleanup_worker is not None:
            workers.append(self._cleanup_worker)
            self._cleanup_worker = None

        for w in workers:
            if w and w.isRunning():
                if hasattr(w, 'cancel'):
                    w.cancel()
                if not w.wait(10000):
                    logger.warning(f"Worker {type(w).__name__} 未在 10s 内停止，强制终止")
                    w.terminate()
                    w.wait()
        self._grid_view._cancel_all_workers()

    def stop_background_workers(self) -> None:
        """停止全部后台任务（退出流程与测试用）。"""
        self._stop_file_watcher()
        self._cancel_all_workers()
        self._status_bar.set_cancellable(False)

    @Slot()
    def _on_cancel_current_task(self) -> None:
        """状态栏「取消」按钮：停止当前正在运行的后台任务。

        worker.cancel() 只是置标志位，工作线程在文件/单元之间的检查点退出，
        因此按钮点击后会先禁用，由 finished 处理器收起进度与按钮。
        """
        active = [
            w for w in (self._scan_worker, self._hash_worker, self._dedup_worker)
            if w is not None and w.isRunning()
        ]
        if not active:
            self._status_bar.set_cancellable(False)
            self._status_bar.set_status("没有正在运行的任务")
            return
        for w in active:
            try:
                w.cancel()
                logger.info(f"用户取消了后台任务: {type(w).__name__}")
            except Exception as e:  # noqa: BLE001 — 取消失败不应影响界面
                logger.error(f"取消 {type(w).__name__} 失败: {e}")
        self._status_bar.set_status("正在停止...")

    def _settings_store(self):
        """窗口布局持久化（QSettings 落在用户配置目录，不写 config.json）。"""
        from PySide6.QtCore import QSettings
        return QSettings("MediaManager", "Desktop")

    def _restore_window_geometry(self) -> None:
        try:
            store = self._settings_store()
            geo = store.value("window/geometry")
            if geo:
                self.restoreGeometry(geo)
            sizes = store.value("window/splitter")
            if sizes:
                sizes = [int(x) for x in sizes]
                # 左侧树有 300–480 的宽度约束；旧版本存下的 635 之类尺寸会让
                # QSplitter 给左侧分配 635、实际只画 480，中间留出 155px 黑缝。
                total = sum(sizes) or max(900, self.width() - 96)
                left = min(480, max(360, sizes[0]))
                self._splitter.setSizes([left, max(560, total - left)])
        except Exception as e:  # noqa: BLE001 — 布局恢复失败不应影响启动
            logger.warning(f"恢复窗口布局失败: {e}")

    def _save_window_geometry(self) -> None:
        try:
            store = self._settings_store()
            store.setValue("window/geometry", self.saveGeometry())
            store.setValue("window/splitter", self._splitter.sizes())
        except Exception as e:  # noqa: BLE001
            logger.warning(f"保存窗口布局失败: {e}")

    def closeEvent(self, event) -> None:
        """关闭窗口前先停掉后台线程。

        原先没有 closeEvent，关窗时 Qt 直接退出事件循环，main.py 的
        aboutToQuit 只做 api.stop() + DatabaseManager.dispose()，
        后台 worker 仍在写库就被析构 —— 既可能丢数据也可能崩溃。
        """
        logger.info("关闭主窗口，停止后台任务...")
        self._save_window_geometry()
        self._cancel_all_workers()
        super().closeEvent(event)

    # ============================================================
    # 键盘快捷键
    # ============================================================

    def keyPressEvent(self, event) -> None:
        """全局键盘快捷键。"""
        mod = event.modifiers()
        key = event.key()

        # Alt+↑ / Backspace → 返回上一级
        if key == Qt.Key.Key_Backspace or (key == Qt.Key.Key_Up and mod & Qt.KeyboardModifier.AltModifier):
            if self._breadcrumb.isVisible() or self._current_unit_id is not None:
                self._on_breadcrumb_back()
                event.accept()
                return
        # F5 → 刷新
        elif key == Qt.Key.Key_F5:
            self._on_refresh_all()
            event.accept()
            return
        super().keyPressEvent(event)

    # ============================================================
    # 通知
    # ============================================================

    def show_notification(self, title: str, message: str) -> None:
        if hasattr(self, '_tray_icon') and self._tray_icon.supportsMessages():
            self._tray_icon.showMessage(
                title, message,
                QSystemTrayIcon.MessageIcon.Information, 5000,
            )

    # ============================================================
    # 插槽
    # ============================================================

    @Slot()
    def _on_add_root(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择媒体库根目录", str(Path.home()))
        if folder:
            self.root_added.emit(folder)
            self._status_bar.set_status(f"已添加: {folder}")

    @Slot()
    def _on_exit(self) -> None:
        if hasattr(self, '_tray_icon'):
            self._tray_icon.hide()
        QApplication.quit()

    @Slot()
    def _on_tray_show(self) -> None:
        self.show()
        self.activateWindow()

    @Slot()
    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._on_tray_show()

    @Slot()
    def _show_about(self) -> None:
        QMessageBox.about(
            self, "关于 影视资源管理器",
            "影视资源管理器 v0.1.0\n\n"
            "纯本地运行的 Windows 桌面应用，"
            "用于管理电脑上的影视资源文件夹。\n\n"
            "核心功能：\n"
            "• 资源单元自动识别与管理\n"
            "• 智能文件查重（MD5 / 视频帧 / 感知哈希）\n"
            "• 实时文件监控\n"
            "• 局域网 SMB 共享\n"
            "• 安卓端 API 预留",
        )
