"""可视化模块的主题配色：跟随 Qt 应用调色板（浅色/深色），与主程序一致。"""
from __future__ import annotations

from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

#: 时间列/信号配色：12 个可区分色，按列顺序稳定分配（不随筛选变化）
SERIES_PALETTE = [
    "#4C8DF6",  # 蓝
    "#F2994A",  # 橙
    "#27AE60",  # 绿
    "#9B6BDF",  # 紫
    "#EB5757",  # 红
    "#2D9CDB",  # 青蓝
    "#E2B93B",  # 琥珀
    "#E86FA4",  # 粉
    "#00A3A3",  # 青
    "#8BC34A",  # 黄绿
    "#B07C5A",  # 棕
    "#8E9AAF",  # 灰蓝
]

UPPER_COLOR = "#F2994A"
LOWER_COLOR = "#2D9CDB"


def is_dark(app: QApplication | None = None) -> bool:
    app = app or QApplication.instance()
    if app is None:
        return False
    return app.palette().color(QPalette.ColorRole.Window).lightness() < 128


def colors(app: QApplication | None = None) -> dict[str, str]:
    """返回当前主题下的语义色。"""
    if is_dark(app):
        return {
            "bg": "#242424",
            "surface": "#2E2E2E",
            "surface_alt": "#363636",
            "card_bg": "#2B2B2B",
            "border": "#484848",
            "text": "#E8E8E8",
            "muted": "#A6A6A6",
            "grid": "#383838",
            "accent": "#5B8DEF",
            "accent_fg": "#FFFFFF",
            "tooltip_bg": "#333333",
            "band": "#5B8DEF",
        }
    return {
        "bg": "#FFFFFF",
        "surface": "#F7F8FA",
        "surface_alt": "#F2F3F5",
        "card_bg": "#F7F8FA",
        "border": "#E5E6EB",
        "text": "#1D2129",
        "muted": "#6B7280",
        "grid": "#ECEFF3",
        "accent": "#325AB4",
        "accent_fg": "#FFFFFF",
        "tooltip_bg": "#FFFFFF",
        "band": "#325AB4",
    }


def series_color(index: int) -> str:
    return SERIES_PALETTE[index % len(SERIES_PALETTE)]
