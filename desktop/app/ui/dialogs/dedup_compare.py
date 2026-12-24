# -*- coding: utf-8 -*-
"""查重对比对话框 —— 兼容包装壳，内部复用 `DedupDetailWidget`。

保留原类名、构造参数与 4 个处置信号，供消息中心、`DedupResultsDialog`
与既有自动化测试无缝使用；真实渲染已统一为缩略图对比 + 人脸线索明细 +
合并文件夹 + 独有文件管理。
"""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPushButton, QVBoxLayout

from config import AppConfig
from app.core.dedup_engine import UnitComparisonResult
from app.ui.dedup.detail_widget import DedupDetailWidget

logger = logging.getLogger(__name__)


class DedupCompareDialog(QDialog):
    """查重对比对话框。

    信号:
        keep_a_requested: 保留单元 A 的所有文件 (unit_a_id, unit_b_id)。
        keep_b_requested: 保留单元 B 的所有文件 (unit_a_id, unit_b_id)。
        whitelist_requested: 加入白名单 (unit_a_id, unit_b_id)。
        ignore_requested: 忽略此对比结果 (unit_a_id, unit_b_id)。
    """

    keep_a_requested = Signal(int, int)
    keep_b_requested = Signal(int, int)
    whitelist_requested = Signal(int, int)
    ignore_requested = Signal(int, int)

    def __init__(
        self,
        result: UnitComparisonResult,
        config: AppConfig,
        parent=None,
        *,
        result_id: Optional[int] = None,
    ) -> None:
        super().__init__(parent)
        self._result = result
        self._config = config

        self.setWindowTitle(f"查重对比: {result.unit_a_name} ⟷ {result.unit_b_name}")
        self.resize(1160, 740)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(10)

        self._detail = DedupDetailWidget(config, self, embedded=False)
        self._detail.resolve_requested.connect(self._on_resolve)
        self._detail.preview_requested.connect(self._on_preview)
        self._detail.load_comparison(result, result_id=result_id)
        layout.addWidget(self._detail, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

    def _on_resolve(self, unit_a: int, unit_b: int, resolution: str) -> None:
        sig_map = {
            "keep_a": self.keep_a_requested,
            "keep_b": self.keep_b_requested,
            "whitelist": self.whitelist_requested,
            "ignore": self.ignore_requested,
        }
        sig = sig_map.get(resolution)
        if sig is not None:
            sig.emit(unit_a, unit_b)

    def _on_preview(self, file_list: list, current_index: int) -> None:
        if not file_list:
            return
        from app.ui.dialogs.preview_dialog import QuickLookPreviewDialog

        dlg = QuickLookPreviewDialog(
            file_list,
            current_index,
            seek_percent=self._config.preview_seek_percent,
            parent=self,
        )
        screen = self.screen().availableGeometry()
        dlg.resize(int(screen.width() * 0.75), int(screen.height() * 0.75))
        dlg.move(screen.center() - dlg.rect().center())
        dlg.exec()

    def closeEvent(self, event) -> None:
        self._detail.stop_workers()
        super().closeEvent(event)
