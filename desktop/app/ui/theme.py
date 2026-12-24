# -*- coding: utf-8 -*-
"""
桌面端双主题 Design Token 引擎。

默认采用清透现代浅色风（Light），同时提供现代 Slate-Indigo 深色风（Dark）
与跟随系统（System）。所有色值与样式 token 在这里集中定义，style.qss 通过
`{{TOKEN}}` 占位符按当前主题动态渲染。

QSS 样式表位于 style.qss；Python 层颜色用于程序化绘制
（缩略图 delegate、自绘图标、动态 QPalette、状态栏等）。
"""

from __future__ import annotations

import logging
import sys
from typing import Optional

logger = logging.getLogger(__name__)

# ---- 浅色主题（默认：清透现代风） ----
LIGHT_PALETTE: dict = {
    "CRUST": "#CBD5E1",
    "BASE": "#FFFFFF",
    "MANTLE": "#F5F7FA",
    "SURFACE_0": "#FFFFFF",
    "SURFACE_1": "#F1F5F9",
    "SURFACE_2": "#E2E8F0",
    "OVERLAY_0": "#94A3B8",
    "OVERLAY_1": "#64748B",
    "SUBTEXT_0": "#64748B",
    "SUBTEXT_1": "#475569",
    "TEXT": "#0F172A",
    "ACCENT": "#2563EB",
    "ACCENT_HOVER": "#1D4ED8",
    "ACCENT_PRESSED": "#1E40AF",
    "ACCENT_TEXT": "#FFFFFF",
    "ACCENT_SOFT": "rgba(37, 99, 235, 22)",
    "ACCENT_SOFT_HOVER": "rgba(37, 99, 235, 36)",
    "ACCENT_SELECTED_RGBA": (37, 99, 235, 24),
    "BLUE": "#2563EB",
    "GREEN": "#16A34A",
    "RED": "#DC2626",
    "AMBER": "#D97706",
    "AMBER_BG": "rgba(217, 119, 6, 24)",
    "AMBER_BORDER": "rgba(217, 119, 6, 95)",
    "STAR": "#EAB308",
    "FOLDER_ICON": "#3B82F6",
    "CARD_BG": "#FFFFFF",
    "CARD_HOVER": "#F8FAFC",
    "SHADOW_BORDER": "#E2E8F0",
    "TREE_HOVER": "#EEF2F6",
    "SPLITTER_HOVER": "rgba(37, 99, 235, 65)",
}

# ---- 深色主题（现代 Slate-Indigo） ----
DARK_PALETTE: dict = {
    "CRUST": "#0B0D12",
    "BASE": "#111318",
    "MANTLE": "#161922",
    "SURFACE_0": "#1C202B",
    "SURFACE_1": "#242938",
    "SURFACE_2": "#2F3647",
    "OVERLAY_0": "#64748B",
    "OVERLAY_1": "#94A3B8",
    "SUBTEXT_0": "#94A3B8",
    "SUBTEXT_1": "#CBD5E1",
    "TEXT": "#F1F5F9",
    "ACCENT": "#6366F1",
    "ACCENT_HOVER": "#818CF8",
    "ACCENT_PRESSED": "#4F46E5",
    "ACCENT_TEXT": "#FFFFFF",
    "ACCENT_SOFT": "rgba(99, 102, 241, 34)",
    "ACCENT_SOFT_HOVER": "rgba(99, 102, 241, 52)",
    "ACCENT_SELECTED_RGBA": (99, 102, 241, 38),
    "BLUE": "#60A5FA",
    "GREEN": "#22C55E",
    "RED": "#EF4444",
    "AMBER": "#F59E0B",
    "AMBER_BG": "rgba(245, 158, 11, 28)",
    "AMBER_BORDER": "rgba(245, 158, 11, 100)",
    "STAR": "#FACC15",
    "FOLDER_ICON": "#60A5FA",
    "CARD_BG": "#1C202B",
    "CARD_HOVER": "#232836",
    "SHADOW_BORDER": "#2A3142",
    "TREE_HOVER": "#1E2330",
    "SPLITTER_HOVER": "rgba(99, 102, 241, 75)",
}

VALID_THEME_MODES = ("light", "dark", "system")

# ---- 当前主题状态 ----
_theme_mode: str = "light"
_effective_theme: str = "light"

# ---- 模块级 Token（默认按浅色初始化，切换主题时同步刷新 globals） ----
CRUST = LIGHT_PALETTE["CRUST"]
BASE = LIGHT_PALETTE["BASE"]
MANTLE = LIGHT_PALETTE["MANTLE"]
SURFACE_0 = LIGHT_PALETTE["SURFACE_0"]
SURFACE_1 = LIGHT_PALETTE["SURFACE_1"]
SURFACE_2 = LIGHT_PALETTE["SURFACE_2"]
OVERLAY_0 = LIGHT_PALETTE["OVERLAY_0"]
OVERLAY_1 = LIGHT_PALETTE["OVERLAY_1"]
SUBTEXT_0 = LIGHT_PALETTE["SUBTEXT_0"]
SUBTEXT_1 = LIGHT_PALETTE["SUBTEXT_1"]
TEXT = LIGHT_PALETTE["TEXT"]
ACCENT = LIGHT_PALETTE["ACCENT"]
ACCENT_HOVER = LIGHT_PALETTE["ACCENT_HOVER"]
ACCENT_PRESSED = LIGHT_PALETTE["ACCENT_PRESSED"]
ACCENT_TEXT = LIGHT_PALETTE["ACCENT_TEXT"]
ACCENT_SOFT = LIGHT_PALETTE["ACCENT_SOFT"]
ACCENT_SOFT_HOVER = LIGHT_PALETTE["ACCENT_SOFT_HOVER"]
ACCENT_SELECTED_RGBA = LIGHT_PALETTE["ACCENT_SELECTED_RGBA"]
INDIGO = ACCENT
PEACH = ACCENT
BLUE = LIGHT_PALETTE["BLUE"]
GREEN = LIGHT_PALETTE["GREEN"]
RED = LIGHT_PALETTE["RED"]
AMBER = LIGHT_PALETTE["AMBER"]
AMBER_BG = LIGHT_PALETTE["AMBER_BG"]
AMBER_BORDER = LIGHT_PALETTE["AMBER_BORDER"]
STAR = LIGHT_PALETTE["STAR"]
FOLDER_ICON = LIGHT_PALETTE["FOLDER_ICON"]
CARD_BG = LIGHT_PALETTE["CARD_BG"]
CARD_HOVER = LIGHT_PALETTE["CARD_HOVER"]
SHADOW_BORDER = LIGHT_PALETTE["SHADOW_BORDER"]
TREE_HOVER = LIGHT_PALETTE["TREE_HOVER"]
SPLITTER_HOVER = LIGHT_PALETTE["SPLITTER_HOVER"]

from app.utils import paths as app_paths

# 字体
FONT_FAMILY = "Microsoft YaHei UI"

_QSS_CANDIDATES = (
    app_paths.app_dir() / "app" / "ui" / "style.qss",
    app_paths.resource_dir() / "app" / "ui" / "style.qss",
)
_QSS_PATH = next((p for p in _QSS_CANDIDATES if p.is_file()), _QSS_CANDIDATES[0])


def detect_system_theme() -> str:
    """探测系统浅/深色偏好；非 Windows 或读取失败时回退 light。"""
    if sys.platform != "win32":
        return "light"
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(val) != 0 else "dark"
    except Exception:
        return "light"


def resolve_theme_mode(mode: str) -> str:
    """把 'light' | 'dark' | 'system' 解析为 'light' 或 'dark'。"""
    normalized = (mode or "light").strip().lower()
    if normalized == "dark":
        return "dark"
    if normalized == "system":
        return detect_system_theme()
    return "light"


def load_saved_theme_mode() -> str:
    """从 QSettings 读取上次保存的主题模式（默认 light）。"""
    try:
        from PySide6.QtCore import QSettings
        store = QSettings("MediaManager", "Desktop")
        val = str(store.value("ui/theme_mode", "light") or "light").strip().lower()
        return val if val in VALID_THEME_MODES else "light"
    except Exception:
        return "light"


def save_theme_mode(mode: str) -> None:
    """将主题模式保存到 QSettings。"""
    normalized = (mode or "light").strip().lower()
    if normalized not in VALID_THEME_MODES:
        normalized = "light"
    try:
        from PySide6.QtCore import QSettings
        store = QSettings("MediaManager", "Desktop")
        store.setValue("ui/theme_mode", normalized)
    except Exception as exc:
        logger.warning(f"保存主题模式失败: {exc}")


def get_theme_mode() -> str:
    """返回当前配置的主题模式（light / dark / system）。"""
    return _theme_mode


def get_effective_theme() -> str:
    """返回实际生效的主题（light / dark）。"""
    return _effective_theme


def is_dark() -> bool:
    """当前实际生效的是否为深色主题。"""
    return _effective_theme == "dark"


def _palette_for(effective: str) -> dict:
    return DARK_PALETTE if effective == "dark" else LIGHT_PALETTE


def _update_tokens(effective: str) -> dict:
    global _effective_theme, INDIGO, PEACH
    _effective_theme = effective
    pal = _palette_for(effective)
    g = globals()
    for key, val in pal.items():
        g[key] = val
    INDIGO = pal["ACCENT"]
    PEACH = pal["ACCENT"]
    return pal


def build_stylesheet(palette: Optional[dict] = None) -> str:
    """读取 style.qss 模板并把 {{TOKEN}} 替换为当前调色板色值。"""
    pal = palette if palette is not None else _palette_for(_effective_theme)
    qss_path = next((p for p in _QSS_CANDIDATES if p.is_file()), _QSS_PATH)
    if not qss_path.exists():
        logger.warning(f"未找到桌面样式表: {qss_path}")
        return ""
    css = qss_path.read_text(encoding="utf-8")
    for key, val in pal.items():
        if isinstance(val, str):
            css = css.replace("{{" + key + "}}", val)
    return css


def apply_theme(app, mode: Optional[str] = None) -> str:
    """应用全局主题（token + QPalette + 字体 + 渲染后的 QSS）。

    当 app 为 None 时仅更新模块级 token，便于纯逻辑/无窗口调用。
    返回实际生效的 'light' 或 'dark'。
    """
    global _theme_mode
    chosen_mode = (mode if mode is not None else load_saved_theme_mode()).strip().lower()
    if chosen_mode not in VALID_THEME_MODES:
        chosen_mode = "light"
    _theme_mode = chosen_mode
    effective = resolve_theme_mode(chosen_mode)
    pal = _update_tokens(effective)

    if app is None:
        return effective

    from PySide6.QtGui import QColor, QFont, QPalette

    palette = QPalette()
    for role, color_str in (
        (QPalette.ColorRole.Window, pal["BASE"]),
        (QPalette.ColorRole.WindowText, pal["TEXT"]),
        (QPalette.ColorRole.Base, pal["SURFACE_0"]),
        (QPalette.ColorRole.AlternateBase, pal["SURFACE_1"]),
        (QPalette.ColorRole.Button, pal["SURFACE_0"]),
        (QPalette.ColorRole.ButtonText, pal["TEXT"]),
        (QPalette.ColorRole.Text, pal["TEXT"]),
        (QPalette.ColorRole.BrightText, pal["ACCENT_TEXT"]),
        (QPalette.ColorRole.ToolTipBase, pal["SURFACE_0"]),
        (QPalette.ColorRole.ToolTipText, pal["TEXT"]),
        (QPalette.ColorRole.Highlight, pal["ACCENT"]),
        (QPalette.ColorRole.HighlightedText, pal["ACCENT_TEXT"]),
        (QPalette.ColorRole.Link, pal["ACCENT"]),
        (QPalette.ColorRole.PlaceholderText, pal["OVERLAY_0"]),
    ):
        palette.setColor(role, QColor(color_str))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, QColor(pal["OVERLAY_0"]))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(pal["OVERLAY_0"]))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(pal["OVERLAY_0"]))

    app.setPalette(palette)
    app.setFont(QFont(FONT_FAMILY, 10))
    app.setStyleSheet(build_stylesheet(pal))
    return effective


def apply_window_titlebar_theme(window, dark: Optional[bool] = None) -> None:
    """在 Windows 10/11 上同步原生标题栏深浅色。"""
    if sys.platform != "win32" or window is None:
        return
    try:
        import ctypes
        hwnd = int(window.winId())
        value = ctypes.c_int(1 if (is_dark() if dark is None else bool(dark)) else 0)
        dwmapi = ctypes.windll.dwmapi
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10 1809)
            res = dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value),
            )
            if res == 0:
                break
    except Exception:
        pass
