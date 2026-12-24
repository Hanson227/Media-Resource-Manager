# -*- coding: utf-8 -*-
"""
文件夹扫描器 —— 递归遍历媒体库根目录，智能识别资源单元。

资源单元判定规则（自底向上整树决策）:
    1. 跳过隐藏目录、排除列表、符号链接/Junction、软件内部数据根与转码缓存。
    2. 若目录命中人工规则（folder_rules）：
       - force_unit      → 强制作为整单元（吸纳其下子目录，更深层显式 force_unit 除外）
       - force_container → 强制作为分类目录（不吸纳子目录；直连文件单独成散落单元）
    3. 自动判定（宁缺毋滥）：
       - 叶子目录（即使只有 1 个媒体文件）→ 独立单元
       - 根目录绝不吞并子目录；其直连文件单独成 is_loose=True 散落单元
       - 仅含 1 个有媒体子目录时：若本层有直连文件，或子目录是分桶/通用壳/名含关系 → 吸收；否则留给子目录
       - 含 ≥2 个有媒体子目录时：仅当父名非合集词，且所有子目录均为明确语义分桶名或同前缀分卷 → 合并回父单元
    4. is_loose=True 的散落单元只非递归收集本层直连文件，绝不吞并子目录。
"""

import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, FrozenSet, Mapping, Optional, Sequence

from app.core.exceptions import AccessDeniedError, ScanError
from app.utils.constants import FolderRuleType
from app.utils.file_helpers import normalize_path
from app.utils.media_types import get_media_type, is_media_file

logger = logging.getLogger(__name__)

# 保留常量导出，兼容既有测试与外部引用（新算法不再跳过单文件叶子目录）
MIN_FILES_FOR_LEAF_UNIT = 1
MIN_DIRECT_MEDIA_FOR_CONTAINER = 2

_AUTO_SKIP_DIRNAMES = frozenset({"transcode_cache"})
"""无论位于哪一层都自动跳过的软件内部缓存目录名（小写比较）。"""

# ---- 语义分桶与分卷正则（稳健策略：宁缺毋滥）----
_BUCKET_EN_RE = re.compile(
    r"^(?:p|v|sp|yt|vid|vids|video|videos|pic|pics|photo|photos|img|imgs|image|images|"
    r"mov|mp4|jpg|raw|hd|4k|part|cd|disc|vol|ep|ps\s*images?|telegram[-_\s]?\d+|"
    r"bonus|extras?|bts|clips?|stills?|sets?)(?:[\s_\-\(\[]*\d{1,2}[\)\]]?)?$",
    re.IGNORECASE,
)

_BUCKET_ZH_CORE = (
    "图片", "照片", "视频", "生活照", "私照", "私密照", "私密照片", "私秘照",
    "原片", "原图", "原档", "底片", "精修", "聊天记录", "截图", "花絮", "正片",
    "补充", "预览", "封面", "全景", "颜色", "高清", "无水印", "完整版", "未删减",
    "口", "后入", "女上", "足交", "颜射", "内射", "自慰", "露脸", "特写", "第一视角",
)
_BUCKET_ZH_RE = re.compile(
    r"^(?:" + "|".join(re.escape(w) for w in _BUCKET_ZH_CORE) + r")"
    r"(?:[+、&\s_-]*(?:" + "|".join(re.escape(w) for w in _BUCKET_ZH_CORE) + r"))*"
    r"(?:[\s_\-\(\[]*\d{1,2}[\)\]]?)?$"
)
_BUCKET_DERIVED_SUFFIXES = (
    "聊天记录", "生活照", "私照", "私密照", "私秘照", "私密照片", "视频", "原片",
)
_GENERIC_WRAPPER_RE = re.compile(
    r"^(?:新建文件夹|新建相册|未命名|new\s*folder|untitled|\d{1,4})(?:\s*\(\d+\)|\s+\d+)?$",
    re.IGNORECASE,
)
_COLLECTION_PARENT_RE = re.compile(
    r"(?:精选\s*\d+|系列整理|\d+\s*位|\d+\s*所|多位|合集|总集|分类)",
    re.IGNORECASE,
)
# 支持尾部卷号及其后紧跟的闭合书名号/引号（如 `《公主裙私房 大一学妹与青花瓷(上)》` 与 `yule888 (1)`）
_PART_SUFFIX_RE = re.compile(
    r"(?:[\s_\-]*[\(（【\[]?\s*(?:上|下|中|前|后|part\s*\d+|p\d+|\d{1,2})\s*[\)）】\]]?)[\s》」』”\"]*$",
    re.IGNORECASE,
)


def is_semantic_bucket_name(name: str, parent_name: str = "") -> bool:
    """判断子目录名是否为明确的媒体内容分桶名（如 P/V、生活照/私密照片、口/全景）。"""
    s = (name or "").strip()
    if not s:
        return False
    if _BUCKET_EN_RE.match(s) or _BUCKET_ZH_RE.match(s):
        return True
    if parent_name:
        parent_low = parent_name.strip().lower()
        for suf in _BUCKET_DERIVED_SUFFIXES:
            if s.endswith(suf) and len(s) > len(suf):
                prefix = s[:-len(suf)].strip().lower()
                if prefix and prefix in parent_low:
                    return True
    return False


def are_paired_parts(names: Sequence[str], parent_name: str = "") -> bool:
    """判断一组兄弟子目录是否为同一作品的成对分卷（如 (上)/(下)、(1)/(2)）。

    父目录含多人合集词时直接返回 False；去掉尾部卷号后必须共享长度 >= 3 的相同前缀。
    """
    if len(names) < 2 or (parent_name and _COLLECTION_PARENT_RE.search(parent_name)):
        return False
    bases: list[str] = []
    for raw in names:
        s = (raw or "").strip()
        m = _PART_SUFFIX_RE.search(s)
        if not m:
            return False
        base = s[:m.start()].rstrip(" _-([{（【《")
        if len(base) < 3:
            return False
        bases.append(base.lower())
    return len(set(bases)) == 1


def _is_link_or_junction(path: Path) -> bool:
    """判断路径是否为符号链接或 Windows NTFS 目录联接（Junction）。"""
    try:
        if os.path.islink(path):
            return True
        is_junction = getattr(os, "isjunction", None)
        if is_junction is not None and is_junction(path):
            return True
        if os.name == "nt":
            st = os.lstat(path)
            attrs = getattr(st, "st_file_attributes", 0)
            return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return False
    return False


# ============================================================
# 不可变结果类型
# ============================================================

@dataclass(frozen=True)
class DiscoveredFile:
    """扫描发现的单个媒体文件。"""

    path: Path
    """文件绝对路径。"""

    filename: str
    """文件名（含扩展名）。"""

    extension: str
    """小写扩展名。"""

    media_type: str
    """'image' 或 'video'。"""

    size_bytes: int
    """文件字节数。"""

    mtime: float
    """文件修改时间戳（stat.st_mtime，用于聚合单元内容真实日期）。"""

    relative_to_root: Path
    """相对于媒体库根目录的路径（用于显示）。"""


@dataclass(frozen=True)
class ResourceUnit:
    """一个资源单元（包含媒体文件的文件夹）。"""

    path: Path
    """文件夹绝对路径。"""

    name: str
    """文件夹名称。"""

    files: tuple
    """该单元内包含的媒体文件（不可变元组）。"""

    is_leaf: bool
    """是否为叶子单元（子文件夹中无媒体文件）。"""

    parent_root: Path
    """所属媒体库根目录。"""

    is_loose: bool = False
    """是否为本层直连散落文件单元（非递归收集，删除时严禁删目录）。"""

    @property
    def file_count(self) -> int:
        """该单元内媒体文件数量。"""
        return len(self.files)

    @property
    def total_size(self) -> int:
        """该单元内所有文件的总大小（字节）。"""
        return sum(f.size_bytes for f in self.files)

    @property
    def latest_mtime(self) -> Optional[float]:
        """该单元内所有文件的最新修改时间戳（无文件时为 None）。"""
        return max((f.mtime for f in self.files), default=None)


@dataclass(frozen=True)
class ScanResult:
    """一次完整扫描的结果。"""

    root_path: Path
    """扫描的媒体库根目录。"""

    units: tuple
    """所有检测到的资源单元（不可变元组）。"""

    total_files: int
    """总文件数。"""

    total_size_bytes: int
    """总文件大小（字节）。"""

    errors: tuple
    """扫描错误列表（不可变元组）。"""


# ============================================================
# 扫描器
# ============================================================

class MediaScanner:
    """文件夹扫描器，自动智能识别资源单元并支持人工规则覆盖。"""

    def __init__(
        self,
        extensions: FrozenSet[str],
        exclude_patterns: FrozenSet[str],
        progress_callback: Optional[Callable[[int, int], None]] = None,
        folder_rules: Optional[Mapping[Path | str, str]] = None,
        exclude_paths: Optional[FrozenSet[Path] | Sequence[Path | str]] = None,
        data_root_marker: str = ".media_manager_data.json",
    ) -> None:
        self._extensions = extensions
        self._exclude_patterns = exclude_patterns
        self._case_insensitive = (os.name == "nt")
        self._exclude_patterns_norm = frozenset(
            p.casefold() if self._case_insensitive else p
            for p in exclude_patterns
        )
        self._progress_callback = progress_callback
        self._cancelled = False
        self._data_root_marker = (data_root_marker or "").strip()

        self._rules_map: dict[str, str] = {}
        if folder_rules:
            for k, v in folder_rules.items():
                norm_key = self._path_key(Path(k))
                if norm_key and v in (
                    FolderRuleType.FORCE_UNIT.value,
                    FolderRuleType.FORCE_CONTAINER.value,
                ):
                    self._rules_map[norm_key] = v

        self._exclude_paths_norm: set[str] = set()
        if exclude_paths:
            for p in exclude_paths:
                if p:
                    self._exclude_paths_norm.add(self._path_key(Path(p)))

    def _path_key(self, path: Path) -> str:
        """规范化路径比较键（Windows 下大小写不敏感）。"""
        text = str(normalize_path(path)).rstrip("\\/")
        if not text:
            text = str(normalize_path(path))
        return text.casefold() if self._case_insensitive else text

    def _get_rule(self, path: Path) -> Optional[str]:
        return self._rules_map.get(self._path_key(path))

    def _is_auto_skipped_dir(self, path: Path, root: Path) -> bool:
        """判断非根目录是否属于软件内部数据根、显式排除路径或转码缓存目录。"""
        if self._path_key(path) == self._path_key(root):
            return False
        if self._path_key(path) in self._exclude_paths_norm:
            return True
        if path.name.lower() in _AUTO_SKIP_DIRNAMES:
            return True
        if self._data_root_marker:
            try:
                if (path / self._data_root_marker).is_file():
                    return True
            except OSError:
                pass
        return False

    def cancel(self) -> None:
        """取消当前扫描。"""
        self._cancelled = True

    def _reset_cancel(self) -> None:
        """重置取消状态，允许实例复用。"""
        self._cancelled = False

    def scan_root(self, root_path: Path) -> ScanResult:
        """扫描单个媒体库根目录。"""
        root_path = normalize_path(root_path)
        if not root_path.exists():
            raise ScanError(f"目录不存在: {root_path}")
        if not root_path.is_dir():
            raise ScanError(f"路径不是目录: {root_path}")

        # 第一步：自底向上整树决策，得到 [(unit_path, is_loose), ...]
        try:
            unit_specs = self._find_resource_unit_specs(root_path)
        except PermissionError as e:
            raise AccessDeniedError(str(root_path)) from e

        # 第二步：按整单元（递归）或散落单元（仅本层）收集媒体文件
        errors: list[str] = []
        total_files = 0
        total_size = 0
        units: list[ResourceUnit] = []
        unit_path_set = {p for p, _ in unit_specs}

        for i, (unit_path, is_loose) in enumerate(unit_specs):
            if self._cancelled:
                break

            try:
                files_in_unit = self._collect_files_in_dir(
                    unit_path, root_path, unit_path_set, is_loose=is_loose,
                )
                if files_in_unit:
                    is_leaf = True if is_loose else self._is_leaf_unit(unit_path)
                    unit = ResourceUnit(
                        path=unit_path,
                        name=unit_path.name or unit_path.stem or str(unit_path),
                        files=tuple(files_in_unit),
                        is_leaf=is_leaf,
                        parent_root=root_path,
                        is_loose=bool(is_loose),
                    )
                    units.append(unit)
                    total_files += len(files_in_unit)
                    total_size += unit.total_size

            except PermissionError:
                errors.append(f"无权限读取: {unit_path}")

            if self._progress_callback:
                self._progress_callback(i + 1, len(unit_specs))

        result = ScanResult(
            root_path=root_path,
            units=tuple(units),
            total_files=total_files,
            total_size_bytes=total_size,
            errors=tuple(errors),
        )
        logger.info(f"扫描完成: {root_path} → {len(units)} 个资源单元, {total_files} 个文件")
        return result

    def scan_roots(self, root_paths: list[Path]) -> list[ScanResult]:
        """扫描多个媒体库根目录。"""
        results: list[ScanResult] = []
        for path in root_paths:
            try:
                result = self.scan_root(path)
                results.append(result)
            except (ScanError, AccessDeniedError) as e:
                logger.error(f"扫描失败: {path} - {e}")
                results.append(ScanResult(
                    root_path=path,
                    units=(),
                    total_files=0,
                    total_size_bytes=0,
                    errors=(str(e),),
                ))
        return results

    # ============================================================
    # 内部方法
    # ============================================================

    def _is_excluded_name(self, name: str) -> bool:
        """判断目录/文件名是否属于隐藏或排除列表（Windows 大小写不敏感）。"""
        if name.startswith('.'):
            return True
        key = name.casefold() if self._case_insensitive else name
        return key in self._exclude_patterns_norm

    def _filter_dirnames(
        self, dirnames: list[str], parent: Optional[Path] = None,
        root: Optional[Path] = None,
    ) -> list[str]:
        """过滤排除列表、隐藏目录、链接/Junction 与软件内部数据/缓存目录。"""
        result: list[str] = []
        for d in dirnames:
            if self._is_excluded_name(d):
                continue
            if parent is not None:
                child = parent / d
                if _is_link_or_junction(child):
                    continue
                if root is not None and self._is_auto_skipped_dir(child, root):
                    continue
            result.append(d)
        return result

    def _find_resource_units(self, root: Path) -> list[Path]:
        """兼容旧调用签名：仅返回识别到的单元路径列表。"""
        return [p for p, _ in self._find_resource_unit_specs(root)]

    def _find_resource_unit_specs(self, root: Path) -> list[tuple[Path, bool]]:
        """自底向上整树决策，返回按路径排序的 [(unit_path, is_loose), ...]。"""
        children_map: dict[Path, list[Path]] = {}
        direct_media_count: dict[Path, int] = {}

        for dirpath, dirnames, filenames in os.walk(str(root), topdown=True):
            current = Path(dirpath)
            if current != root and (
                self._is_excluded_name(current.name)
                or self._is_auto_skipped_dir(current, root)
            ):
                dirnames[:] = []
                continue
            dirnames[:] = sorted(self._filter_dirnames(dirnames, current, root))
            children_map[current] = [current / d for d in dirnames]
            direct_media_count[current] = sum(
                1 for f in filenames
                if is_media_file(current / f, self._extensions)
            )

        if root not in children_map:
            return []

        # 迭代后序遍历，避免超深目录触及 Python 递归栈上限
        post_order: list[Path] = []
        stack: list[tuple[Path, bool]] = [(root, False)]
        while stack:
            node, visited = stack.pop()
            if node not in children_map:
                continue
            if visited:
                post_order.append(node)
            else:
                stack.append((node, True))
                for ch in reversed(children_map[node]):
                    if ch in children_map:
                        stack.append((ch, False))

        subtree_media: dict[Path, int] = {}
        decision: dict[Path, str] = {}  # 'empty' | 'unit' | 'container'

        for d in post_order:
            media_children = [
                c for c in children_map[d] if subtree_media.get(c, 0) > 0
            ]
            dm = direct_media_count.get(d, 0)
            total_m = dm + sum(subtree_media[c] for c in media_children)
            subtree_media[d] = total_m

            if total_m == 0:
                decision[d] = "empty"
                continue

            rule = self._get_rule(d)
            if rule == FolderRuleType.FORCE_UNIT.value:
                decision[d] = "unit"
                continue
            if rule == FolderRuleType.FORCE_CONTAINER.value:
                decision[d] = "container"
                continue

            # 叶子目录（即使仅 1 个文件）独立成单元
            if not media_children:
                decision[d] = "unit"
                continue

            # 根目录绝不吞并子目录；直连文件在收集阶段独立成散落单元
            if d == root:
                decision[d] = "container"
                continue

            if len(media_children) == 1:
                c = media_children[0]
                if decision[c] == "unit":
                    c_name = c.name.strip()
                    d_name = d.name.strip()
                    c_is_wrapper = (
                        is_semantic_bucket_name(c_name, d_name)
                        or bool(_GENERIC_WRAPPER_RE.match(c_name))
                        or (len(c_name) >= 2 and c_name.lower() in d_name.lower())
                        or (len(d_name) >= 2 and d_name.lower() in c_name.lower())
                    )
                    if dm > 0 or c_is_wrapper:
                        decision[d] = "unit"
                        continue
                decision[d] = "container"
                continue

            # ≥2 个含媒体子目录：稳健语义分桶或同前缀成对分卷才合并
            all_child_units = all(decision[c] == "unit" for c in media_children)
            if all_child_units and not _COLLECTION_PARENT_RE.search(d.name):
                child_names = [c.name for c in media_children]
                all_buckets = all(
                    is_semantic_bucket_name(cn, d.name) for cn in child_names
                )
                paired = are_paired_parts(child_names, d.name)
                if all_buckets or paired:
                    decision[d] = "unit"
                    continue
            decision[d] = "container"

        # 自顶向下收集最终单元列表
        specs: list[tuple[Path, bool]] = []

        def _collect_nested_forced_units(node: Path) -> None:
            """若某 force_unit 目录内另有更深层显式规则，把子规则也独立产出。"""
            for ch in children_map.get(node, ()):
                if subtree_media.get(ch, 0) <= 0:
                    continue
                if self._get_rule(ch) == FolderRuleType.FORCE_UNIT.value:
                    specs.append((ch, False))
                    _collect_nested_forced_units(ch)
                else:
                    _collect_nested_forced_units(ch)

        def _walk_collect(d: Path) -> None:
            dec = decision.get(d, "empty")
            if dec == "empty":
                return
            if dec == "unit":
                specs.append((d, False))
                _collect_nested_forced_units(d)
                return
            # container：若本层有直连文件，仅把直连文件产出为 is_loose=True 散落单元
            if direct_media_count.get(d, 0) > 0:
                specs.append((d, True))
            for ch in children_map.get(d, ()):
                if ch in decision:
                    _walk_collect(ch)

        _walk_collect(root)
        return sorted(specs, key=lambda item: str(item[0]))

    def _collect_files_in_dir(
        self,
        directory: Path,
        root: Path,
        unit_paths: set[Path] | None = None,
        *,
        is_loose: bool = False,
    ) -> list[DiscoveredFile]:
        """收集目录内的媒体文件。

        参数:
            directory: 资源单元目录路径。
            root: 媒体库根目录（用于计算相对路径）。
            unit_paths: 其他独立单元路径集合，递归时会跳过。
            is_loose: True 时仅收集 directory 本层直连文件，绝不递归子目录。
        """
        discovered: list[DiscoveredFile] = []
        if unit_paths is None:
            unit_paths = set()

        def _add_file(entry: Path) -> None:
            if not is_media_file(entry, self._extensions):
                return
            try:
                relative = entry.relative_to(root)
            except ValueError:
                return
            try:
                st = entry.stat()
                if st.st_size == 0:
                    return
                mt = get_media_type(entry.suffix)
                media_type = mt.value if mt else "unknown"
                discovered.append(DiscoveredFile(
                    path=entry,
                    filename=entry.name,
                    extension=entry.suffix.lower(),
                    media_type=media_type,
                    size_bytes=st.st_size,
                    mtime=st.st_mtime,
                    relative_to_root=relative,
                ))
            except OSError:
                pass

        if is_loose:
            try:
                for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
                    if entry.is_file():
                        _add_file(entry)
            except PermissionError:
                raise
            return discovered

        try:
            for dirpath, dirnames, filenames in os.walk(str(directory), topdown=True):
                current = Path(dirpath)
                dirnames[:] = self._filter_dirnames(dirnames, current, root)
                dirnames[:] = [
                    d for d in dirnames
                    if (current / d) not in unit_paths
                ]
                for fname in filenames:
                    _add_file(current / fname)
        except PermissionError:
            raise

        return discovered

    def _is_leaf_unit(self, unit_path: Path) -> bool:
        """判断该资源单元是否为叶子单元（子文件夹中无媒体文件）。"""
        for dirpath, dirnames, filenames in os.walk(str(unit_path)):
            current = Path(dirpath)
            dirnames[:] = self._filter_dirnames(dirnames, current)
            if current == unit_path:
                continue
            if any(
                is_media_file(current / f, self._extensions)
                for f in filenames
            ):
                return False
        return True
