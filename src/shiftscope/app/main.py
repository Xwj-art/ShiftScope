"""应用入口：QApplication + MainWindow（run_app.py 调用 main()）。

模块级不 import PySide6 以外的第三方；ingest/engine/report 不在这里出现。
"""

from __future__ import annotations

import os
import sys

# 界面设计基准逻辑分辨率：本机（2560×1440 @200% 缩放）的 Qt 逻辑屏幕即 1280×720。
# 其它电脑按「其逻辑屏幕相对基准的缩放比」整体放大/缩小，保持与设计机相同的
# 文字/图像比例与窗口占屏比；可用环境变量 SHIFTSCOPE_UI_SCALE 显式覆盖，
# 或直接用 QT_SCALE_FACTOR 指定（此时以 QT_SCALE_FACTOR 为准）。
DESIGN_SCREEN = (1280, 720)


def compute_ui_scale(screen_w: int, screen_h: int) -> float:
    """按逻辑屏幕分辨率相对设计基准计算全局缩放系数（限制在 0.5~4 倍）。"""
    if screen_w <= 0 or screen_h <= 0:
        return 1.0
    s = min(screen_w / DESIGN_SCREEN[0], screen_h / DESIGN_SCREEN[1])
    return max(0.5, min(4.0, s))


def _system_logical_screen() -> tuple[int, int] | None:
    """在 QApplication 创建前取主屏逻辑分辨率（Windows；其它平台返回 None）。"""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes

        user32 = ctypes.windll.user32
        w = int(user32.GetSystemMetrics(0))
        h = int(user32.GetSystemMetrics(1))
        if w <= 0 or h <= 0:
            return None
        # DPI 感知进程的 GetSystemMetrics 返回物理像素，需按系统 DPI 折算为
        # 逻辑像素；DPI 不感知进程（默认 Python）已被系统虚拟化为逻辑像素。
        aware = False
        try:
            val = ctypes.c_int(0)
            if ctypes.windll.shcore.GetProcessDpiAwareness(0, ctypes.byref(val)) == 0:
                aware = int(val.value) != 0
        except Exception:
            aware = False
        if aware:
            try:
                dpi = int(user32.GetDpiForSystem())
            except Exception:
                dpi = 96
            if dpi > 0:
                w = int(round(w * 96.0 / dpi))
                h = int(round(h * 96.0 / dpi))
        return w, h
    except Exception:
        return None


def configure_ui_scale() -> float:
    """按本机逻辑屏幕设置 QT_SCALE_FACTOR，必须在创建 QApplication 之前调用。

    这样 1080p/2K/4K、100%/150%/200% 缩放的电脑上，界面逻辑布局与设计机
    一致（文字、卡片、图表比例相同，窗口占屏比也相同），而不是在别的
    电脑上突然变得很小。已有 QT_SCALE_FACTOR 或 SHIFTSCOPE_UI_SCALE 时尊重外部设置。
    """
    env_scale = os.environ.get("QT_SCALE_FACTOR", "").strip()
    if env_scale:
        try:
            val = float(env_scale)
            if val > 0:
                return val
        except ValueError:
            pass
    override = os.environ.get("SHIFTSCOPE_UI_SCALE", "").strip()
    scale: float | None = None
    if override:
        try:
            val = float(override)
            if val > 0:
                scale = val
        except ValueError:
            scale = None
    if scale is None:
        size = _system_logical_screen()
        scale = compute_ui_scale(*size) if size else 1.0
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    os.environ.setdefault("QT_SCALE_FACTOR_ROUNDING_POLICY", "PassThrough")
    if abs(scale - 1.0) > 1e-6:
        os.environ["QT_SCALE_FACTOR"] = f"{scale:.4f}"
    return scale


def _qapp_instance():
    """不提前 import PySide6 的 QApplication.instance() 检查。"""
    mod = sys.modules.get("PySide6.QtWidgets")
    if mod is None:
        return None
    try:
        return mod.QApplication.instance()
    except Exception:
        return None


def _warmup_imports() -> None:
    """后台预加载重依赖，避免首次加载文件时才付 import 成本。

    asammdf 首次 import 约 10s 量级（之前没预热，用户第一次打开 MF4/BLF
    会莫名卡住）；cantools / python-can 约 0.8s。放到界面显示之后的后台
    线程执行，用户点「加载」时通常已完成。
    """
    import logging
    import time
    from threading import Thread

    log = logging.getLogger(__name__)

    def worker() -> None:
        for name in ("asammdf", "cantools", "can", "pyarrow"):
            t0 = time.perf_counter()
            try:
                __import__(name)
                log.info("预热 import %s 完成: %.2fs", name, time.perf_counter() - t0)
            except Exception as exc:
                log.warning("预热 import %s 失败(%.2fs): %s", name,
                            time.perf_counter() - t0, exc)

    Thread(target=worker, daemon=True, name="shiftscope-warmup").start()


def main() -> int:
    """创建 QApplication 与主窗口并进入事件循环。返回进程退出码。"""
    # 日志必须最先初始化：启动/导入/对话框/加载阶段的异常都要落到日志文件里
    from shiftscope.core.logging_setup import setup_logging

    setup_logging()

    # 必须在 QApplication 创建前设定全局缩放：不同电脑保持与设计机一致的比例
    if _qapp_instance() is None:
        configure_ui_scale()
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from .main_window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow()
    window.show()
    QTimer.singleShot(50, _warmup_imports)
    return int(app.exec())
