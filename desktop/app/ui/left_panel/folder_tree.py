# -*- coding: utf-8 -*-
"""
文件夹树视图 —— 显示媒体库根目录、折叠后的多级分类目录和资源单元。

数据安全设计：
- ORM 对象只在 refresh() 的 session 内访问，立即转为 UnitSummary / TreeNode 纯数据
- 与 Web 端共用 `core.tree_builder.build_library_trees()`，保证双端层级与折叠一致
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PySide6.QtCore import (
    QAbstractItemModel, QModelIndex, QPointF, QSize, Qt, Signal, Slot,
)
from PySide6.QtGui import QColor, QPainter, QPolygonF
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QMenu, QMessageBox, QProxyStyle, QStyle, QTreeView,
)

from app.core.tree_builder import CategoryNode, UnitSummary, build_library_trees
from app.db import queries as q
from app.db.engine import DatabaseManager
from app.ui import theme
from app.ui.icons import icon
from app.ui.left_panel.context_menu import FolderTreeContextMenu
from config import AppConfig

logger = logging.getLogger(__name__)


def _format_short_date(iso_str: Optional[str]) -> str:
    """将 ISO 日期格式化为紧凑 YY-MM-DD。"""
    if not iso_str:
        return ""
    text = str(iso_str)
    if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
        return text[2:10]
    return text[:10]


def _unit_date_str(unit) -> str:
    """单元显示/排序用日期（优先 content_modified_at，回退 created_at）。"""
    if unit.content_modified_at is not None:
        return unit.content_modified_at.isoformat()
    if unit.created_at is not None:
        return unit.created_at.isoformat()
    return ""


# ============================================================
# 纯数据节点（无 session 依赖）
# ============================================================

@dataclass
class TreeNode:
    """树节点的纯数据容器（root / category / unit / file / hint）。"""

    node_type: str                     # "root" | "category" | "unit"
    node_id: int                       # root_id / unit_id / file_id / category=-1
    name: str                          # 显示名称
    path: str                          # 文件夹/文件路径
    file_count: int = 0
    total_size: int = 0
    is_manual: bool = False
    is_loose: bool = False
    is_starred: bool = False
    status: str = "active"
    library_root_id: Optional[int] = None
    children: list["TreeNode"] = None
    parent: Optional["TreeNode"] = None
    node_subtype: str = ""             # "" 普通 / "file" 文件节点 / "hint" 提示节点
    created_at: Optional[str] = None
    tags_str: str = ""
    cover_path: Optional[str] = None
    rule_type: Optional[str] = None
    unit_count: int = 0                # category / root 下活跃单元总数
    volume_present: bool = True        # 所在磁盘当前是否已连接
    has_starred_descendant: bool = False  # 分类/根下是否包含已收藏单元

    def __post_init__(self):
        if self.children is None:
            self.children = []


# ============================================================
# 树模型
# ============================================================

class FolderTreeModel(QAbstractItemModel):
    """多级文件夹树模型 —— 存储 TreeNode 纯数据。

    树结构:
    - 第 0 层: 媒体库根目录 (root)
    - 第 1..N 层: 自动折叠单链套娃后的分类目录 (category) + 资源单元 (unit)
    - 展开单元后懒加载文件子节点 (unit/file)
    """

    COL_NAME = 0
    COL_SIZE = 1
    COL_DATE = 2
    COL_TAGS = 3

    def __init__(self, config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._config = config
        self._all_roots: list[TreeNode] = []
        self._roots: list[TreeNode] = []
        self._unit_index: dict[int, TreeNode] = {}
        self._sort_field = "name"
        self._sort_asc = True
        self._starred_only = False

    def _build_category_tree_node(
        self, cat: CategoryNode, parent: TreeNode
    ) -> TreeNode:
        cat_node = TreeNode(
            node_type="category",
            node_id=-1,
            name=cat.display_name,
            path=cat.path,
            file_count=cat.total_files,
            total_size=cat.total_size,
            library_root_id=cat.library_root_id,
            parent=parent,
            rule_type=cat.rule_type,
            unit_count=cat.unit_count,
            volume_present=cat.volume_present,
        )
        for sub_cat in cat.categories:
            cat_node.children.append(
                self._build_category_tree_node(sub_cat, cat_node)
            )
        for u in cat.units:
            cat_node.children.append(self._build_unit_tree_node(u, cat_node))
        self._finalize_category_metadata(cat_node)
        return cat_node

    @staticmethod
    def _finalize_category_metadata(cat_node: TreeNode) -> None:
        """汇总分类目录下的最新日期与收藏后代标记。"""
        dates = [ch.created_at for ch in cat_node.children if ch.created_at]
        cat_node.created_at = max(dates) if dates else None
        cat_node.has_starred_descendant = any(
            ch.is_starred or ch.has_starred_descendant for ch in cat_node.children
        )

    @classmethod
    def _refresh_tree_metadata(cls, roots: list[TreeNode]) -> None:
        """刷新根与分类节点上的派生元数据（日期与收藏标记）。"""
        for node in roots:
            if node.node_type == "category":
                cls._refresh_tree_metadata(node.children)
                cls._finalize_category_metadata(node)
            elif node.node_type == "root":
                cls._refresh_tree_metadata(node.children)
                dates = [ch.created_at for ch in node.children if ch.created_at]
                if not node.created_at and dates:
                    node.created_at = max(dates)
                node.has_starred_descendant = any(
                    ch.is_starred or ch.has_starred_descendant for ch in node.children
                )

    @staticmethod
    def _collect_starred_nodes(nodes: list[TreeNode]) -> list[TreeNode]:
        """递归收集全部已收藏活跃单元节点（保留原始顺序）。"""
        found: list[TreeNode] = []
        for n in nodes:
            if n.node_type == "unit" and n.node_subtype not in ("file", "hint"):
                if n.is_starred and n.status == "active":
                    found.append(n)
            elif n.children:
                found.extend(FolderTreeModel._collect_starred_nodes(n.children))
        return found

    def _source_roots(self) -> list[TreeNode]:
        """优先使用 _all_roots；兼容测试直接写 model._roots 的场景。"""
        if self._all_roots:
            return self._all_roots
        return self._roots

    def _rebuild_visible_roots(self) -> None:
        """根据 _starred_only 重建当前可见根节点列表与索引。"""
        source = self._source_roots()
        self._refresh_tree_metadata(source)
        if not self._starred_only:
            self._roots = list(source)
            self._unit_index = {}
            self._reindex_units(self._roots)
            return

        starred = self._collect_starred_nodes(source)
        flat_nodes: list[TreeNode] = []
        self._unit_index = {}
        for orig in starred:
            cloned = TreeNode(
                node_type="unit",
                node_id=orig.node_id,
                name=orig.name,
                path=orig.path,
                file_count=orig.file_count,
                total_size=orig.total_size,
                is_manual=orig.is_manual,
                is_loose=orig.is_loose,
                is_starred=orig.is_starred,
                status=orig.status,
                library_root_id=orig.library_root_id,
                children=[],
                parent=None,
                created_at=orig.created_at,
                cover_path=orig.cover_path,
                rule_type=orig.rule_type,
                volume_present=orig.volume_present,
            )
            flat_nodes.append(cloned)
            self._unit_index[cloned.node_id] = cloned
        self._roots = flat_nodes

    def _reindex_units(self, nodes: list[TreeNode]) -> None:
        for n in nodes:
            if n.node_type == "unit" and n.node_subtype not in ("file", "hint") and n.node_id > 0:
                self._unit_index[n.node_id] = n
            elif n.children:
                self._reindex_units(n.children)

    def set_starred_only(self, enabled: bool) -> None:
        """切换「仅看收藏平铺」模式。"""
        target = bool(enabled)
        if not self._all_roots and self._roots:
            self._all_roots = list(self._roots)
        if target == self._starred_only:
            return
        self.beginResetModel()
        self._starred_only = target
        self._rebuild_visible_roots()
        self._re_sort()
        self.endResetModel()

    def is_starred_only(self) -> bool:
        return self._starred_only

    def starred_unit_ids(self) -> list[int]:
        source = self._source_roots()
        return [n.node_id for n in self._collect_starred_nodes(source) if n.node_id > 0]

    def starred_count(self) -> int:
        return len(self.starred_unit_ids())

    def _build_unit_tree_node(self, u: UnitSummary, parent: TreeNode) -> TreeNode:
        unit_node = TreeNode(
            node_type="unit",
            node_id=u.id,
            name=u.name,
            path=u.path,
            file_count=u.file_count,
            total_size=u.total_size,
            is_manual=u.is_manual,
            is_loose=u.is_loose,
            is_starred=u.is_starred,
            status=u.status,
            library_root_id=u.library_root_id,
            parent=parent,
            created_at=u.content_modified_at or u.created_at,
            cover_path=u.cover_path,
            rule_type=u.rule_type,
            volume_present=u.volume_present,
        )
        self._unit_index[u.id] = unit_node
        return unit_node

    def refresh(self) -> None:
        """从数据库重新加载所有数据并构建折叠后的多级分类树。"""
        self.beginResetModel()
        try:
            with DatabaseManager.session() as session:
                roots = q.get_all_roots(session)
                units_by_root = q.get_active_units_by_roots(
                    session, [root.id for root in roots]
                )
                rules_rows = q.get_all_folder_rules(session)
                rules_dict = {r.path: r.rule_type for r in rules_rows}

                from app.services.file_ops import volume_available
                from app.utils import paths as app_paths
                vol_cache: dict[str, bool] = {}

                def _is_vol_present(path_str: str) -> bool:
                    vol = app_paths.volume_of(path_str)
                    key = vol.casefold() if vol else ""
                    if key not in vol_cache:
                        vol_cache[key] = bool(volume_available(path_str))
                    return vol_cache[key]

                root_dicts = [
                    {
                        "id": r.id,
                        "path": r.path,
                        "name": Path(r.path).name or r.path,
                        "enabled": bool(r.enabled),
                        "volume_present": _is_vol_present(r.path),
                    }
                    for r in roots
                ]
                summaries: list[UnitSummary] = []
                for root in roots:
                    for unit in units_by_root.get(root.id, []):
                        summaries.append(UnitSummary(
                            id=unit.id,
                            name=unit.name,
                            path=unit.path,
                            file_count=unit.file_count or 0,
                            total_size=unit.total_size or 0,
                            is_manual=bool(unit.is_manual),
                            is_loose=bool(getattr(unit, "is_loose", False)),
                            is_starred=bool(unit.is_starred),
                            status=unit.status or "active",
                            library_root_id=root.id,
                            cover_path=getattr(unit, "cover_path", None),
                            created_at=_unit_date_str(unit),
                            content_modified_at=_unit_date_str(unit),
                            volume_present=_is_vol_present(unit.path),
                        ))

            trees = build_library_trees(root_dicts, summaries, rules_dict)
            built_roots: list[TreeNode] = []
            for rt in trees:
                star_suffix = f" ★{rt.starred_count}" if rt.starred_count else ""
                root_node = TreeNode(
                    node_type="root",
                    node_id=rt.id,
                    name=f"{rt.name}  ({rt.unit_count} 个片段{star_suffix})",
                    path=rt.path,
                    file_count=rt.total_files,
                    total_size=rt.total_size,
                    library_root_id=rt.id,
                    parent=None,
                    rule_type=rt.rule_type,
                    unit_count=rt.unit_count,
                    volume_present=rt.volume_present,
                )
                for cat in rt.categories:
                    root_node.children.append(
                        self._build_category_tree_node(cat, root_node)
                    )
                for u in rt.units:
                    root_node.children.append(
                        self._build_unit_tree_node(u, root_node)
                    )
                built_roots.append(root_node)
            self._all_roots = built_roots
            self._rebuild_visible_roots()
        except Exception as e:
            logger.error(f"刷新文件夹树失败: {e}", exc_info=True)
            self._all_roots = []
            self._roots = []
            self._unit_index = {}
        self._re_sort()
        self.endResetModel()

    @staticmethod
    def _collect_active_unit_ids(node: TreeNode) -> list[int]:
        out: list[int] = []
        if node.node_type == "unit" and node.node_subtype not in ("file", "hint"):
            if node.status == "active" and node.node_id > 0:
                out.append(node.node_id)
            return out
        for ch in node.children:
            out.extend(FolderTreeModel._collect_active_unit_ids(ch))
        return out

    def get_selected_units(self, index: QModelIndex) -> list[int]:
        """获取指定索引对应的活跃资源单元 ID 列表（支持 root / category / unit）。"""
        if not index.isValid():
            return []
        node = index.internalPointer()
        if node is None:
            return []
        if node.node_type == "unit" and node.node_subtype not in ("file", "hint"):
            return [node.node_id] if node.node_id > 0 else []
        if node.node_type in ("root", "category"):
            return self._collect_active_unit_ids(node)
        return []

    def _walk_find_unit(self, node: TreeNode, unit_id: int) -> Optional[TreeNode]:
        for ch in node.children:
            if ch.parent is None:
                ch.parent = node
            if ch.node_type == "unit" and ch.node_subtype not in ("file", "hint") and ch.node_id == unit_id:
                return ch
            if ch.node_type in ("root", "category"):
                hit = self._walk_find_unit(ch, unit_id)
                if hit is not None:
                    return hit
        return None

    def get_node_by_unit_id(self, unit_id: int) -> Optional[TreeNode]:
        """根据单元 ID 查找节点（优先 _unit_index O(1)，未命中则递归兜底）。"""
        hit = self._unit_index.get(unit_id)
        if hit is not None:
            return hit
        for root in self._roots:
            found = self._walk_find_unit(root, unit_id)
            if found is not None:
                return found
        return None

    def _find_node_chain(self, current: TreeNode, target: TreeNode,
                         path: list[TreeNode]) -> Optional[list[TreeNode]]:
        if current is target:
            return path + [current]
        for ch in current.children:
            if ch.parent is None:
                ch.parent = current
            res = self._find_node_chain(ch, target, path + [current])
            if res is not None:
                return res
        return None

    def get_index_by_node(self, target: Optional[TreeNode]) -> QModelIndex:
        """沿 parent 指针链构造指定节点的 QModelIndex（缺失 parent 时自动递归定位）。"""
        if target is None:
            return QModelIndex()
        chain: list[TreeNode] = []
        if target.parent is not None or target in self._roots:
            cur: Optional[TreeNode] = target
            while cur is not None:
                chain.append(cur)
                cur = cur.parent
            chain.reverse()
        else:
            found_chain: Optional[list[TreeNode]] = None
            for root in self._roots:
                found_chain = self._find_node_chain(root, target, [])
                if found_chain is not None:
                    break
            if not found_chain:
                return QModelIndex()
            chain = found_chain
        parent_idx = QModelIndex()
        siblings = self._roots
        for node in chain:
            try:
                row = siblings.index(node)
            except ValueError:
                return QModelIndex()
            parent_idx = self.createIndex(row, 0, node)
            siblings = node.children
        return parent_idx

    def get_index_by_unit_id(self, unit_id: int) -> QModelIndex:
        return self.get_index_by_node(self.get_node_by_unit_id(unit_id))

    def _find_unit_parent_index(self, unit_node: TreeNode) -> QModelIndex:
        return self.get_index_by_node(unit_node)

    def _sort_key(self, node: TreeNode):
        if self._sort_field == "name":
            return (node.name or "").lower()
        if self._sort_field == "size":
            return node.total_size or 0
        if self._sort_field == "date":
            return node.created_at or ""
        return ""

    def _sort_children_recursive(self, node: TreeNode) -> None:
        if node.node_type == "unit":
            return
        for ch in node.children:
            if ch.node_type == "category":
                self._sort_children_recursive(ch)
        node.children.sort(key=self._sort_key, reverse=not self._sort_asc)
        node.children.sort(
            key=lambda n: (
                0 if (n.node_type == "unit" and n.is_starred)
                else (1 if n.node_type == "category" else 2)
            )
        )

    def _re_sort(self) -> None:
        """递归重排每一级（收藏单元 > 分类目录 > 普通单元，组内按当前字段排序）。"""
        if self._starred_only:
            self._roots.sort(key=self._sort_key, reverse=not self._sort_asc)
            return
        self._refresh_tree_metadata(self._roots)
        for root in self._roots:
            self._sort_children_recursive(root)

    def set_sort(self, field: str, asc: bool = True) -> None:
        if field not in ("name", "size", "date"):
            return
        self._sort_field = field
        self._sort_asc = asc
        self.beginResetModel()
        try:
            self._re_sort()
        except Exception as e:
            logger.error(f"树排序失败: {e}")
        self.endResetModel()

    def expand_unit(self, unit_id: int, files: list) -> None:
        """懒加载单元下的文件作为树节点子项。"""
        node = self.get_node_by_unit_id(unit_id)
        if not node or node.children or not files:
            return
        parent = self.get_index_by_node(node)
        if not parent.isValid():
            return
        new_children = [
            TreeNode(
                node_type="unit",
                node_subtype="file",
                node_id=f["id"],
                name=f["filename"],
                path=f["path"],
                total_size=f.get("size_bytes", 0),
                created_at=f.get("created_at", ""),
                tags_str=f.get("tags_str", ""),
                parent=node,
            )
            for f in files[:200]
        ]
        if len(files) > 200:
            new_children.append(TreeNode(
                node_type="unit",
                node_subtype="hint",
                node_id=-1,
                name=f"仅显示前 200 个，共 {len(files)} 个（右侧网格可看全部）",
                path=node.path,
                parent=node,
            ))
        self.beginInsertRows(parent, 0, len(new_children) - 1)
        node.children = new_children
        self.endInsertRows()

    def collapse_unit(self, unit_id: int) -> None:
        node = self.get_node_by_unit_id(unit_id)
        if not node or not node.children:
            return
        parent = self.get_index_by_node(node)
        if not parent.isValid():
            return
        count = len(node.children)
        self.beginRemoveRows(parent, 0, count - 1)
        node.children = []
        self.endRemoveRows()

    # ============================================================
    # QAbstractItemModel 实现
    # ============================================================

    def index(self, row: int, column: int, parent=QModelIndex()) -> QModelIndex:
        if not self.hasIndex(row, column, parent):
            return QModelIndex()
        if not parent.isValid():
            if row < len(self._roots):
                return self.createIndex(row, column, self._roots[row])
            return QModelIndex()
        pnode = parent.internalPointer()
        if pnode and pnode.children and row < len(pnode.children):
            child = pnode.children[row]
            if child.parent is None:
                child.parent = pnode
            return self.createIndex(row, column, child)
        return QModelIndex()

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid():
            return QModelIndex()
        node = index.internalPointer()
        if not node or node.parent is None:
            return QModelIndex()
        pnode = node.parent
        if pnode.parent is None:
            try:
                return self.createIndex(self._roots.index(pnode), 0, pnode)
            except ValueError:
                return QModelIndex()
        try:
            return self.createIndex(pnode.parent.children.index(pnode), 0, pnode)
        except ValueError:
            return QModelIndex()

    def rowCount(self, parent=QModelIndex()) -> int:
        if not parent.isValid():
            return len(self._roots)
        node = parent.internalPointer()
        if node and node.children:
            return len(node.children)
        return 0

    def get_roots(self) -> list:
        return list(self._roots)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 4

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        node = index.internalPointer()
        if not node:
            return None

        col = index.column()
        if role == Qt.ItemDataRole.DecorationRole and col == self.COL_NAME:
            if node.node_type == "category":
                c = theme.OVERLAY_0 if not node.volume_present else theme.FOLDER_ICON
                return icon("folder_filled", c, 15)
            if node.node_type == "root":
                c = theme.OVERLAY_0 if not node.volume_present else theme.SUBTEXT_1
                return icon("library", c, 15)
            return None

        if role == Qt.ItemDataRole.DisplayRole:
            if col == self.COL_NAME:
                if node.node_type == "category":
                    suffix = " [拆分]" if node.rule_type == "force_container" else ""
                    if node.has_starred_descendant:
                        suffix += " ★"
                    if not node.volume_present:
                        suffix += " [离线]"
                    return f"{node.name}{suffix}"
                prefix = ""
                suffix = ""
                if node.node_type == "unit" and node.node_subtype not in ("file", "hint"):
                    if node.is_starred:
                        prefix = "★ "
                    if node.is_loose and "散落" not in node.name:
                        suffix += "（散落）"
                    if node.status == "merged":
                        suffix += " ▷"
                if node.node_type in ("root", "unit") and node.node_subtype not in ("file", "hint"):
                    if not node.volume_present:
                        suffix += " [离线]"
                return f"{prefix}{node.name}{suffix}"
            if col == self.COL_SIZE:
                from app.utils.file_helpers import format_size
                if node.node_subtype == "file":
                    return format_size(node.total_size)
                if node.node_type == "unit" and node.node_subtype != "hint":
                    if node.status == "merged":
                        return ""
                    return format_size(node.total_size)
                if node.node_type == "category":
                    return format_size(node.total_size)
                if node.node_type == "root":
                    return format_size(node.total_size) if node.total_size > 0 else ""
                return ""
            if col == self.COL_DATE:
                if node.node_subtype == "file" and node.created_at:
                    return _format_short_date(node.created_at)
                if node.node_type in ("unit", "category") and node.created_at:
                    return _format_short_date(node.created_at)
                return ""
            if col == self.COL_TAGS:
                if node.node_subtype == "file" and node.tags_str:
                    return node.tags_str
                return ""

        if role == Qt.ItemDataRole.TextAlignmentRole and col in (self.COL_SIZE, self.COL_DATE):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ForegroundRole:
            if not node.volume_present:
                return QColor(theme.OVERLAY_0)
            if col in (self.COL_SIZE, self.COL_DATE):
                return QColor(theme.SUBTEXT_0)

        if role == Qt.ItemDataRole.ToolTipRole:
            return self._build_tooltip_text(node)

        if role == Qt.ItemDataRole.UserRole:
            return node.node_id

        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            labels = {
                self.COL_NAME: "名称",
                self.COL_SIZE: "大小",
                self.COL_DATE: "日期",
                self.COL_TAGS: "标签",
            }
            return labels.get(section, "")
        return None

    @staticmethod
    def _build_tooltip_text(node: TreeNode) -> str:
        from app.utils.file_helpers import format_size
        if node.node_type == "root":
            tip = f"媒体库根目录: {node.path}"
            if not node.volume_present:
                tip += "\n磁盘未连接（离线可浏览已有缩略图）"
            return tip
        if node.node_type == "category":
            lines = [
                f"分类目录: {node.name}",
                f"路径: {node.path}",
                f"包含单元: {node.unit_count} 个（{node.file_count} 个文件）",
                f"总大小: {format_size(node.total_size)}",
            ]
            if node.created_at:
                lines.append(f"最新日期: {node.created_at[:10]}")
            if node.has_starred_descendant:
                lines.append("包含已收藏单元")
            if node.rule_type == "force_container":
                lines.append("已设为：保持为分类目录")
            elif node.rule_type == "force_unit":
                lines.append("已设为：锁定为整单元")
            return "\n".join(lines)
        if node.node_subtype == "file":
            lines = [
                f"文件名: {node.name}",
                f"路径: {node.path}",
                f"大小: {format_size(node.total_size)}",
            ]
            if node.created_at:
                lines.append(f"日期: {node.created_at[:10]}")
            return "\n".join(lines)
        lines = [
            f"名称: {node.name}",
            f"路径: {node.path}",
            f"文件数: {node.file_count}",
            f"总大小: {format_size(node.total_size)}",
        ]
        if node.created_at:
            lines.append(f"日期: {node.created_at[:10]}")
        if node.is_loose:
            lines.append("本层散落文件单元（删除时仅删名下文件，保留子目录）")
        if node.is_manual:
            lines.append("手动标记")
        if node.rule_type == "force_unit":
            lines.append("已设为：锁定为整单元")
        if node.is_starred:
            lines.append("已收藏")
        if not node.volume_present:
            lines.append("磁盘未连接（离线可浏览已有缩略图）")
        if node.status == "merged":
            lines.append("已合并到父单元")
        return "\n".join(lines)


# ============================================================
# 自定义分支指示器
# ============================================================

class _BranchIndicatorStyle(QProxyStyle):
    """三角形展开/收起指示器（折叠 ▶，展开 ▼）。"""

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PE_IndicatorBranch:
            has_children = bool(option.state & QStyle.StateFlag.State_Children)
            if has_children:
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                c = option.rect.center()
                is_open = bool(option.state & QStyle.StateFlag.State_Open)
                painter.setBrush(QColor(theme.OVERLAY_1))
                painter.setPen(Qt.PenStyle.NoPen)
                if is_open:
                    painter.drawPolygon(QPolygonF([
                        QPointF(c.x(), c.y() + 3),
                        QPointF(c.x() - 4, c.y() - 3),
                        QPointF(c.x() + 4, c.y() - 3),
                    ]))
                else:
                    painter.drawPolygon(QPolygonF([
                        QPointF(c.x() + 3, c.y()),
                        QPointF(c.x() - 3, c.y() - 4),
                        QPointF(c.x() - 3, c.y() + 4),
                    ]))
                painter.restore()
            return
        super().drawPrimitive(element, option, painter, widget)


class FolderTreeView(QTreeView):
    """多级文件夹树视图 —— 嵌入主窗口左侧面板。"""

    unit_selected = Signal(list)
    unit_double_clicked = Signal(int)
    merge_requested = Signal(int, list)
    split_requested = Signal(int)
    mark_requested = Signal(str)
    unmark_requested = Signal(int)
    star_requested = Signal(int)
    unstar_requested = Signal(int)
    exclude_requested = Signal(int)
    cover_requested = Signal(int)
    clear_cover_requested = Signal(int)
    delete_requested = Signal(int)
    remove_root_requested = Signal(int)
    rename_requested = Signal(int)
    copy_path_requested = Signal(str)
    heic_convert_requested = Signal(str)
    file_selected_from_tree = Signal(int)
    folder_rule_requested = Signal(str, str)     # (folder_path, rule_type)
    folder_rule_clear_requested = Signal(str)    # (folder_path,)

    DEFAULT_COL_SIZE_WIDTH = 78
    DEFAULT_COL_DATE_WIDTH = 76
    DEFAULT_COL_TAGS_WIDTH = 64

    def __init__(self, model: FolderTreeModel, parent=None) -> None:
        super().__init__(parent)
        self._model = model
        self._syncing_file: bool = False
        self.setModel(model)
        header = self.header()
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(54)
        header.setSectionResizeMode(model.COL_NAME, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(model.COL_SIZE, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(model.COL_DATE, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(model.COL_TAGS, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(model.COL_NAME, 180)
        header.resizeSection(model.COL_SIZE, self.DEFAULT_COL_SIZE_WIDTH)
        header.resizeSection(model.COL_DATE, self.DEFAULT_COL_DATE_WIDTH)
        header.resizeSection(model.COL_TAGS, self.DEFAULT_COL_TAGS_WIDTH)
        self.setColumnHidden(model.COL_TAGS, True)
        header.setSectionsMovable(True)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._on_header_context_menu)
        self.setAnimated(True)
        self.setExpandsOnDoubleClick(False)
        self.setIndentation(16)
        self.setUniformRowHeights(True)
        self.setIconSize(QSize(16, 16))
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._branch_style = _BranchIndicatorStyle()
        self.setStyle(self._branch_style)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.expandAll()
        self.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.customContextMenuRequested.connect(self._on_context_menu)
        self.doubleClicked.connect(self._on_double_clicked)
        self.header().sectionClicked.connect(self._on_header_sort)
        logger.info("文件夹树视图初始化完成")

    def _on_header_context_menu(self, pos) -> None:
        """表头右键菜单：控制标签列显隐与重置默认列宽。"""
        menu = QMenu(self)
        toggle_tags = menu.addAction("显示「标签」列")
        toggle_tags.setCheckable(True)
        toggle_tags.setChecked(not self.isColumnHidden(self._model.COL_TAGS))
        toggle_tags.toggled.connect(
            lambda checked: self.setColumnHidden(self._model.COL_TAGS, not checked)
        )
        menu.addSeparator()
        reset_action = menu.addAction("重置默认列宽")
        reset_action.triggered.connect(self.reset_column_widths)
        menu.exec(self.header().mapToGlobal(pos))

    def reset_column_widths(self) -> None:
        header = self.header()
        header.resizeSection(self._model.COL_SIZE, self.DEFAULT_COL_SIZE_WIDTH)
        header.resizeSection(self._model.COL_DATE, self.DEFAULT_COL_DATE_WIDTH)
        header.resizeSection(self._model.COL_TAGS, self.DEFAULT_COL_TAGS_WIDTH)

    def save_column_state(self, store) -> None:
        """将列宽与标签列显隐保存到 QSettings。"""
        header = self.header()
        store.setValue("tree/col_size_width", header.sectionSize(self._model.COL_SIZE))
        store.setValue("tree/col_date_width", header.sectionSize(self._model.COL_DATE))
        store.setValue("tree/col_tags_width", header.sectionSize(self._model.COL_TAGS))
        store.setValue("tree/show_tags", not self.isColumnHidden(self._model.COL_TAGS))

    def restore_column_state(self, store) -> None:
        """从 QSettings 恢复列宽与标签列显隐（宽度安全钳位）。"""
        header = self.header()
        for key, col, default_w in (
            ("tree/col_size_width", self._model.COL_SIZE, self.DEFAULT_COL_SIZE_WIDTH),
            ("tree/col_date_width", self._model.COL_DATE, self.DEFAULT_COL_DATE_WIDTH),
            ("tree/col_tags_width", self._model.COL_TAGS, self.DEFAULT_COL_TAGS_WIDTH),
        ):
            raw = store.value(key, None)
            if raw is None:
                continue
            try:
                width = max(54, min(220, int(raw)))
            except (TypeError, ValueError):
                width = default_w
            header.resizeSection(col, width)
        show_tags = store.value("tree/show_tags", False)
        if isinstance(show_tags, str):
            show_tags = show_tags.strip().lower() in ("1", "true", "yes")
        self.setColumnHidden(self._model.COL_TAGS, not bool(show_tags))

    def set_starred_only(self, enabled: bool) -> None:
        """切换「仅看收藏」平铺模式。"""
        self._model.set_starred_only(enabled)
        if not enabled:
            for row in range(self._model.rowCount()):
                self.expand(self._model.index(row, 0))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)

    def refresh_model(self) -> None:
        self._model.refresh()
        model = self._model
        for row in range(model.rowCount()):
            self.expand(model.index(row, 0))

    def _filter_node(self, node: TreeNode, parent_idx: QModelIndex, row: int,
                     keyword: str) -> bool:
        """递归过滤节点；命中任意深层子孙时保留当前祖先节点并展开。"""
        if not keyword:
            self.setRowHidden(row, parent_idx, False)
            cur_idx = self._model.index(row, 0, parent_idx)
            if node.node_type in ("root", "category"):
                for ci, ch in enumerate(node.children):
                    self._filter_node(ch, cur_idx, ci, keyword)
            return True

        self_match = keyword in (node.name or "").lower() or keyword in (node.path or "").lower()
        cur_idx = self._model.index(row, 0, parent_idx)
        any_child = False
        if node.node_type in ("root", "category"):
            for ci, ch in enumerate(node.children):
                if self._filter_node(ch, cur_idx, ci, keyword if not self_match else ""):
                    any_child = True
        visible = self_match or any_child
        self.setRowHidden(row, parent_idx, not visible)
        if visible and any_child:
            self.expand(cur_idx)
        return visible

    def filter_by_name(self, keyword: str) -> None:
        keyword = (keyword or "").strip().lower()
        self.setAnimated(False)
        try:
            for root_row, root in enumerate(self._model.get_roots()):
                self._filter_node(root, QModelIndex(), root_row, keyword)
        finally:
            self.setAnimated(True)

    def _find_first_visible_under(self, node: TreeNode, parent_idx: QModelIndex,
                                  row: int) -> Optional[int]:
        if self.isRowHidden(row, parent_idx):
            return None
        if node.node_type == "unit" and node.node_subtype not in ("file", "hint"):
            return node.node_id
        cur_idx = self._model.index(row, 0, parent_idx)
        for ci, ch in enumerate(node.children):
            found = self._find_first_visible_under(ch, cur_idx, ci)
            if found is not None:
                return found
        return None

    def find_first_visible_unit(self) -> Optional[int]:
        for root_row, root in enumerate(self._model.get_roots()):
            found = self._find_first_visible_under(root, QModelIndex(), root_row)
            if found is not None:
                return found
        return None

    def _expand_ancestors(self, node: TreeNode) -> None:
        ancestors: list[TreeNode] = []
        cur = node.parent
        while cur is not None:
            ancestors.append(cur)
            cur = cur.parent
        ancestors.reverse()
        for anc in ancestors:
            idx = self._model.get_index_by_node(anc)
            if idx.isValid():
                self.expand(idx)

    def select_unit(self, unit_id: int) -> None:
        node = self._model.get_node_by_unit_id(unit_id)
        if node is None:
            return
        self.setAnimated(False)
        try:
            self._expand_ancestors(node)
            idx = self._model.get_index_by_node(node)
            if idx.isValid():
                self.setCurrentIndex(idx)
        finally:
            self.setAnimated(True)

    def select_unit_silent(self, unit_id: int) -> None:
        node = self._model.get_node_by_unit_id(unit_id)
        if node is None:
            return
        prev = self._syncing_file
        self._syncing_file = True
        self.setAnimated(False)
        try:
            self._expand_ancestors(node)
            idx = self._model.get_index_by_node(node)
            if idx.isValid():
                self.setCurrentIndex(idx)
                self.scrollTo(idx, QAbstractItemView.ScrollHint.PositionAtCenter)
        finally:
            self.setAnimated(True)
            self._syncing_file = prev

    def selected_unit_ids(self) -> list[int]:
        unit_ids: set[int] = set()
        for idx in self.selectedIndexes():
            if idx.column() != 0:
                continue
            unit_ids.update(self._model.get_selected_units(idx))
        return list(unit_ids)

    @Slot(int)
    def _on_header_sort(self, col: int) -> None:
        col_map = {
            self._model.COL_NAME: "name",
            self._model.COL_SIZE: "size",
            self._model.COL_DATE: "date",
        }
        field = col_map.get(col)
        if field is None:
            return
        asc = True
        if field == self._model._sort_field:
            asc = not self._model._sort_asc
        self._model.set_sort(field, asc)
        order = Qt.SortOrder.AscendingOrder if asc else Qt.SortOrder.DescendingOrder
        self.header().setSortIndicator(col, order)
        for row in range(self._model.rowCount()):
            self.expand(self._model.index(row, 0))

    @Slot(QModelIndex)
    def _on_double_clicked(self, index: QModelIndex) -> None:
        pass

    @Slot()
    def _on_selection_changed(self) -> None:
        if self._syncing_file:
            return
        indexes = self.selectedIndexes()
        if not indexes:
            return
        idx = next((i for i in indexes if i.column() == 0), None)
        if idx is None:
            return
        node = idx.internalPointer()
        if not node:
            return

        if node.node_type == "unit" and node.node_subtype == "file":
            self.file_selected_from_tree.emit(node.node_id)
            return
        if node.node_type == "unit" and node.node_subtype == "hint":
            return
        if len(self.selectionModel().selectedRows(0)) > 1:
            return

        unit_ids = self._model.get_selected_units(idx)
        if not unit_ids:
            return

        if node.node_type == "unit":
            self.unit_double_clicked.emit(unit_ids[0])
        elif node.node_type in ("root", "category"):
            self.unit_selected.emit(list(unit_ids))

    def _iter_unit_nodes(self, node: TreeNode):
        for ch in node.children:
            if ch.parent is None:
                ch.parent = node
            if ch.node_type == "unit" and ch.node_subtype not in ("file", "hint"):
                yield ch
            elif ch.node_type == "category":
                yield from self._iter_unit_nodes(ch)

    def select_tree_node_by_file_id(self, file_id: int) -> bool:
        if self._syncing_file:
            return False
        self._syncing_file = True
        try:
            for root in self._model.get_roots():
                for unit_node in self._iter_unit_nodes(root):
                    if not unit_node.children:
                        continue
                    for f_row, f_node in enumerate(unit_node.children):
                        if f_node.parent is None:
                            f_node.parent = unit_node
                        if f_node.node_id == file_id:
                            self.setAnimated(False)
                            self._expand_ancestors(unit_node)
                            unit_idx = self._model.get_index_by_node(unit_node)
                            if unit_idx.isValid():
                                self.expand(unit_idx)
                                file_idx = self._model.index(f_row, 0, unit_idx)
                                if file_idx.isValid():
                                    self.setCurrentIndex(file_idx)
                                    self.scrollTo(file_idx)
                            self.setAnimated(True)
                            self.viewport().update()
                            return True
            return False
        finally:
            self._syncing_file = False

    @Slot(list)
    def _on_multi_merge_requested(self, unit_ids: list) -> None:
        nodes = [self._model.get_node_by_unit_id(uid) for uid in unit_ids]
        nodes = [n for n in nodes if n is not None]
        if len(nodes) < 2:
            return
        paths = [(n.node_id, str(n.path).rstrip("\\/")) for n in nodes]

        def _under(child: str, parent: str) -> bool:
            child_l, parent_l = child.lower(), parent.lower()
            return (
                child_l == parent_l
                or child_l.startswith(parent_l + "\\")
                or child_l.startswith(parent_l + "/")
            )

        candidates = [
            (uid, path) for uid, path in paths
            if all(_under(other, path) for _, other in paths)
        ]
        if not candidates:
            try:
                common = os.path.commonpath([p for _, p in paths])
            except ValueError:
                common = ""
            common_path = Path(common) if common else None
            if (common_path is not None and common_path.is_dir()
                    and common_path.parent != common_path):
                from app.services import unit_service
                marked = unit_service.mark_manual_unit(
                    str(common_path),
                    config=getattr(self._model, "_config", None),
                )
                if marked.ok and marked.unit_ids:
                    parent_id = marked.unit_ids[0]
                    child_ids = [uid for uid, _ in paths if uid != parent_id]
                    if child_ids:
                        self.merge_requested.emit(parent_id, child_ids)
                        return
                else:
                    QMessageBox.warning(
                        self, "无法合并",
                        f"无法把公共父文件夹标记为资源单元：\n{marked.message}",
                    )
                    return
            QMessageBox.information(
                self,
                "无法合并",
                "选中的单元没有可用的公共父文件夹，无法合并。\n"
                "请选择同一父文件夹下的多个资源单元。",
            )
            return
        parent_id, _ = min(candidates, key=lambda item: len(item[1]))
        child_ids = [uid for uid, _ in paths if uid != parent_id]
        if child_ids:
            self.merge_requested.emit(parent_id, child_ids)

    @Slot()
    def _on_context_menu(self, pos) -> None:
        index = self.indexAt(pos)
        if not index.isValid():
            return
        node = index.internalPointer()
        if node is None:
            return

        if node.node_type == "category":
            menu = FolderTreeContextMenu(
                self, [], self._model, category_node=node,
            )
            menu.folder_rule_requested.connect(self.folder_rule_requested.emit)
            menu.folder_rule_clear_requested.connect(self.folder_rule_clear_requested.emit)
            menu.copy_path_requested.connect(self.copy_path_requested.emit)
            menu.refresh_requested.connect(self.refresh_model)
            menu.exec(self.viewport().mapToGlobal(pos))
            return

        unit_ids = self._model.get_selected_units(index)
        if not unit_ids and node.node_type != "root":
            return
        root_id = node.node_id if node.node_type == "root" else None

        menu = FolderTreeContextMenu(self, unit_ids, self._model, root_id=root_id)
        menu.merge_requested.connect(self.merge_requested.emit)
        menu.multi_merge_requested.connect(self._on_multi_merge_requested)
        menu.split_requested.connect(self.split_requested.emit)
        menu.mark_requested.connect(self.mark_requested.emit)
        menu.unmark_requested.connect(self.unmark_requested.emit)
        menu.star_requested.connect(self.star_requested.emit)
        menu.unstar_requested.connect(self.unstar_requested.emit)
        menu.exclude_requested.connect(self.exclude_requested.emit)
        menu.cover_requested.connect(self.cover_requested.emit)
        menu.clear_cover_requested.connect(self.clear_cover_requested.emit)
        menu.delete_requested.connect(self.delete_requested.emit)
        menu.heic_convert_requested.connect(self.heic_convert_requested.emit)
        menu.remove_root_requested.connect(self.remove_root_requested.emit)
        menu.folder_rule_requested.connect(self.folder_rule_requested.emit)
        menu.folder_rule_clear_requested.connect(self.folder_rule_clear_requested.emit)
        menu.refresh_requested.connect(self.refresh_model)
        menu.exec(self.viewport().mapToGlobal(pos))

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_F2:
            ids = self.selected_unit_ids()
            if ids:
                self.rename_requested.emit(ids[0])
            return
        if event.key() == Qt.Key.Key_C and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            ids = self.selected_unit_ids()
            if ids:
                node = self._model.get_node_by_unit_id(ids[0])
                if node and node.path:
                    self.copy_path_requested.emit(node.path)
            return
        super().keyPressEvent(event)
