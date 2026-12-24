# -*- coding: utf-8 -*-
"""查重对比详情组件 —— 同时供查重主页面内嵌视图与兼容弹窗复用。

对齐 Web 端 DedupDetailPage 全部核心能力：
  - 头部摘要、分级分数、可点击单元名直达「单元」页
  - 子集重复 / 旧规则 / 疑似相关 / 同演员 四类条件警示
  - 处置动作对齐 Web 端（合并文件夹 / 保留 A / 保留 B / 白名单 / 暂时忽略）
  - 匹配文件并排双缩略图对比（异步加载 + 点击调起 QuickLookPreviewDialog）
  - 同演员线索可折叠区（纯同演员默认展开；含「多帧吻合 N 帧」徽章）
  - 两侧独有文件多选管理（后台调用 unit_service.delete_file(mode='trash')）
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from config import AppConfig
from app.core.dedup_engine import UnitComparisonResult
from app.db import queries as q
from app.db.engine import DatabaseManager
from app.db.models import MediaFile
from app.services import unit_service
from app.ui.dedup.merge_dialog import DedupMergeDialog
from app.ui.dedup.thumb_loader import DedupThumbLoader
from app.utils.constants import DEDUP_RESULT_VERSION, EvidenceKind, MatchLevel, MatchType
from app.utils.file_helpers import format_size

logger = logging.getLogger(__name__)

_TYPE_LABELS = {
    "md5": "MD5 精确",
    "video": "视频帧",
    "phash": "pHash 相似",
    "dhash": "dHash 相似",
    "face": "人脸相似",
}

_RESOLUTION_LABELS = {
    "keep_a": "保留 A",
    "keep_b": "保留 B",
    "whitelist": "已加入白名单",
    "ignore": "已忽略",
    "merge": "已合并",
}


class _BatchTrashWorker(QThread):
    """后台逐个调用 unit_service.delete_file(mode='trash') 移至回收站。"""

    finished = Signal(list, list)

    def __init__(self, file_ids: list[int], config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._file_ids = list(dict.fromkeys(file_ids))
        self._config = config

    def run(self) -> None:
        deleted: list[int] = []
        failed: list[tuple[int, str]] = []
        for fid in self._file_ids:
            try:
                res = unit_service.delete_file(fid, mode="trash", config=self._config)
                if res.ok:
                    deleted.append(fid)
                else:
                    failed.append((fid, res.message))
            except Exception as e:  # noqa: BLE001
                logger.error(f"删除独有文件失败 file_id={fid}: {e}", exc_info=True)
                failed.append((fid, str(e)))
        self.finished.emit(deleted, failed)


class _ClickableThumbLabel(QLabel):
    """支持点击触发预览的缩略图标签。"""

    clicked = Signal()

    def __init__(self, width: int, height: int, placeholder: str, parent=None) -> None:
        super().__init__(placeholder, parent)
        self.setFixedSize(width, height)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setObjectName("dedupThumb")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setScaledContents(False)
        self._thumb_w = width
        self._thumb_h = height

    def set_pixmap_path(self, path: str) -> None:
        pix = QPixmap(path)
        if pix.isNull():
            return
        scaled = pix.scaled(
            self._thumb_w - 4,
            self._thumb_h - 4,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.setPixmap(scaled)
        self.setText("")

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


def _is_row_stale(dr, files_a: int, files_b: int) -> bool:
    if int(getattr(dr, "computed_version", 0) or 0) < DEDUP_RESULT_VERSION:
        return True
    min_files = max(0, min(files_a, files_b))
    return int(getattr(dr, "match_count", 0) or 0) > min_files


def _load_detail_from_db(result_id: int) -> tuple[Optional[dict], dict[int, int]]:
    """一次性从数据库读取完整查重详情（匹配对 + 人脸线索 + 两侧独有文件 + 封面帧）。"""
    with DatabaseManager.session() as session:
        dr = q.get_dedup_by_id(session, result_id)
        if not dr:
            return None, {}
        ua = q.get_unit_by_id(session, dr.unit_a_id)
        ub = q.get_unit_by_id(session, dr.unit_b_id)
        matches = q.get_file_matches_for_result(session, result_id)
        files_a_rows = q.get_files_by_unit(session, dr.unit_a_id)
        files_b_rows = q.get_files_by_unit(session, dr.unit_b_id)

        file_map: dict[int, dict] = {}
        for f in list(files_a_rows) + list(files_b_rows):
            file_map[f.id] = {
                "id": f.id,
                "filename": f.filename,
                "path": f.path or "",
                "media_type": f.media_type or "image",
                "size_bytes": int(f.size_bytes or 0),
            }

        # 补充可能已不在原单元列表里的 match 引用文件
        missing_ids = [
            fid for fm in matches for fid in (fm.file_a_id, fm.file_b_id)
            if fid not in file_map
        ]
        if missing_ids:
            for f in session.query(MediaFile).filter(MediaFile.id.in_(missing_ids)).all():
                file_map[f.id] = {
                    "id": f.id,
                    "filename": f.filename,
                    "path": f.path or "",
                    "media_type": f.media_type or "image",
                    "size_bytes": int(f.size_bytes or 0),
                }

        counted_matches: list[dict] = []
        face_hints: list[dict] = []
        match_counts: dict[str, int] = {}
        matched_a: set[int] = set()
        matched_b: set[int] = set()

        for fm in matches:
            fa = file_map.get(fm.file_a_id) or {
                "id": fm.file_a_id, "filename": f"#{fm.file_a_id}",
                "path": "", "media_type": "image", "size_bytes": 0,
            }
            fb = file_map.get(fm.file_b_id) or {
                "id": fm.file_b_id, "filename": f"#{fm.file_b_id}",
                "path": "", "media_type": "image", "size_bytes": 0,
            }
            entry = {
                "id": fm.id,
                "file_a_id": fm.file_a_id,
                "file_b_id": fm.file_b_id,
                "file_a_name": fa["filename"],
                "file_b_name": fb["filename"],
                "file_a_path": fa["path"],
                "file_b_path": fb["path"],
                "file_a_type": fa["media_type"],
                "file_b_type": fb["media_type"],
                "file_a_size": fa["size_bytes"],
                "file_b_size": fb["size_bytes"],
                "match_type": fm.match_type,
                "similarity_score": float(fm.similarity_score or 0.0),
                "frame_support": int(fm.frame_support or 1),
            }
            if fm.match_type == MatchType.FACE.value:
                face_hints.append(entry)
            else:
                counted_matches.append(entry)
                matched_a.add(fm.file_a_id)
                matched_b.add(fm.file_b_id)
                match_counts[fm.match_type] = match_counts.get(fm.match_type, 0) + 1

        unmatched_a = [
            file_map[f.id] for f in files_a_rows if f.id not in (matched_a | matched_b)
        ]
        unmatched_b = [
            file_map[f.id] for f in files_b_rows if f.id not in (matched_a | matched_b)
        ]

        total_a = int(dr.total_files_a or (ua.file_count if ua else 0) or len(files_a_rows))
        total_b = int(dr.total_files_b or (ub.file_count if ub else 0) or len(files_b_rows))
        min_f = max(1, min(total_a, total_b))
        mc = int(dr.match_count or len(counted_matches))

        video_ids = [
            fid for fid, info in file_map.items() if info["media_type"] == "video"
        ]
        preferred_ms_map = (
            q.get_best_face_frame_ms_map(session, video_ids) if video_ids else {}
        )

        detail = {
            "id": dr.id,
            "unit_a": {"id": dr.unit_a_id, "name": ua.name if ua else f"单元 {dr.unit_a_id}"},
            "unit_b": {"id": dr.unit_b_id, "name": ub.name if ub else f"单元 {dr.unit_b_id}"},
            "similarity_score": float(dr.similarity_score or 0.0),
            "overlap_ratio": mc / min_f,
            "match_count": mc,
            "total_files_a": total_a,
            "total_files_b": total_b,
            "match_level": dr.match_level or MatchLevel.DUPLICATE.value,
            "evidence_kind": dr.evidence_kind or EvidenceKind.FILE.value,
            "match_counts": match_counts,
            "stale": _is_row_stale(dr, total_a, total_b),
            "is_resolved": bool(dr.is_resolved),
            "resolution": dr.resolution or "",
            "counted_matches": counted_matches,
            "face_hints": face_hints,
            "unmatched_a": unmatched_a,
            "unmatched_b": unmatched_b,
        }
        return detail, preferred_ms_map


def _build_detail_from_comparison(
    result: UnitComparisonResult,
) -> tuple[dict, dict[int, int]]:
    """由内存 UnitComparisonResult 构造详情（兼容无持久化记录场景）。"""
    file_map: dict[int, dict] = {}
    unmatched_a: list[dict] = []
    unmatched_b: list[dict] = []
    preferred_ms_map: dict[int, int] = {}

    # 若 DB 中有对应记录则补全真实路径/独有文件，查不到也优雅降级
    try:
        if DatabaseManager.is_initialized():
            with DatabaseManager.session() as session:
                fa_rows = q.get_files_by_unit(session, result.unit_a_id) if result.unit_a_id else []
                fb_rows = q.get_files_by_unit(session, result.unit_b_id) if result.unit_b_id else []
                for f in list(fa_rows) + list(fb_rows):
                    file_map[f.id] = {
                        "id": f.id,
                        "filename": f.filename,
                        "path": f.path or "",
                        "media_type": f.media_type or "image",
                        "size_bytes": int(f.size_bytes or 0),
                    }
                matched_a = {fm.file_a_id for fm in result.file_matches}
                matched_b = {fm.file_b_id for fm in result.file_matches}
                unmatched_a = [file_map[f.id] for f in fa_rows if f.id not in (matched_a | matched_b)]
                unmatched_b = [file_map[f.id] for f in fb_rows if f.id not in (matched_a | matched_b)]
                video_ids = [fid for fid, info in file_map.items() if info["media_type"] == "video"]
                if video_ids:
                    preferred_ms_map = q.get_best_face_frame_ms_map(session, video_ids)
    except Exception:  # noqa: BLE001 — 纯内存单测环境下允许 DB 不可用
        pass

    def _entry(idx: int, fm) -> dict:
        fa = file_map.get(fm.file_a_id) or {}
        fb = file_map.get(fm.file_b_id) or {}
        raw_a = fa.get("path") or fm.file_a_path or ""
        raw_b = fb.get("path") or fm.file_b_path or ""
        return {
            "id": idx,
            "file_a_id": fm.file_a_id,
            "file_b_id": fm.file_b_id,
            "file_a_name": fa.get("filename") or (Path(raw_a).name if raw_a else f"#{fm.file_a_id}"),
            "file_b_name": fb.get("filename") or (Path(raw_b).name if raw_b else f"#{fm.file_b_id}"),
            "file_a_path": raw_a,
            "file_b_path": raw_b,
            "file_a_type": fa.get("media_type") or "image",
            "file_b_type": fb.get("media_type") or "image",
            "file_a_size": int(fa.get("size_bytes") or 0),
            "file_b_size": int(fb.get("size_bytes") or 0),
            "match_type": fm.match_type,
            "similarity_score": float(fm.score or 0.0),
            "frame_support": int(getattr(fm, "frame_support", 1) or 1),
        }

    counted_matches = [_entry(i + 1, fm) for i, fm in enumerate(result.file_matches)]
    face_hints = [_entry(i + 1, fm) for i, fm in enumerate(getattr(result, "face_hints", ()) or ())]
    match_counts = {
        k: v for k, v in (getattr(result, "match_counts", {}) or {}).items()
        if k != MatchType.FACE.value
    }
    total_a = int(result.total_files_a or 0)
    total_b = int(result.total_files_b or 0)
    min_f = max(1, min(total_a, total_b)) if (total_a and total_b) else 1
    evidence_kind = (
        EvidenceKind.FACE.value
        if (not counted_matches and face_hints)
        else EvidenceKind.FILE.value
    )
    detail = {
        "id": 0,
        "unit_a": {"id": result.unit_a_id, "name": result.unit_a_name or f"单元 {result.unit_a_id}"},
        "unit_b": {"id": result.unit_b_id, "name": result.unit_b_name or f"单元 {result.unit_b_id}"},
        "similarity_score": float(result.jaccard_similarity or 0.0),
        "overlap_ratio": float(getattr(result, "overlap_ratio", len(counted_matches) / min_f) or 0.0),
        "match_count": len(counted_matches),
        "total_files_a": total_a,
        "total_files_b": total_b,
        "match_level": getattr(result, "level", MatchLevel.DUPLICATE.value) or MatchLevel.DUPLICATE.value,
        "evidence_kind": evidence_kind,
        "match_counts": match_counts,
        "stale": False,
        "is_resolved": False,
        "resolution": "",
        "counted_matches": counted_matches,
        "face_hints": face_hints,
        "unmatched_a": unmatched_a,
        "unmatched_b": unmatched_b,
    }
    return detail, preferred_ms_map


class DedupDetailWidget(QWidget):
    """查重对比详情视图（可内嵌在主页面，也可包在对话框中）。"""

    back_requested = Signal()
    open_unit_requested = Signal(int)
    preview_requested = Signal(list, int)
    resolve_requested = Signal(int, int, str)
    merged = Signal(object)
    files_deleted = Signal()

    def __init__(self, config: AppConfig, parent=None, *, embedded: bool = True) -> None:
        super().__init__(parent)
        self._config = config
        self._embedded = embedded
        self._detail: Optional[dict] = None
        self._preferred_ms_map: dict[int, int] = {}
        self._thumb_worker: Optional[DedupThumbLoader] = None
        self._trash_worker: Optional[_BatchTrashWorker] = None
        self._thumb_labels: dict[int, list[_ClickableThumbLabel]] = {}
        self._unmatched_checks: dict[int, QCheckBox] = {}
        self._show_hints = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        if self._embedded:
            back_row = QHBoxLayout()
            self._back_btn = QPushButton("← 返回查重列表")
            self._back_btn.setObjectName("breadcrumb")
            self._back_btn.clicked.connect(self.back_requested.emit)
            back_row.addWidget(self._back_btn)
            back_row.addStretch(1)
            outer.addLayout(back_row)
        else:
            self._back_btn = None

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setObjectName("pageScroll")
        self._scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._scroll.setMinimumHeight(240)
        self._body = QWidget()
        self._body.setObjectName("pageContent")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 4, 12)
        self._body_layout.setSpacing(12)
        self._scroll.setWidget(self._body)
        outer.addWidget(self._scroll, 1)

    # ------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------

    def update_config(self, config: AppConfig) -> None:
        self._config = config

    def current_result_id(self) -> int:
        return int((self._detail or {}).get("id") or 0)

    def current_detail(self) -> Optional[dict]:
        return self._detail

    def load_result_id(self, result_id: int) -> bool:
        detail, pref_map = _load_detail_from_db(result_id)
        if detail is None:
            return False
        self._set_detail(detail, pref_map)
        return True

    def load_comparison(
        self,
        result: UnitComparisonResult,
        *,
        result_id: Optional[int] = None,
    ) -> None:
        if result_id:
            if self.load_result_id(int(result_id)):
                return
        detail, pref_map = _build_detail_from_comparison(result)
        self._set_detail(detail, pref_map)

    def stop_workers(self) -> None:
        DedupThumbLoader.stop_worker(self._thumb_worker)
        self._thumb_worker = None
        if self._trash_worker is not None and self._trash_worker.isRunning():
            self._trash_worker.wait(5000)
        self._trash_worker = None

    # ------------------------------------------------------------
    # 渲染
    # ------------------------------------------------------------

    def _set_detail(self, detail: dict, pref_map: dict[int, int]) -> None:
        DedupThumbLoader.stop_worker(self._thumb_worker)
        self._thumb_worker = None
        self._detail = detail
        self._preferred_ms_map = pref_map
        is_face_only = (
            detail.get("evidence_kind") == EvidenceKind.FACE.value
            or (not detail.get("counted_matches") and bool(detail.get("face_hints")))
        )
        # 纯同演员默认展开线索；有文件重叠时默认折叠
        self._show_hints = is_face_only
        self._render()
        self._start_thumb_loading()
        self._scroll.verticalScrollBar().setValue(0)

    def _clear_body(self) -> None:
        self._thumb_labels.clear()
        self._unmatched_checks.clear()
        while self._body_layout.count():
            item = self._body_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    @classmethod
    def _clear_layout(cls, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                cls._clear_layout(item.layout())

    def _render(self) -> None:
        self._clear_body()
        d = self._detail
        if not d:
            return

        is_stale = bool(d.get("stale"))
        is_related = d.get("match_level") == MatchLevel.RELATED.value
        is_face_only = (
            d.get("evidence_kind") == EvidenceKind.FACE.value
            or (not d.get("counted_matches") and bool(d.get("face_hints")))
        )
        counted = d.get("counted_matches") or []
        face_hints = d.get("face_hints") or []
        total_a = int(d.get("total_files_a") or 0)
        total_b = int(d.get("total_files_b") or 0)
        min_f = max(1, min(total_a, total_b)) if (total_a and total_b) else 1
        mc = int(d.get("match_count") or len(counted))
        is_subset = (
            not is_stale
            and not is_related
            and not is_face_only
            and 0 < mc < max(total_a, total_b)
        )

        # ---- 1. 头部摘要卡片 ----
        header = QFrame()
        header.setObjectName("dedupDetailHeader")
        hl = QVBoxLayout(header)
        hl.setContentsMargins(18, 16, 18, 16)
        hl.setSpacing(10)

        if is_stale:
            score_text = "旧规则结果 · 待重算"
            score_obj = "dedupScoreAmber"
        elif is_face_only:
            score_text = f"同演员线索 · {len(face_hints)} 对人脸相似"
            score_obj = "dedupScoreBlue"
        elif is_related:
            score_text = f"疑似相关 · 重叠 {d['overlap_ratio'] * 100:.0f}%"
            score_obj = "dedupScoreAmber"
        else:
            score_text = f"疑似重复 · 重叠 {d['overlap_ratio'] * 100:.0f}%"
            score_obj = "dedupScoreRed"

        score_lbl = QLabel(score_text)
        score_lbl.setObjectName(score_obj)
        score_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hl.addWidget(score_lbl)

        # 可点击单元名
        unit_row = QHBoxLayout()
        unit_row.addStretch(1)
        ua = d["unit_a"]
        ub = d["unit_b"]
        btn_a = QPushButton(f"{ua['name']}（{total_a} 个文件）")
        btn_a.setObjectName("dedupUnitLink")
        btn_a.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_a.clicked.connect(lambda _=False, uid=ua["id"]: self.open_unit_requested.emit(uid))
        unit_row.addWidget(btn_a)

        arrow_lbl = QLabel("↔")
        arrow_lbl.setObjectName("pageSubtitle")
        unit_row.addWidget(arrow_lbl)

        btn_b = QPushButton(f"{ub['name']}（{total_b} 个文件）")
        btn_b.setObjectName("dedupUnitLink")
        btn_b.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_b.clicked.connect(lambda _=False, uid=ub["id"]: self.open_unit_requested.emit(uid))
        unit_row.addWidget(btn_b)
        unit_row.addStretch(1)
        hl.addLayout(unit_row)

        # 统计摘要（不含 face，确保语义与单测隔离）
        meta_parts = []
        if is_stale:
            meta_parts.append("旧规则口径不可当真，请重新执行查重")
        else:
            if mc:
                meta_parts.append(
                    f"{mc}/{min_f} 个文件重叠 · 杰卡德 {d['similarity_score'] * 100:.1f}%"
                )
            elif not is_face_only:
                meta_parts.append(f"杰卡德 {d['similarity_score'] * 100:.1f}%")
            if face_hints:
                meta_parts.append(f"另有 {len(face_hints)} 对人脸相似线索（未计入判定）")
        meta_lbl = QLabel(" · ".join(meta_parts))
        meta_lbl.setObjectName("pageHint")
        meta_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        meta_lbl.setWordWrap(True)
        hl.addWidget(meta_lbl)

        # 文件级匹配类型统计（绝不包含 face）
        type_parts = [
            f"{_TYPE_LABELS.get(k, k)}: {v} 对"
            for k, v in (d.get("match_counts") or {}).items()
            if k != MatchType.FACE.value and v > 0
        ]
        if type_parts:
            types_lbl = QLabel(" | ".join(type_parts))
            types_lbl.setObjectName("pageHint")
            types_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hl.addWidget(types_lbl)

        # 条件警示条
        if is_subset:
            self._add_banner(
                hl,
                "dedupInfoBlue",
                "dedupInfoBlueText",
                f"两个单元并非完全相同：只有 {mc} 个文件重叠，各含 {total_a} / {total_b} 个文件。"
                f"若要清理，请使用「合并文件夹」或只删除其中一侧这 {mc} 个文件，不要整目录删除。",
            )
        if is_stale:
            self._add_banner(
                hl,
                "staleBanner",
                "staleBannerText",
                "这条结果是升级前的旧规则算出来的，下面的匹配明细与比例不可当真，请返回查重页点击「立即重算」。",
            )
        if is_face_only:
            self._add_banner(
                hl,
                "dedupInfoBlue",
                "dedupInfoBlueText",
                "这两个单元只在人脸相似维度接近（疑似同一演员的不同作品，0 个文件重叠），未计入重复判定，不建议删除。",
            )
        elif is_related:
            self._add_banner(
                hl,
                "staleBanner",
                "staleBannerText",
                "这两个单元有同场景 / 部分文件重叠的迹象，但未达「重复」标准，仅供了解，不建议删除。",
            )

        # 处置按钮栏（与 Web 端对齐）
        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        action_row.addStretch(1)
        if not d.get("is_resolved"):
            if (not is_stale) and int(d.get("id") or 0) > 0:
                merge_btn = QPushButton("合并文件夹")
                merge_btn.setObjectName("primaryBtn")
                merge_btn.clicked.connect(self._on_open_merge_dialog)
                action_row.addWidget(merge_btn)
            if not is_related:
                tip_mark = (
                    "仅在库中标记为已处理，不会删除或移动磁盘文件；"
                    "如需实际合并或回收重复文件，请使用「合并文件夹」。"
                )
                keep_a_btn = QPushButton("保留 A")
                keep_a_btn.setToolTip(tip_mark)
                keep_a_btn.clicked.connect(
                    lambda: self.resolve_requested.emit(ua["id"], ub["id"], "keep_a")
                )
                action_row.addWidget(keep_a_btn)

                keep_b_btn = QPushButton("保留 B")
                keep_b_btn.setToolTip(tip_mark)
                keep_b_btn.clicked.connect(
                    lambda: self.resolve_requested.emit(ua["id"], ub["id"], "keep_b")
                )
                action_row.addWidget(keep_b_btn)

            wl_btn = QPushButton("白名单")
            wl_btn.clicked.connect(
                lambda: self.resolve_requested.emit(ua["id"], ub["id"], "whitelist")
            )
            action_row.addWidget(wl_btn)

            ignore_btn = QPushButton("暂时忽略")
            ignore_btn.clicked.connect(
                lambda: self.resolve_requested.emit(ua["id"], ub["id"], "ignore")
            )
            action_row.addWidget(ignore_btn)
        else:
            res_text = _RESOLUTION_LABELS.get(d.get("resolution") or "", d.get("resolution") or "已处理")
            resolved_lbl = QLabel(f"已处理：{res_text}")
            resolved_lbl.setObjectName("dedupInfoGreenText")
            action_row.addWidget(resolved_lbl)
        action_row.addStretch(1)
        hl.addLayout(action_row)
        self._body_layout.addWidget(header)

        # ---- 2. 匹配文件（计入判定） ----
        counted_title = QLabel(f"匹配文件（计入判定 · {len(counted)} 对）")
        counted_title.setObjectName("dedupSectionTitle")
        self._body_layout.addWidget(counted_title)
        if counted:
            preview_pool = self._build_pair_preview_list(counted)
            for idx, m in enumerate(counted):
                self._body_layout.addWidget(
                    self._build_pair_card(m, preview_pool, idx * 2, is_hint=False)
                )
        else:
            empty_msg = "无文件级重叠（仅人脸相似线索）" if is_face_only else "无匹配文件详情"
            empty_lbl = QLabel(empty_msg)
            empty_lbl.setObjectName("pageHint")
            empty_lbl.setContentsMargins(6, 4, 6, 8)
            self._body_layout.addWidget(empty_lbl)

        # ---- 3. 同演员线索（人脸相似，未计入判定） ----
        if face_hints:
            self._hints_toggle_btn = QPushButton("")
            self._hints_toggle_btn.setObjectName("dedupCollapseBtn")
            self._hints_toggle_btn.clicked.connect(self._toggle_face_hints)
            self._body_layout.addWidget(self._hints_toggle_btn)

            hint_note = QLabel(
                "人脸相似只说明可能是同一人，不能说明是同一份文件，未计入上述重复判定，请人工判断。"
                "「多帧吻合」表示在视频的多个时间点都检出同一张脸，比单帧更可信。"
            )
            hint_note.setObjectName("pageHint")
            hint_note.setWordWrap(True)
            hint_note.setContentsMargins(4, 0, 4, 0)
            self._body_layout.addWidget(hint_note)

            self._hints_container = QWidget()
            hints_layout = QVBoxLayout(self._hints_container)
            hints_layout.setContentsMargins(0, 0, 0, 0)
            hints_layout.setSpacing(8)
            hint_preview_pool = self._build_pair_preview_list(face_hints)
            for idx, m in enumerate(face_hints):
                hints_layout.addWidget(
                    self._build_pair_card(m, hint_preview_pool, idx * 2, is_hint=True)
                )
            self._body_layout.addWidget(self._hints_container)
            self._sync_hints_visibility(len(face_hints))

        # ---- 4. 两侧独有文件 ----
        unmatched_a = d.get("unmatched_a") or []
        unmatched_b = d.get("unmatched_b") or []
        if unmatched_a or unmatched_b:
            self._body_layout.addWidget(self._build_unmatched_section(unmatched_a, unmatched_b))

        self._body_layout.addStretch(1)

    @staticmethod
    def _add_banner(parent_layout, frame_obj: str, label_obj: str, text: str) -> None:
        bar = QFrame()
        bar.setObjectName(frame_obj)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(12, 8, 12, 8)
        lbl = QLabel(text)
        lbl.setObjectName(label_obj)
        lbl.setWordWrap(True)
        bl.addWidget(lbl)
        parent_layout.addWidget(bar)

    def _build_pair_preview_list(self, pairs: list[dict]) -> list[dict]:
        pool: list[dict] = []
        for m in pairs:
            pool.append({
                "path": m.get("file_a_path") or "",
                "filename": m.get("file_a_name") or "",
                "media_type": m.get("file_a_type") or "image",
                "file_id": m.get("file_a_id") or 0,
                "size_formatted": format_size(m.get("file_a_size") or 0),
            })
            pool.append({
                "path": m.get("file_b_path") or "",
                "filename": m.get("file_b_name") or "",
                "media_type": m.get("file_b_type") or "image",
                "file_id": m.get("file_b_id") or 0,
                "size_formatted": format_size(m.get("file_b_size") or 0),
            })
        return pool

    def _register_thumb_label(self, file_id: int, label: _ClickableThumbLabel) -> None:
        if file_id > 0:
            self._thumb_labels.setdefault(file_id, []).append(label)

    def _build_pair_card(
        self,
        m: dict,
        preview_pool: list[dict],
        pool_idx_a: int,
        *,
        is_hint: bool,
    ) -> QFrame:
        card = QFrame()
        card.setObjectName("dedupPairCardHint" if is_hint else "dedupPairCard")
        row = QHBoxLayout(card)
        row.setContentsMargins(12, 10, 12, 10)
        row.setSpacing(12)

        def _make_side(fid: int, fname: str, mtype: str, size_b: int, p_idx: int) -> QWidget:
            box = QWidget()
            bl = QHBoxLayout(box)
            bl.setContentsMargins(0, 0, 0, 0)
            bl.setSpacing(10)
            ph = "VIDEO" if mtype == "video" else "IMAGE"
            thumb = _ClickableThumbLabel(116, 82, ph)
            thumb.setToolTip(f"点击预览：{fname}")
            thumb.clicked.connect(
                lambda pool=preview_pool, i=p_idx: self._emit_preview(pool, i)
            )
            self._register_thumb_label(fid, thumb)
            bl.addWidget(thumb)

            info_col = QVBoxLayout()
            info_col.setSpacing(3)
            name_lbl = QLabel(fname)
            name_lbl.setWordWrap(True)
            name_lbl.setToolTip(fname)
            name_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            info_col.addWidget(name_lbl)
            meta_txt = f"{'视频' if mtype == 'video' else '图片'}"
            if size_b > 0:
                meta_txt += f" · {format_size(size_b)}"
            meta_lbl = QLabel(meta_txt)
            meta_lbl.setObjectName("pageHint")
            info_col.addWidget(meta_lbl)
            info_col.addStretch(1)
            bl.addLayout(info_col, 1)
            return box

        row.addWidget(
            _make_side(
                m["file_a_id"], m["file_a_name"], m.get("file_a_type") or "image",
                int(m.get("file_a_size") or 0), pool_idx_a,
            ),
            1,
        )

        mid = QVBoxLayout()
        mid.setSpacing(4)
        mid.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mtype_label = _TYPE_LABELS.get(m["match_type"], m["match_type"])
        pill = QLabel(mtype_label)
        pill.setObjectName("dedupPillHint" if is_hint else "dedupPill")
        pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mid.addWidget(pill)

        score_lbl = QLabel(f"{float(m.get('similarity_score') or 0.0) * 100:.1f}%")
        score_lbl.setObjectName("pageHint")
        score_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mid.addWidget(score_lbl)

        support = int(m.get("frame_support") or 1)
        if is_hint and support >= 2:
            sup_lbl = QLabel(f"多帧吻合 {support} 帧")
            sup_lbl.setObjectName("dedupPillGreen")
            sup_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            mid.addWidget(sup_lbl)
        row.addLayout(mid)

        row.addWidget(
            _make_side(
                m["file_b_id"], m["file_b_name"], m.get("file_b_type") or "image",
                int(m.get("file_b_size") or 0), pool_idx_a + 1,
            ),
            1,
        )
        return card

    def _build_unmatched_section(
        self,
        unmatched_a: list[dict],
        unmatched_b: list[dict],
    ) -> QFrame:
        wrap = QFrame()
        wrap.setObjectName("dedupSubCard")
        vl = QVBoxLayout(wrap)
        vl.setContentsMargins(14, 12, 14, 12)
        vl.setSpacing(10)

        ua = self._detail["unit_a"]
        ub = self._detail["unit_b"]
        title = QLabel(
            f"两侧独有文件（不在匹配对中 · A: {len(unmatched_a)} / B: {len(unmatched_b)}）"
        )
        title.setObjectName("dedupSectionTitle")
        vl.addWidget(title)

        cols = QHBoxLayout()
        cols.setSpacing(14)
        cols.addWidget(self._build_unmatched_col(ua["name"], unmatched_a), 1)
        cols.addWidget(self._build_unmatched_col(ub["name"], unmatched_b), 1)
        vl.addLayout(cols)

        bar = QHBoxLayout()
        self._unmatched_sel_label = QLabel("已选 0 个文件")
        self._unmatched_sel_label.setObjectName("pageHint")
        bar.addWidget(self._unmatched_sel_label)
        bar.addStretch(1)
        clear_btn = QPushButton("清空选择")
        clear_btn.clicked.connect(lambda: self._set_unmatched_checks(list(self._unmatched_checks.keys()), False))
        bar.addWidget(clear_btn)
        self._trash_unmatched_btn = QPushButton("移至回收站")
        self._trash_unmatched_btn.setEnabled(False)
        self._trash_unmatched_btn.clicked.connect(self._on_trash_unmatched)
        bar.addWidget(self._trash_unmatched_btn)
        vl.addLayout(bar)
        return wrap

    def _build_unmatched_col(self, unit_name: str, files: list[dict]) -> QWidget:
        col = QWidget()
        vl = QVBoxLayout(col)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(6)

        hdr = QHBoxLayout()
        name_lbl = QLabel(f"{unit_name}（{len(files)}）")
        name_lbl.setObjectName("dedupSectionTitle")
        hdr.addWidget(name_lbl, 1)
        if files:
            ids = [f["id"] for f in files]
            sel_all = QPushButton("全选")
            sel_all.clicked.connect(lambda _=False, fids=ids: self._set_unmatched_checks(fids, True))
            hdr.addWidget(sel_all)
        vl.addLayout(hdr)

        if not files:
            empty = QLabel("无独有文件")
            empty.setObjectName("pageHint")
            vl.addWidget(empty)
            vl.addStretch(1)
            return col

        pool = [
            {
                "path": f.get("path") or "",
                "filename": f.get("filename") or "",
                "media_type": f.get("media_type") or "image",
                "file_id": f["id"],
                "size_formatted": format_size(f.get("size_bytes") or 0),
            }
            for f in files
        ]
        for idx, f in enumerate(files):
            item_row = QHBoxLayout()
            item_row.setSpacing(8)
            cb = QCheckBox()
            cb.toggled.connect(self._sync_unmatched_selection)
            self._unmatched_checks[f["id"]] = cb
            item_row.addWidget(cb)

            thumb = _ClickableThumbLabel(52, 40, "V" if f.get("media_type") == "video" else "I")
            thumb.setToolTip(f"点击预览：{f['filename']}")
            thumb.clicked.connect(lambda p=pool, i=idx: self._emit_preview(p, i))
            self._register_thumb_label(f["id"], thumb)
            item_row.addWidget(thumb)

            txt = QLabel(f"{f['filename']} ({format_size(f.get('size_bytes') or 0)})")
            txt.setWordWrap(True)
            txt.setToolTip(f["filename"])
            item_row.addWidget(txt, 1)
            vl.addLayout(item_row)
        vl.addStretch(1)
        return col

    def _toggle_face_hints(self) -> None:
        self._show_hints = not self._show_hints
        n = len((self._detail or {}).get("face_hints") or [])
        self._sync_hints_visibility(n)

    def _sync_hints_visibility(self, count: int) -> None:
        if hasattr(self, "_hints_container"):
            self._hints_container.setVisible(self._show_hints)
        if hasattr(self, "_hints_toggle_btn"):
            arrow = "▼" if self._show_hints else "▶"
            verb = "收起" if self._show_hints else "展开"
            self._hints_toggle_btn.setText(
                f"{arrow}  同演员线索（{count} 对人脸相似，未计入判定，点击{verb}）"
            )

    def _set_unmatched_checks(self, file_ids: list[int], checked: bool) -> None:
        for fid in file_ids:
            cb = self._unmatched_checks.get(fid)
            if cb is not None:
                cb.setChecked(checked)
        self._sync_unmatched_selection()

    def _sync_unmatched_selection(self) -> None:
        selected = sum(1 for cb in self._unmatched_checks.values() if cb.isChecked())
        if hasattr(self, "_unmatched_sel_label"):
            self._unmatched_sel_label.setText(f"已选 {selected} 个文件")
        if hasattr(self, "_trash_unmatched_btn"):
            self._trash_unmatched_btn.setEnabled(selected > 0)

    def _emit_preview(self, pool: list[dict], index: int) -> None:
        valid = [p for p in pool if p.get("path")]
        if not valid:
            return
        if 0 <= index < len(pool) and pool[index].get("path"):
            target_id = pool[index].get("file_id")
            target_path = pool[index].get("path")
            cur = next(
                (i for i, item in enumerate(valid)
                 if item.get("file_id") == target_id and item.get("path") == target_path),
                0,
            )
        else:
            cur = 0
        self.preview_requested.emit(valid, cur)

    # ------------------------------------------------------------
    # 异步缩略图
    # ------------------------------------------------------------

    def _start_thumb_loading(self) -> None:
        d = self._detail
        if not d:
            return
        cache_dir = getattr(self._config, "thumbnail_cache_dir", None)
        if not cache_dir:
            return
        items: list[dict] = []
        for m in (d.get("counted_matches") or []) + (d.get("face_hints") or []):
            if m.get("file_a_path"):
                items.append({
                    "id": m["file_a_id"],
                    "path": m["file_a_path"],
                    "media_type": m.get("file_a_type") or "image",
                })
            if m.get("file_b_path"):
                items.append({
                    "id": m["file_b_id"],
                    "path": m["file_b_path"],
                    "media_type": m.get("file_b_type") or "image",
                })
        for f in (d.get("unmatched_a") or []) + (d.get("unmatched_b") or []):
            if f.get("path"):
                items.append({
                    "id": f["id"],
                    "path": f["path"],
                    "media_type": f.get("media_type") or "image",
                })
        if not items:
            return
        self._thumb_worker = DedupThumbLoader(
            items, Path(cache_dir), self._config, self._preferred_ms_map, self,
        )
        self._thumb_worker.thumb_ready.connect(self._on_thumb_ready)
        self._thumb_worker.start()

    @Slot(int, str)
    def _on_thumb_ready(self, file_id: int, thumb_path: str) -> None:
        for lbl in self._thumb_labels.get(file_id, ()):
            lbl.set_pixmap_path(thumb_path)

    # ------------------------------------------------------------
    # 合并与独有文件回收
    # ------------------------------------------------------------

    @Slot()
    def _on_open_merge_dialog(self) -> None:
        if not self._detail or int(self._detail.get("id") or 0) <= 0:
            return
        dlg = DedupMergeDialog(self._detail, self._config, self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.merged_outcome is not None:
            self.load_result_id(int(self._detail["id"]))
            self.merged.emit(dlg.merged_outcome)
        elif dlg.merged_outcome is not None:
            # 部分失败关闭后也刷新现状
            self.load_result_id(int(self._detail["id"]))
            self.merged.emit(dlg.merged_outcome)

    @Slot()
    def _on_trash_unmatched(self) -> None:
        ids = [fid for fid, cb in self._unmatched_checks.items() if cb.isChecked()]
        if not ids:
            return
        reply = QMessageBox.question(
            self,
            "移至回收站",
            f"确定将选中的 {len(ids)} 个独有文件移至系统回收站吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._trash_worker is not None and self._trash_worker.isRunning():
            return
        self._trash_unmatched_btn.setEnabled(False)
        self._trash_unmatched_btn.setText("正在移至回收站…")
        self._trash_worker = _BatchTrashWorker(ids, self._config, self)
        self._trash_worker.finished.connect(self._on_trash_finished)
        self._trash_worker.start()

    @Slot(list, list)
    def _on_trash_finished(self, deleted: list, failed: list) -> None:
        self._trash_worker = None
        if failed:
            lines = [f"· #{fid}: {reason}" for fid, reason in failed[:6]]
            QMessageBox.warning(
                self,
                "部分文件未删除",
                f"已移至回收站 {len(deleted)} 个，失败 {len(failed)} 个：\n"
                + "\n".join(lines),
            )
        else:
            QMessageBox.information(self, "完成", f"已将 {len(deleted)} 个文件移至回收站。")
        if self._detail and int(self._detail.get("id") or 0) > 0:
            self.load_result_id(int(self._detail["id"]))
        self.files_deleted.emit()
