# -*- coding: utf-8 -*-
"""
多级分类树构建器 —— 纯业务逻辑（零 UI / 零 DB 依赖）。

由桌面端 `FolderTreeModel` 与 Web 端 `GET /api/units/tree` 唯一共用：
    - 将每个资源单元按相对其根目录的路径段组织为多级分类树；
    - 自动折叠无直属单元且无人工规则锚定的单链套娃中间目录
      （例如 `9.17XM.7z / 9.17XM / XXMM`）；
    - 自底向上聚合每个分类节点的 unit_count / total_files / total_size /
      starred_count / cover_file_id；
    - 提供统一的 `compute_unit_relative_dir`、`compute_file_sub_dir` 与
      `build_file_subdir_groups` 辅助函数。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional, Sequence


def _norm_key(path: str) -> str:
    text = str(path or "").strip().rstrip("\\/")
    if not text:
        text = str(path or "").strip()
    return text.casefold() if os.name == "nt" else text


def _natural_sort_key(text: str) -> list:
    return [
        int(tok) if tok.isdigit() else tok.lower()
        for tok in re.split(r"(\d+)", str(text or ""))
    ]


def _relative_parts(target_path: str, base_path: str) -> Optional[list[str]]:
    """计算 target 相对于 base 的路径段（Windows 大小写不敏感）。"""
    t = str(target_path or "").strip().rstrip("\\/")
    b = str(base_path or "").strip().rstrip("\\/")
    if not t or not b:
        return None
    try:
        rel = os.path.relpath(t, b)
    except ValueError:
        return None
    if rel == ".":
        return []
    if rel == ".." or rel.startswith(".." + os.sep) or rel.startswith("../"):
        return None
    return [part for part in re.split(r"[\\/]+", rel) if part and part != "."]


def compute_unit_relative_dir(
    unit_path: str,
    root_path: str,
    *,
    is_loose: bool = False,
) -> str:
    """计算单元在媒体库根目录下的分类路径（用于平铺卡片副标题）。

    示例:
        root=`E:\\A`, unit=`E:\\A\\cat\\sub\\ep1`, is_loose=False → "cat / sub"
        root=`E:\\A`, unit=`E:\\A\\ep1`, is_loose=False          → ""
        root=`E:\\A`, unit=`E:\\A`, is_loose=True                 → ""
        root=`E:\\A`, unit=`E:\\A\\4.24`, is_loose=True           → "4.24"
    """
    parts = _relative_parts(unit_path, root_path)
    if parts is None:
        return ""
    if is_loose:
        return " / ".join(parts)
    if len(parts) <= 1:
        return ""
    return " / ".join(parts[:-1])


def compute_file_sub_dir(file_path: str, unit_path: str) -> str:
    """计算文件相对于所属单元目录的子目录路径（统一用 `/` 分隔，直连文件返回 `""`）。"""
    parts = _relative_parts(file_path, unit_path)
    if not parts or len(parts) <= 1:
        return ""
    return PurePosixPath(*parts[:-1]).as_posix()


def build_file_subdir_groups(file_paths: Sequence[str], unit_path: str) -> list[dict]:
    """按文件相对子目录聚合计数，供桌面端与 Web 端渲染「子目录筛选胶囊」。

    返回:
        [{"key": "", "label": "本目录", "count": N}, {"key": "P", "label": "P", "count": M}, ...]
    """
    counts: dict[str, int] = {}
    for fp in file_paths:
        sub = compute_file_sub_dir(fp, unit_path)
        counts[sub] = counts.get(sub, 0) + 1
    if not counts:
        return []
    keys = sorted(counts.keys(), key=lambda k: (0 if k == "" else 1, _natural_sort_key(k)))
    return [
        {
            "key": k,
            "label": "本目录" if k == "" else k,
            "count": counts[k],
        }
        for k in keys
    ]


# ============================================================
# 多级分类树数据结构
# ============================================================

@dataclass
class UnitSummary:
    """树中挂载的资源单元摘要（纯值对象）。"""

    id: int
    name: str
    path: str
    file_count: int = 0
    total_size: int = 0
    is_manual: bool = False
    is_loose: bool = False
    is_starred: bool = False
    status: str = "active"
    library_root_id: Optional[int] = None
    library_root_name: Optional[str] = None
    cover_file_id: Optional[int] = None
    cover_path: Optional[str] = None
    created_at: Optional[str] = None
    content_modified_at: Optional[str] = None
    relative_dir: str = ""
    rule_type: Optional[str] = None
    volume_present: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "file_count": self.file_count,
            "total_size": self.total_size,
            "is_manual": self.is_manual,
            "is_loose": self.is_loose,
            "is_starred": self.is_starred,
            "status": self.status,
            "library_root_id": self.library_root_id,
            "library_root_name": self.library_root_name,
            "cover_file_id": self.cover_file_id,
            "created_at": self.created_at,
            "content_modified_at": self.content_modified_at,
            "relative_dir": self.relative_dir,
            "rule_type": self.rule_type,
            "volume_present": self.volume_present,
        }


@dataclass
class CategoryNode:
    """中间分类目录节点（可折叠单链套娃目录）。"""

    name: str
    display_name: str
    path: str
    relative_path: str
    library_root_id: int
    folded_paths: list[str] = field(default_factory=list)
    rule_type: Optional[str] = None
    categories: list["CategoryNode"] = field(default_factory=list)
    units: list[UnitSummary] = field(default_factory=list)
    unit_count: int = 0
    total_files: int = 0
    total_size: int = 0
    starred_count: int = 0
    cover_file_id: Optional[int] = None
    volume_present: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "path": self.path,
            "relative_path": self.relative_path,
            "library_root_id": self.library_root_id,
            "folded_paths": list(self.folded_paths),
            "rule_type": self.rule_type,
            "unit_count": self.unit_count,
            "total_files": self.total_files,
            "total_size": self.total_size,
            "starred_count": self.starred_count,
            "cover_file_id": self.cover_file_id,
            "volume_present": self.volume_present,
            "categories": [c.to_dict() for c in self.categories],
            "units": [u.to_dict() for u in self.units],
        }


@dataclass
class RootTree:
    """单个媒体库根目录的完整多级分类树。"""

    id: int
    name: str
    path: str
    enabled: bool = True
    volume_present: bool = True
    rule_type: Optional[str] = None
    categories: list[CategoryNode] = field(default_factory=list)
    units: list[UnitSummary] = field(default_factory=list)
    unit_count: int = 0
    total_files: int = 0
    total_size: int = 0
    starred_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "enabled": self.enabled,
            "volume_present": self.volume_present,
            "rule_type": self.rule_type,
            "unit_count": self.unit_count,
            "total_files": self.total_files,
            "total_size": self.total_size,
            "starred_count": self.starred_count,
            "categories": [c.to_dict() for c in self.categories],
            "units": [u.to_dict() for u in self.units],
        }


def _collapse_category_node(node: CategoryNode) -> CategoryNode:
    """递归折叠单链套娃分类节点（无直属单元、仅 1 子分类、无人工规则锚定）。"""
    node.categories = [_collapse_category_node(ch) for ch in node.categories]
    while (
        not node.units
        and len(node.categories) == 1
        and node.rule_type is None
    ):
        child = node.categories[0]
        node = CategoryNode(
            name=child.name,
            display_name=f"{node.display_name} / {child.display_name}",
            path=child.path,
            relative_path=child.relative_path,
            library_root_id=node.library_root_id,
            folded_paths=node.folded_paths + child.folded_paths,
            rule_type=child.rule_type,
            categories=child.categories,
            units=child.units,
            volume_present=node.volume_present,
        )
    return node


def _aggregate_category(node: CategoryNode) -> None:
    """自底向上聚合分类节点的数量、大小、星标数与默认封面。"""
    unit_count = len(node.units)
    total_files = sum(int(u.file_count or 0) for u in node.units)
    total_size = sum(int(u.total_size or 0) for u in node.units)
    starred = sum(1 for u in node.units if u.is_starred)
    cover = next((u.cover_file_id for u in node.units if u.cover_file_id), None)

    for ch in node.categories:
        _aggregate_category(ch)
        unit_count += ch.unit_count
        total_files += ch.total_files
        total_size += ch.total_size
        starred += ch.starred_count
        if cover is None and ch.cover_file_id is not None:
            cover = ch.cover_file_id

    node.unit_count = unit_count
    node.total_files = total_files
    node.total_size = total_size
    node.starred_count = starred
    node.cover_file_id = cover


def build_library_trees(
    roots: Sequence[Mapping[str, Any]],
    units: Sequence[UnitSummary],
    folder_rules: Optional[Mapping[str, str]] = None,
) -> list[RootTree]:
    """根据根目录列表、活跃单元列表和人工规则构建折叠后的多级分类树。

    参数:
        roots: [{'id': int, 'path': str, 'name': str?, 'enabled': bool?}, ...]
        units: UnitSummary 列表（调用方负责预填充 cover_file_id / created_at 等）
        folder_rules: {folder_path: rule_type} 映射
    """
    rules_norm: dict[str, str] = {
        _norm_key(p): r for p, r in (folder_rules or {}).items()
    }

    units_by_root: dict[int, list[UnitSummary]] = {}
    for u in units:
        if u.library_root_id is not None:
            units_by_root.setdefault(u.library_root_id, []).append(u)

    trees: list[RootTree] = []
    for root in roots:
        root_id = int(root["id"])
        root_path = str(root["path"])
        root_name = str(root.get("name") or Path(root_path).name or root_path)
        root_vol_present = bool(root.get("volume_present", True))
        root_rule = rules_norm.get(_norm_key(root_path))
        root_units: list[UnitSummary] = []
        cat_map: dict[tuple[str, ...], CategoryNode] = {}
        root_cat_keys: list[tuple[str, ...]] = []

        def _ensure_category(parts: tuple[str, ...]) -> CategoryNode:
            if parts in cat_map:
                return cat_map[parts]
            cat_path = str(Path(root_path).joinpath(*parts))
            node = CategoryNode(
                name=parts[-1],
                display_name=parts[-1],
                path=cat_path,
                relative_path=" / ".join(parts),
                library_root_id=root_id,
                folded_paths=[cat_path],
                rule_type=rules_norm.get(_norm_key(cat_path)),
                volume_present=root_vol_present,
            )
            cat_map[parts] = node
            if len(parts) == 1:
                root_cat_keys.append(parts)
            else:
                parent = _ensure_category(parts[:-1])
                parent.categories.append(node)
            return node

        for u in units_by_root.get(root_id, ()):
            u_rule = rules_norm.get(_norm_key(u.path))
            if u_rule is not None:
                u.rule_type = u_rule
            parts = _relative_parts(u.path, root_path)
            if parts is None:
                u.relative_dir = ""
                root_units.append(u)
                continue
            if u.is_loose:
                cat_parts = tuple(parts)
            else:
                cat_parts = tuple(parts[:-1])
            u.relative_dir = " / ".join(cat_parts)
            if not cat_parts:
                root_units.append(u)
            else:
                _ensure_category(cat_parts).units.append(u)

        # 折叠单链套娃中间目录并按名称自然排序
        root_cats = [
            _collapse_category_node(cat_map[k]) for k in root_cat_keys
        ]
        root_cats.sort(key=lambda c: _natural_sort_key(c.display_name))
        for cat in root_cats:
            _aggregate_category(cat)
            _sort_category_tree(cat)

        root_units.sort(
            key=lambda u: (0 if u.is_starred else 1, _natural_sort_key(u.name))
        )

        unit_count = len(root_units) + sum(c.unit_count for c in root_cats)
        total_files = sum(int(u.file_count or 0) for u in root_units) + sum(
            c.total_files for c in root_cats
        )
        total_size = sum(int(u.total_size or 0) for u in root_units) + sum(
            c.total_size for c in root_cats
        )
        starred_count = sum(1 for u in root_units if u.is_starred) + sum(
            c.starred_count for c in root_cats
        )

        trees.append(RootTree(
            id=root_id,
            name=root_name,
            path=root_path,
            enabled=bool(root.get("enabled", True)),
            volume_present=root_vol_present,
            rule_type=root_rule,
            categories=root_cats,
            units=root_units,
            unit_count=unit_count,
            total_files=total_files,
            total_size=total_size,
            starred_count=starred_count,
        ))

    return trees


def _sort_category_tree(node: CategoryNode) -> None:
    node.categories.sort(key=lambda c: _natural_sort_key(c.display_name))
    node.units.sort(
        key=lambda u: (0 if u.is_starred else 1, _natural_sort_key(u.name))
    )
    for ch in node.categories:
        _sort_category_tree(ch)
