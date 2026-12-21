"""shiftscope.app —— 界面层（PySide6）。

只做交互与编排，不含任何算法；模块级只依赖 core 与 PySide6，
ingest / engine / report 的公开入口一律在函数内延迟 import（契约 §8）。
"""
