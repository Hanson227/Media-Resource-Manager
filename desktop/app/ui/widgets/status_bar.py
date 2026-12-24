# -*- coding: utf-8 -*-
"""
状态栏组件 —— 主窗口底部的状态信息栏。

显示：
- 当前状态文字（就绪/扫描中.../查重中...）
- 进度条（扫描/哈希/查重进度）
- 取消按钮（仅长任务运行期间显示）
- 上次扫描时间
- API 服务运行状态指示
- 局域网访问地址（可点击复制）
"""

import logging
import socket
from datetime import datetime

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QApplication, QLabel, QProgressBar, QPushButton, QStatusBar,
)

from config import AppConfig
from app.ui import theme

logger = logging.getLogger(__name__)


def _get_local_ip() -> str:
    """获取本机局域网 IPv4 地址。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.1)
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


class MainStatusBar(QStatusBar):
    """主窗口状态栏。"""

    cancel_requested = Signal()

    def __init__(self, config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._config = config
        self._api_running: bool | None = None
        self._unread_count: int = 0
        self._cancellable: bool = False
        self._ip_port: int = config.api_port

        self._status_label = QLabel("就绪")
        self._status_label.setMinimumWidth(120)
        self.addWidget(self._status_label)

        self._progress_bar = QProgressBar()
        self._progress_bar.setMaximumWidth(200)
        self._progress_bar.setMaximumHeight(16)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.hide()
        self.addWidget(self._progress_bar)

        self._cancel_btn = QPushButton("取消")
        self._cancel_btn.setObjectName("statusBarCancel")
        self._cancel_btn.setFixedHeight(20)
        self._cancel_btn.setMinimumWidth(48)
        self._cancel_btn.setMaximumWidth(64)
        self._cancel_btn.setToolTip("停止当前后台任务")
        self._cancel_btn.clicked.connect(self._on_cancel_clicked)
        self._cancel_btn.hide()
        self.addWidget(self._cancel_btn)

        self._last_scan_label = QLabel("尚未扫描")
        self.addPermanentWidget(self._last_scan_label)

        self._api_label = QLabel("API: 未启动")
        self.addPermanentWidget(self._api_label)

        ip = _get_local_ip()
        self._ip_label = QLabel(f"局域网 {ip}:{config.api_port}")
        self._ip_label.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._ip_label.setToolTip("点击复制地址，手机浏览器打开即可访问 Web 端")
        self._ip_label.mousePressEvent = lambda e: self._copy_ip()
        self.addPermanentWidget(self._ip_label)

        self.refresh_theme()

    def set_ip_port(self, port: int) -> None:
        """更新局域网地址端口显示。"""
        self._ip_port = int(port)
        ip = _get_local_ip()
        self._ip_label.setText(f"局域网 {ip}:{self._ip_port}")

    def _copy_ip(self) -> None:
        ip = _get_local_ip()
        url = f"http://{ip}:{self._ip_port}"
        QApplication.clipboard().setText(url)
        self._ip_label.setText(f"局域网 {ip}:{self._ip_port} · 已复制")
        self._ip_label.setStyleSheet(
            f"color: {theme.GREEN}; padding-right: 4px; font-weight: 500;"
        )
        from PySide6.QtCore import QTimer
        QTimer.singleShot(1500, self._restore_ip_style)

    def _restore_ip_style(self) -> None:
        ip = _get_local_ip()
        self._ip_label.setText(f"局域网 {ip}:{self._ip_port}")
        self._ip_label.setStyleSheet(
            f"color: {theme.BLUE}; padding-right: 4px; font-weight: 500;"
        )

    def refresh_theme(self) -> None:
        """按当前主题 token 刷新状态栏文字颜色。"""
        self._last_scan_label.setStyleSheet(
            f"color: {theme.SUBTEXT_0}; padding-right: 10px;"
        )
        self._ip_label.setStyleSheet(
            f"color: {theme.BLUE}; padding-right: 4px; font-weight: 500;"
        )
        self._apply_api_label_style()

    def _apply_api_label_style(self) -> None:
        if self._api_running is True:
            self._api_label.setText(f"API: 运行中 :{self._ip_port}")
            self._api_label.setStyleSheet(
                f"color: {theme.GREEN}; padding-right: 10px;"
            )
        elif self._api_running is False:
            self._api_label.setText("API: 未启动")
            self._api_label.setStyleSheet(
                f"color: {theme.RED}; padding-right: 10px;"
            )
        else:
            self._api_label.setStyleSheet(
                f"color: {theme.SUBTEXT_0}; padding-right: 10px;"
            )

    @Slot(str)
    def set_status(self, text: str) -> None:
        self._status_label.setText(text)

    @Slot(int, int)
    def set_progress(self, current: int, total: int) -> None:
        if total <= 0:
            return
        self._progress_bar.show()
        self._progress_bar.setRange(0, total)
        self._progress_bar.setValue(current)
        if current >= total:
            self._progress_bar.hide()

    @Slot()
    def hide_progress(self) -> None:
        self._progress_bar.hide()
        self._progress_bar.setValue(0)
        self.set_cancellable(False)

    def _on_cancel_clicked(self) -> None:
        self._cancel_btn.setEnabled(False)
        self.set_status("正在停止当前任务...")
        self.cancel_requested.emit()

    @Slot(bool)
    def set_cancellable(self, enabled: bool) -> None:
        self._cancellable = enabled
        self._cancel_btn.setEnabled(True)
        self._cancel_btn.setVisible(enabled)

    @Slot(str)
    def set_scan_time(self, time_str: str) -> None:
        self._last_scan_label.setText(f"上次扫描: {time_str}")

    @Slot(bool)
    def set_api_status(self, running: bool) -> None:
        if running == self._api_running:
            return
        self._api_running = running
        self._apply_api_label_style()

    @Slot(int)
    def set_unread_count(self, count: int) -> None:
        """兼容旧调用存根：桌面端已移除消息入口。"""
        self._unread_count = int(count or 0)

    def record_scan_time(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        self.set_scan_time(now)
