# -*- coding: utf-8 -*-
"""左侧紧凑一级导航 rail（支持角标与主题切换底部入口）。"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QLabel, QSizePolicy, QToolButton, QVBoxLayout,
    QWidget,
)

from app.ui import theme


class _RailButton(QToolButton):
    """支持右上角数字角标的侧栏按钮。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._badge_count: int = 0

    def set_badge(self, count: int) -> None:
        value = max(0, int(count or 0))
        if value != self._badge_count:
            self._badge_count = value
            self.update()

    def badge_count(self) -> int:
        return self._badge_count

    def paintEvent(self, event) -> None:  # noqa: N802 — Qt 命名
        super().paintEvent(event)
        if self._badge_count <= 0:
            return
        label = "99+" if self._badge_count > 99 else str(self._badge_count)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        font = QFont(self.font())
        font.setPixelSize(9)
        font.setWeight(QFont.Weight.Bold)
        painter.setFont(font)
        fm = painter.fontMetrics()
        pill_w = max(16, fm.horizontalAdvance(label) + 8)
        pill_h = 15
        rect = QRectF(self.width() - pill_w - 5, 5, pill_w, pill_h)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.RED))
        painter.drawRoundedRect(rect, pill_h / 2.0, pill_h / 2.0)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
        painter.end()


class NavigationRail(QFrame):
    """固定紧凑宽度（72px）的一级导航栏。"""

    page_changed = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("navRail")
        self.setFixedWidth(72)
        self._buttons: list[_RailButton] = []
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 16, 6, 12)
        outer.setSpacing(0)

        brand = QLabel("影库")
        brand.setObjectName("navBrand")
        brand.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        outer.addWidget(brand)

        tagline = QLabel("MEDIA")
        tagline.setObjectName("navTagline")
        tagline.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        outer.addWidget(tagline)

        outer.addSpacing(18)

        items = QWidget()
        items.setObjectName("navItems")
        self._items_layout = QVBoxLayout(items)
        self._items_layout.setContentsMargins(0, 0, 0, 0)
        self._items_layout.setSpacing(6)
        outer.addWidget(items)

        outer.addStretch(1)

        self._footer_layout = QVBoxLayout()
        self._footer_layout.setContentsMargins(0, 0, 0, 0)
        self._footer_layout.setSpacing(6)
        outer.addLayout(self._footer_layout)

    def add_item(self, label: str, icon: Optional[QIcon] = None,
                 tooltip: str = "") -> QToolButton:
        index = len(self._buttons)
        button = _RailButton()
        button.setObjectName("navButton")
        button.setCheckable(True)
        button.setAutoExclusive(False)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        button.setIconSize(QSize(21, 21))
        button.setMinimumHeight(56)
        button.setSizePolicy(QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Fixed)
        button.setText(label)
        if icon is not None:
            button.setIcon(icon)
        if tooltip:
            button.setToolTip(tooltip)
        button.clicked.connect(lambda _=False, i=index: self.set_current(i))
        self._group.addButton(button, index)
        self._buttons.append(button)
        self._items_layout.addWidget(button)
        return button

    def add_footer_action(self, label: str, icon: Optional[QIcon] = None,
                          tooltip: str = "") -> QToolButton:
        """底部全局按钮（如主题切换），不参与页面互斥。"""
        button = QToolButton()
        button.setObjectName("railFooterButton")
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        button.setIconSize(QSize(18, 18))
        button.setMinimumHeight(50)
        button.setSizePolicy(QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Fixed)
        button.setText(label)
        if icon is not None:
            button.setIcon(icon)
        if tooltip:
            button.setToolTip(tooltip)
        self._footer_layout.addWidget(button)
        return button

    def set_badge(self, index: int, count: int) -> None:
        if 0 <= index < len(self._buttons):
            self._buttons[index].set_badge(count)

    def set_item_icon(self, index: int, ico: QIcon) -> None:
        if 0 <= index < len(self._buttons):
            self._buttons[index].setIcon(ico)

    def count(self) -> int:
        return len(self._buttons)

    def set_current(self, index: int, emit: bool = True) -> None:
        if index < 0 or index >= len(self._buttons):
            return
        self._buttons[index].setChecked(True)
        if emit:
            self.page_changed.emit(index)
