"""shiftscope.engine —— 算法引擎层（契约 §5/§6）。只依赖 core + numpy。"""

from __future__ import annotations

from .pipeline import DefaultEngine

__all__ = ["DefaultEngine"]
