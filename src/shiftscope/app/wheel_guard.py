"""鼠标滚轮保护：滚动页面时不得悄悄改掉下拉框/数值框的值。

QComboBox 在未获得焦点时也会响应滚轮改变当前项；QAbstractSpinBox（QDoubleSpinBox）
和 QTabBar 同样会在滚轮经过时改值/切页。用户在长页面里只是想上下滚动，
这些行为会造成「信号角色/语义类型/阈值被滚轮改掉」的误操作，因此统一拦截：
滚轮事件只要目标是 QComboBox / QAbstractSpinBox / QTabBar 就吞掉，
不再改变控件取值（需要改值时用鼠标点击或键盘）。
"""

from __future__ import annotations

from contextlib import contextmanager

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QTabBar

_GUARD: "WheelValueGuard | None" = None
_PAUSE_DEPTH = 0


class WheelValueGuard(QObject):
    """应用级事件过滤器：拦截会让下拉框/数值框/标签栏随滚轮改值的 Wheel 事件。"""

    _BLOCKED = (QComboBox, QAbstractSpinBox, QTabBar)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Wheel and isinstance(obj, self._BLOCKED):
            return True
        return super().eventFilter(obj, event)


def install_wheel_guard(app=None) -> "WheelValueGuard | None":
    """在 QApplication 上安装一次（重复调用返回同一个 guard）。"""
    global _GUARD
    app = app or QApplication.instance()
    if app is None:
        return None
    if _GUARD is None or _GUARD.parent() is not app:
        _GUARD = WheelValueGuard(app)
        app.installEventFilter(_GUARD)
    return _GUARD


@contextmanager
def wheel_guard_paused():
    """批量创建控件时暂时摘掉应用级滚轮过滤器，避免每个 Qt 内部事件都回调 Python。

    只在当前线程同步创建/布局控件期间暂停（此时不会处理用户滚轮输入），
    退出上下文立即恢复；支持嵌套。
    """
    global _PAUSE_DEPTH
    app = QApplication.instance()
    guard = _GUARD
    active = app is not None and guard is not None and guard.parent() is app
    if not active:
        yield
        return
    if _PAUSE_DEPTH == 0:
        app.removeEventFilter(guard)
    _PAUSE_DEPTH += 1
    try:
        yield
    finally:
        _PAUSE_DEPTH -= 1
        if _PAUSE_DEPTH == 0:
            app.installEventFilter(guard)
