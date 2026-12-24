# -*- coding: utf-8 -*-
"""入口卡片：图标方块 + 标题 + 描述 + 右侧箭头。

替代 QCommandLinkButton（系统箭头图标 + 两行文字，像安装向导）。
卡片本身只负责视觉与点击，业务动作由外部连接。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from app.ui import theme
from app.ui.icons import icon


class NavCard(QFrame):
    """可点击的入口卡片。"""

    clicked = Signal()

    def __init__(self, title: str, desc: str, icon_name: str = "folder",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self.setObjectName("navCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMinimumHeight(84)

        row = QHBoxLayout(self)
        row.setContentsMargins(16, 14, 14, 14)
        row.setSpacing(14)

        self._icon_box = QLabel()
        self._icon_box.setObjectName("navCardIcon")
        self._icon_box.setFixedSize(38, 38)
        self._icon_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self._icon_box, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(3)
        title_label = QLabel(title)
        title_label.setObjectName("navCardTitle")
        desc_label = QLabel(desc)
        desc_label.setObjectName("navCardDesc")
        desc_label.setWordWrap(True)
        text_col.addWidget(title_label)
        text_col.addWidget(desc_label)
        row.addLayout(text_col, 1)

        self._chevron = QLabel()
        self._chevron.setObjectName("navCardChevron")
        row.addWidget(self._chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        self.refresh_theme()

    def refresh_theme(self) -> None:
        """主题切换后按最新 token 重绘图标。"""
        self._icon_box.setPixmap(icon(self._icon_name, theme.ACCENT, 22).pixmap(22, 22))
        self._chevron.setPixmap(icon("chevron", theme.OVERLAY_1, 18).pixmap(18, 18))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 — Qt 命名
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


__all__ = ["NavCard"]
