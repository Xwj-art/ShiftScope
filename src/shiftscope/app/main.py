"""应用入口：QApplication + MainWindow（run_app.py 调用 main()）。

模块级不 import PySide6 以外的第三方；ingest/engine/report 不在这里出现。
"""

from __future__ import annotations

import sys


def main() -> int:
    """创建 QApplication 与主窗口并进入事件循环。返回进程退出码。"""
    from PySide6.QtWidgets import QApplication

    from .main_window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow()
    window.show()
    return int(app.exec())
