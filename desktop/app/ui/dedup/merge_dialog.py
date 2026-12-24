# -*- coding: utf-8 -*-
"""查重「合并文件夹」对话框与后台工作线程。

唯一写实现：`app.services.merge_service.perform_merge_by_ids`（与 HTTP
`/api/dedup/results/{id}/merge` 完全同源），不在此处另写文件移动或回收逻辑。
"""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from config import AppConfig
from app.services.dedup_gate import acquire_dedup_gate, release_dedup_gate
from app.services.merge_service import MergeError, MergeOutcome, perform_merge_by_ids
from app.utils.constants import EvidenceKind, MatchLevel

logger = logging.getLogger(__name__)

_TYPE_LABELS = {
    "md5": "MD5 精确",
    "video": "视频帧",
    "phash": "pHash 相似",
    "dhash": "dHash 相似",
    "face": "人脸相似",
}


class MergeWorker(QThread):
    """后台执行单元合并（持有查重互斥门，不阻塞 UI）。"""

    finished = Signal(object)
    error_occurred = Signal(str)

    def __init__(
        self,
        result_id: int,
        keep: str,
        retain_matches: set[int],
        config: AppConfig,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._result_id = int(result_id)
        self._keep = keep
        self._retain_matches = set(retain_matches)
        self._config = config

    def run(self) -> None:
        if not acquire_dedup_gate():
            self.error_occurred.emit("已有查重或合并任务正在运行，请稍后再试")
            return
        try:
            outcome = perform_merge_by_ids(
                self._result_id,
                self._keep,
                self._retain_matches,
                cfg=self._config,
            )
            self.finished.emit(outcome)
        except MergeError as e:
            self.error_occurred.emit(e.detail)
        except Exception as e:  # noqa: BLE001
            logger.error(f"合并执行异常: {e}", exc_info=True)
            self.error_occurred.emit(str(e))
        finally:
            release_dedup_gate()


class DedupMergeDialog(QDialog):
    """合并重复/相关/同演员单元对话框（支持选择保留侧与逐文件微调）。"""

    def __init__(self, detail: dict, config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._detail = detail
        self._config = config
        self._worker: Optional[MergeWorker] = None
        self._keep = "a"
        # 被并入侧 file_id -> QCheckBox（勾选 = 移至回收站；取消 = retain_matches 豁免移动）
        self._match_checks: dict[int, QCheckBox] = {}
        self.merged_outcome: Optional[MergeOutcome] = None
        self._last_failed: list[dict] = []

        name_a = (detail.get("unit_a") or {}).get("name") or "单元 A"
        name_b = (detail.get("unit_b") or {}).get("name") or "单元 B"
        self.setWindowTitle(f"合并文件夹：{name_a} ↔ {name_b}")
        self.resize(760, 620)
        self._setup_ui()
        self._rebuild_preview()

    # ------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------

    def _is_face_only(self) -> bool:
        counted = self._detail.get("counted_matches") or []
        return (
            (self._detail.get("evidence_kind") == EvidenceKind.FACE.value)
            or len(counted) == 0
        )

    def _is_related(self) -> bool:
        return self._detail.get("match_level") == MatchLevel.RELATED.value

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(16, 16, 16, 16)

        unit_a = self._detail.get("unit_a") or {}
        unit_b = self._detail.get("unit_b") or {}
        name_a = unit_a.get("name") or "单元 A"
        name_b = unit_b.get("name") or "单元 B"

        # 保留侧选择
        keep_box = QFrame()
        keep_box.setObjectName("dedupSubCard")
        keep_layout = QVBoxLayout(keep_box)
        keep_layout.setContentsMargins(12, 10, 12, 10)
        keep_layout.setSpacing(6)
        keep_title = QLabel("选择要保留的文件夹（另一侧将被合并进来）")
        keep_title.setObjectName("dedupSectionTitle")
        keep_layout.addWidget(keep_title)

        self._keep_group = QButtonGroup(self)
        self._radio_a = QRadioButton(f"保留 A：{name_a}（将 B 合并进 A）")
        self._radio_b = QRadioButton(f"保留 B：{name_b}（将 A 合并进 B）")
        self._radio_a.setChecked(True)
        self._keep_group.addButton(self._radio_a, 0)
        self._keep_group.addButton(self._radio_b, 1)
        self._radio_a.toggled.connect(self._on_keep_changed)
        keep_layout.addWidget(self._radio_a)
        keep_layout.addWidget(self._radio_b)
        layout.addWidget(keep_box)

        # 分级警示条
        self._warn_banner = QFrame()
        warn_layout = QVBoxLayout(self._warn_banner)
        warn_layout.setContentsMargins(12, 9, 12, 9)
        self._warn_label = QLabel("")
        self._warn_label.setWordWrap(True)
        warn_layout.addWidget(self._warn_label)
        layout.addWidget(self._warn_banner)

        # 逐文件微调区
        tune_header = QHBoxLayout()
        self._tune_title = QLabel("逐文件微调")
        self._tune_title.setObjectName("dedupSectionTitle")
        tune_header.addWidget(self._tune_title)
        tune_header.addStretch(1)
        self._select_all_btn = QPushButton("全部回收")
        self._select_all_btn.clicked.connect(lambda: self._set_all_checks(True))
        tune_header.addWidget(self._select_all_btn)
        self._select_none_btn = QPushButton("全部豁免保留")
        self._select_none_btn.clicked.connect(lambda: self._set_all_checks(False))
        tune_header.addWidget(self._select_none_btn)
        layout.addLayout(tune_header)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._list_host = QWidget()
        self._list_layout = QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(2, 2, 2, 2)
        self._list_layout.setSpacing(6)
        self._scroll.setWidget(self._list_host)
        layout.addWidget(self._scroll, 1)

        # 底部摘要 + 失败重试区
        self._summary_label = QLabel("")
        self._summary_label.setObjectName("pageHint")
        self._summary_label.setWordWrap(True)
        layout.addWidget(self._summary_label)

        self._result_banner = QFrame()
        self._result_banner.setObjectName("staleBanner")
        res_layout = QVBoxLayout(self._result_banner)
        res_layout.setContentsMargins(12, 8, 12, 8)
        self._result_label = QLabel("")
        self._result_label.setWordWrap(True)
        res_layout.addWidget(self._result_label)
        self._result_banner.hide()
        layout.addWidget(self._result_banner)

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.hide()
        layout.addWidget(self._progress)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._cancel_btn = QPushButton("取消")
        self._cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self._cancel_btn)

        self._retry_btn = QPushButton("重试失败项")
        self._retry_btn.setObjectName("primaryBtn")
        self._retry_btn.clicked.connect(self._on_start_merge)
        self._retry_btn.hide()
        btn_row.addWidget(self._retry_btn)

        self._start_btn = QPushButton("开始合并")
        self._start_btn.setObjectName("primaryBtn")
        self._start_btn.clicked.connect(self._on_start_merge)
        btn_row.addWidget(self._start_btn)
        layout.addLayout(btn_row)

    # ------------------------------------------------------------
    # 动态刷新
    # ------------------------------------------------------------

    @Slot(bool)
    def _on_keep_changed(self, checked: bool) -> None:
        if not checked:
            return
        self._keep = "a" if self._radio_a.isChecked() else "b"
        self._rebuild_preview()

    def _clear_list_layout(self) -> None:
        self._match_checks.clear()
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _rebuild_preview(self) -> None:
        self._clear_list_layout()
        counted = self._detail.get("counted_matches") or []
        unmatched = (
            self._detail.get("unmatched_b")
            if self._keep == "a"
            else self._detail.get("unmatched_a")
        ) or []
        kept_name = (
            (self._detail.get("unit_a") or {}).get("name")
            if self._keep == "a"
            else (self._detail.get("unit_b") or {}).get("name")
        ) or "保留侧"
        other_name = (
            (self._detail.get("unit_b") or {}).get("name")
            if self._keep == "a"
            else (self._detail.get("unit_a") or {}).get("name")
        ) or "被并入侧"

        # 去重收集被并入侧匹配对
        seen_other: set[int] = set()
        rows: list[dict] = []
        for m in counted:
            other_id = int(m["file_b_id"] if self._keep == "a" else m["file_a_id"])
            if other_id in seen_other:
                continue
            seen_other.add(other_id)
            other_file = m["file_b_name"] if self._keep == "a" else m["file_a_name"]
            kept_file = m["file_a_name"] if self._keep == "a" else m["file_b_name"]
            rows.append({
                "file_id": other_id,
                "other_name": other_file,
                "kept_name": kept_file,
                "match_type": m.get("match_type") or "",
                "score": float(m.get("similarity_score") or 0.0),
            })

        is_face_only = self._is_face_only() or not rows
        is_related = self._is_related() and not is_face_only

        # 分级警示条
        if is_face_only:
            self._warn_banner.setObjectName("dedupInfoGreen")
            self._warn_label.setObjectName("dedupInfoGreenText")
            self._warn_label.setText(
                f"纯移动、零删除：本次合并不会删除任何文件，"
                f"仅将「{other_name}」的 {len(unmatched)} 个文件移动到「{kept_name}」（同名自动改名）。"
            )
        elif is_related:
            self._warn_banner.setObjectName("staleBanner")
            self._warn_label.setObjectName("staleBannerText")
            self._warn_label.setText(
                f"⚠ 疑似相关警示：两侧为画面相似文件，内容可能不同！"
                f"默认勾选的文件将被移至回收站；如不确定，请取消勾选改为移动到「{kept_name}」。"
            )
        else:
            self._warn_banner.setObjectName("dedupInfoBlue")
            self._warn_label.setObjectName("dedupInfoBlueText")
            self._warn_label.setText(
                f"将把「{other_name}」中勾选的重复文件移至回收站，其余及独有文件移动到「{kept_name}」"
                f"（同名自动改名，不覆盖）。"
            )
        # objectName 变更后强制刷新 QSS
        self._warn_banner.style().unpolish(self._warn_banner)
        self._warn_banner.style().polish(self._warn_banner)
        self._warn_label.style().unpolish(self._warn_label)
        self._warn_label.style().polish(self._warn_label)

        has_rows = bool(rows)
        self._select_all_btn.setVisible(has_rows)
        self._select_none_btn.setVisible(has_rows)
        self._tune_title.setText(
            f"逐文件微调（匹配对 {len(rows)} 个 · 勾选=移至回收站，取消=豁免并移动到保留侧）"
            if has_rows else "文件移动清单"
        )

        for row in rows:
            card = QFrame()
            card.setObjectName("dedupSubCard")
            row_layout = QHBoxLayout(card)
            row_layout.setContentsMargins(10, 7, 10, 7)
            row_layout.setSpacing(10)

            cb = QCheckBox("移至回收站")
            cb.setChecked(True)
            cb.toggled.connect(self._update_summary)
            self._match_checks[row["file_id"]] = cb
            row_layout.addWidget(cb)

            info = QLabel(f"{row['other_name']}  ↔  {row['kept_name']}")
            info.setWordWrap(True)
            row_layout.addWidget(info, 1)

            badge_text = (
                f"{_TYPE_LABELS.get(row['match_type'], row['match_type'])}"
                f" · {row['score'] * 100:.0f}%"
            )
            badge = QLabel(badge_text)
            badge.setObjectName("dedupPill")
            row_layout.addWidget(badge)
            self._list_layout.addWidget(card)

        if unmatched:
            uniq_note = QLabel(
                f"另有 {len(unmatched)} 个独有文件固定移动到「{kept_name}」（不会删除）："
            )
            uniq_note.setObjectName("pageHint")
            uniq_note.setWordWrap(True)
            self._list_layout.addWidget(uniq_note)
            preview_names = "、".join(f["filename"] for f in unmatched[:12])
            if len(unmatched) > 12:
                preview_names += f" 等共 {len(unmatched)} 个"
            names_lbl = QLabel(preview_names)
            names_lbl.setWordWrap(True)
            names_lbl.setObjectName("pageHint")
            self._list_layout.addWidget(names_lbl)
        elif not rows:
            empty_lbl = QLabel("被并入侧当前没有待处理文件。")
            empty_lbl.setObjectName("pageHint")
            self._list_layout.addWidget(empty_lbl)

        self._list_layout.addStretch(1)
        self._update_summary()

    def _set_all_checks(self, checked: bool) -> None:
        for cb in self._match_checks.values():
            cb.setChecked(checked)
        self._update_summary()

    def get_retain_matches(self) -> set[int]:
        """返回用户取消勾选（豁免回收、改为移动）的匹配文件 ID 集合。"""
        return {
            fid for fid, cb in self._match_checks.items()
            if not cb.isChecked()
        }

    def get_keep(self) -> str:
        return self._keep

    def _update_summary(self) -> None:
        unmatched = (
            self._detail.get("unmatched_b")
            if self._keep == "a"
            else self._detail.get("unmatched_a")
        ) or []
        trash_n = sum(1 for cb in self._match_checks.values() if cb.isChecked())
        retain_n = len(self._match_checks) - trash_n
        move_n = len(unmatched) + retain_n
        self._summary_label.setText(
            f"预计执行：移至回收站 {trash_n} 个 · 移动到保留侧 {move_n} 个"
            + (f"（含 {retain_n} 个豁免保留的匹配文件）" if retain_n else "")
        )

    # ------------------------------------------------------------
    # 执行合并
    # ------------------------------------------------------------

    def _set_busy(self, busy: bool) -> None:
        self._radio_a.setEnabled(not busy)
        self._radio_b.setEnabled(not busy)
        self._select_all_btn.setEnabled(not busy)
        self._select_none_btn.setEnabled(not busy)
        for cb in self._match_checks.values():
            cb.setEnabled(not busy)
        self._start_btn.setEnabled(not busy)
        self._retry_btn.setEnabled(not busy)
        self._cancel_btn.setEnabled(not busy)
        self._progress.setVisible(busy)

    @Slot()
    def _on_start_merge(self) -> None:
        result_id = int(self._detail.get("id") or 0)
        if result_id <= 0:
            QMessageBox.warning(self, "无法合并", "当前记录未持久化，无法执行合并。")
            return
        if self._worker is not None and self._worker.isRunning():
            return

        self._result_banner.hide()
        self._set_busy(True)
        self._start_btn.setText("合并中…")
        self._worker = MergeWorker(
            result_id,
            self._keep,
            self.get_retain_matches(),
            self._config,
            self,
        )
        self._worker.finished.connect(self._on_merge_finished)
        self._worker.error_occurred.connect(self._on_merge_error)
        self._worker.start()

    @Slot(object)
    def _on_merge_finished(self, outcome: MergeOutcome) -> None:
        self._worker = None
        self._set_busy(False)
        self._start_btn.setText("开始合并")
        self.merged_outcome = outcome

        parts = [f"已移动 {outcome.moved_count} 个", f"已回收 {outcome.trashed_count} 个"]
        if outcome.renamed:
            rename_lines = [
                f"{r['original']} → {r['renamed']}" for r in outcome.renamed[:6]
            ]
            if len(outcome.renamed) > 6:
                rename_lines.append(f"…等共 {len(outcome.renamed)} 个改名")
            parts.append("自动改名：" + "；".join(rename_lines))

        if outcome.success:
            QMessageBox.information(
                self,
                "合并完成",
                "合并已完成。\n" + "\n".join(parts),
            )
            self.accept()
            return

        self._last_failed = list(outcome.failed)
        fail_lines = [
            f"· {f.get('filename') or ('#' + str(f.get('file_id')))}: {f.get('reason')}"
            for f in outcome.failed[:8]
        ]
        if len(outcome.failed) > 8:
            fail_lines.append(f"…等共 {len(outcome.failed)} 项失败")
        self._result_label.setText(
            "部分操作失败（已完成项已保存，可点「重试失败项」幂等续传）：\n"
            + "\n".join(parts + fail_lines)
        )
        self._result_banner.show()
        self._start_btn.hide()
        self._retry_btn.show()

    @Slot(str)
    def _on_merge_error(self, message: str) -> None:
        self._worker = None
        self._set_busy(False)
        self._start_btn.setText("开始合并")
        self._result_label.setText(f"合并失败：{message}")
        self._result_banner.show()

    def reject(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(self, "正在合并", "合并操作正在进行中，请等待完成。")
            return
        super().reject()

    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(self, "正在合并", "合并操作正在进行中，请等待完成。")
            event.ignore()
            return
        super().closeEvent(event)
