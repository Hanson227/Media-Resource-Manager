# -*- coding: utf-8 -*-
"""
子目录筛选胶囊栏 —— 当资源单元归并了多个子目录时，在右侧网格顶部轻量展示。
"""

from typing import Optional, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QPushButton, QScrollArea, QSizePolicy, QWidget,
)

from app.ui import theme


class _SubdirChip(QPushButton):
    def __init__(self, key: Optional[str], label: str, count: int, parent=None) -> None:
        super().__init__(parent)
        self._key = key
        self.setCheckable(True)
        self.setText(f"{label} ({count})")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(self._build_style(False))
        self.toggled.connect(self._on_toggled)

    @staticmethod
    def _build_style(checked: bool) -> str:
        if checked:
            return (
                f"QPushButton {{ background: {theme.ACCENT}; color: {theme.ACCENT_TEXT}; "
                f"border: 1px solid {theme.ACCENT}; border-radius: 10px; "
                "padding: 2px 10px; font-size: 12px; font-weight: 600; }"
            )
        return (
            f"QPushButton {{ background: transparent; color: {theme.SUBTEXT_1}; "
            f"border: 1px solid {theme.SURFACE_2}; border-radius: 10px; "
            "padding: 2px 10px; font-size: 12px; }"
            f"QPushButton:hover {{ border-color: {theme.ACCENT}; color: {theme.ACCENT}; }}"
        )

    def refresh_theme(self) -> None:
        self.setStyleSheet(self._build_style(self.isChecked()))

    def _on_toggled(self, checked: bool) -> None:
        self.setStyleSheet(self._build_style(checked))

    @property
    def subdir_key(self) -> Optional[str]:
        return self._key


class SubdirFilterBar(QWidget):
    """子目录筛选胶囊栏（仅在 ≥2 个子目录分组时自动显示）。"""

    # None = 全部；"" = 单元根目录直连文件；其他 = 相对子目录路径（'/' 分隔）
    subdir_filter_changed = Signal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._syncing = False
        self._chips: list[_SubdirChip] = []

        outer = QHBoxLayout(self)
        outer.setContentsMargins(4, 2, 4, 2)
        outer.setSpacing(0)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setMaximumHeight(34)

        self._inner = QWidget()
        self._layout = QHBoxLayout(self._inner)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)
        self._scroll.setWidget(self._inner)
        outer.addWidget(self._scroll)

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.hide()

    def refresh_theme(self) -> None:
        for chip in self._chips:
            chip.refresh_theme()

    def set_subdirs(self, subdirs: Sequence[dict]) -> None:
        """设置子目录分组列表：[{'key': '', 'label': '本目录', 'count': N}, ...]。"""
        self._clear_chips()
        if not subdirs or len(subdirs) < 2:
            self.hide()
            return

        total = sum(int(item.get("count", 0)) for item in subdirs)
        self._syncing = True
        try:
            all_chip = _SubdirChip(None, "全部", total, self._inner)
            all_chip.setChecked(True)
            all_chip.clicked.connect(lambda _=False, c=all_chip: self._select_chip(c))
            self._layout.addWidget(all_chip)
            self._chips.append(all_chip)

            for item in subdirs:
                key = str(item.get("key", ""))
                label = str(item.get("label", key or "本目录"))
                count = int(item.get("count", 0))
                chip = _SubdirChip(key, label, count, self._inner)
                chip.clicked.connect(lambda _=False, c=chip: self._select_chip(c))
                self._layout.addWidget(chip)
                self._chips.append(chip)

            self._layout.addStretch()
        finally:
            self._syncing = False
        self.show()

    def clear(self) -> None:
        self._clear_chips()
        self.hide()

    def _clear_chips(self) -> None:
        while self._layout.count():
            item = self._layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._chips.clear()

    def _select_chip(self, target: _SubdirChip) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            for c in self._chips:
                c.setChecked(c is target)
        finally:
            self._syncing = False
        self.subdir_filter_changed.emit(target.subdir_key)
