"""应用入口：QApplication + MainWindow（run_app.py 调用 main()）。

模块级不 import PySide6 以外的第三方；ingest/engine/report 不在这里出现。
"""

from __future__ import annotations

import sys


def _warmup_imports() -> None:
    """后台预加载重依赖，避免首次加载文件时才付 import 成本。

    cantools 顶层会连带 import python-can → asammdf，实测约 0.8s。
    放到界面显示之后的后台线程执行，用户点「加载」时通常已完成。
    """
    from threading import Thread

    def worker() -> None:
        for name in ("cantools", "can"):
            try:
                __import__(name)
            except Exception:
                pass

    Thread(target=worker, daemon=True, name="shiftscope-warmup").start()


def main() -> int:
    """创建 QApplication 与主窗口并进入事件循环。返回进程退出码。"""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from .main_window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow()
    window.show()
    QTimer.singleShot(50, _warmup_imports)
    return int(app.exec())
