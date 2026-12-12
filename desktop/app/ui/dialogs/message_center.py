# -*- coding: utf-8 -*-
"""
消息中心对话框 —— 展示所有系统提醒的收件箱。

支持：
- 按未读/已读筛选
- 查看正文
- 标记已读 / 全部已读
- 忽略（删除）消息

数据契约：`MessageCenter.get_unread()/get_all()` 返回的是 **dict**
（service 层为了避免 detached session 问题统一转成了 dict），
本对话框一律按 dict 取值，不要再按 ORM 属性访问。
"""

import logging
from datetime import datetime

from PySide6.QtCore import Qt, Signal, Slot
from app.ui.theme import SUBTEXT_0
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QSplitter,
    QListWidget, QListWidgetItem, QTextBrowser,
    QPushButton, QLabel, QCheckBox, QGroupBox,
)

from app.services.message_center import MessageCenter

logger = logging.getLogger(__name__)


def _fmt_time(value) -> str:
    """把消息时间（ISO 字符串，可能是 None）格式化为可读文本。"""
    if not value:
        return ""
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    try:
        return datetime.fromisoformat(str(value)).strftime('%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError):
        return str(value)


class MessageCenterDialog(QDialog):
    """消息中心对话框。

    信号:
        messages_updated: 消息状态变更后发出。
    """

    messages_updated = Signal()

    def __init__(self, parent=None) -> None:
        """初始化消息中心对话框。"""
        super().__init__(parent)
        self.setWindowTitle("消息中心")
        self.resize(700, 500)

        self._messages: list[dict] = []
        self._setup_ui()
        self._load_messages()

    def _setup_ui(self) -> None:
        """构建 UI。"""
        layout = QVBoxLayout(self)

        # 工具栏
        toolbar = QHBoxLayout()

        self._unread_check = QCheckBox("仅显示未读")
        self._unread_check.setChecked(True)
        self._unread_check.toggled.connect(self._load_messages)
        toolbar.addWidget(self._unread_check)

        toolbar.addStretch()

        mark_all_btn = QPushButton("全部已读")
        mark_all_btn.clicked.connect(self._mark_all_read)
        toolbar.addWidget(mark_all_btn)

        delete_read_btn = QPushButton("删除已读")
        delete_read_btn.clicked.connect(self._delete_read)
        toolbar.addWidget(delete_read_btn)

        dismiss_btn = QPushButton("删除选中")
        dismiss_btn.clicked.connect(self._dismiss_selected)
        toolbar.addWidget(dismiss_btn)

        layout.addLayout(toolbar)

        # 分隔区域
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # 左侧消息列表
        self._msg_list = QListWidget()
        self._msg_list.currentRowChanged.connect(self._on_message_selected)
        splitter.addWidget(self._msg_list)

        # 右侧消息详情
        self._detail_browser = QTextBrowser()
        self._detail_browser.setOpenExternalLinks(False)
        splitter.addWidget(self._detail_browser)

        splitter.setSizes([300, 400])
        layout.addWidget(splitter)

        # 底部
        self._status_label = QLabel("")
        self._status_label.setStyleSheet(f"color: {SUBTEXT_0}; padding: 4px;")
        layout.addWidget(self._status_label)

        # 关闭
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.close)
        layout.addWidget(close_btn)

    def _load_messages(self) -> None:
        """加载消息列表。"""
        only_unread = self._unread_check.isChecked()

        if only_unread:
            self._messages = MessageCenter.get_unread()
        else:
            self._messages = MessageCenter.get_all()

        self._msg_list.clear()
        for msg in self._messages:
            prefix = "● " if not msg["is_read"] else "  "
            text = f"{prefix}{msg['title']}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, msg["id"])

            if msg["msg_type"] == "dedup_alert":
                item.setForeground(Qt.GlobalColor.red)
            elif msg["msg_type"] == "warning":
                item.setForeground(Qt.GlobalColor.darkYellow)
            elif msg["msg_type"] == "error":
                item.setForeground(Qt.GlobalColor.red)

            self._msg_list.addItem(item)

        unread_count = MessageCenter.get_unread_count()
        self._status_label.setText(
            f"共 {len(self._messages)} 条消息，{unread_count} 条未读"
        )

    @Slot(int)
    def _on_message_selected(self, row: int) -> None:
        """选中消息时显示详情。"""
        if row < 0 or row >= len(self._messages):
            return

        msg = self._messages[row]

        html = f"""
        <h3>{msg['title']}</h3>
        <p style="color: #888; font-size: 11px;">
            时间: {_fmt_time(msg.get('created_at'))}
            &nbsp;|&nbsp; 类型: {msg['msg_type']}
            &nbsp;|&nbsp; {'未读' if not msg['is_read'] else '已读'}
        </p>
        <hr>
        <p>{(msg.get('body') or '(无正文内容)').replace(chr(10), '<br>')}</p>
        """
        self._detail_browser.setHtml(html)

        # 自动标记为已读
        if not msg["is_read"]:
            if MessageCenter.mark_read(msg["id"]):
                msg["is_read"] = True
                item = self._msg_list.item(row)
                if item is not None:
                    item.setText(f"  {msg['title']}")
                unread_count = MessageCenter.get_unread_count()
                self._status_label.setText(
                    f"共 {len(self._messages)} 条消息，{unread_count} 条未读"
                )
                self.messages_updated.emit()

    @Slot()
    def _mark_all_read(self) -> None:
        """标记所有消息为已读。"""
        MessageCenter.mark_all_read()
        self._load_messages()
        self.messages_updated.emit()

    @Slot()
    def _delete_read(self) -> None:
        """删除所有已读消息。"""
        deleted = MessageCenter.delete_read()
        if deleted > 0:
            self._detail_browser.clear()
            self._load_messages()
            self.messages_updated.emit()

    @Slot()
    def _dismiss_selected(self) -> None:
        """删除选中的消息。"""
        current_row = self._msg_list.currentRow()
        if current_row < 0 or current_row >= len(self._messages):
            return

        msg = self._messages[current_row]
        if MessageCenter.dismiss(msg["id"]):
            self._detail_browser.clear()
            self._load_messages()
            self.messages_updated.emit()
