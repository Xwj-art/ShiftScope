"""core.protocols —— 层间共用类型（契约 §4/§8）。"""

from __future__ import annotations

from typing import Callable

# 进度回调：progress(阶段名, 0..1)
ProgressCB = Callable[[str, float], None]
