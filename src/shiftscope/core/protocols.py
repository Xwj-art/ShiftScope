"""core.protocols —— 层间协议（契约 §4/§5/§8）。"""

from __future__ import annotations

from typing import Callable, Protocol

from .config import EngineConfig
from .events import AnalysisResult
from .models import DataBundle

# 进度回调：progress(阶段名, 0..1)
ProgressCB = Callable[[str, float], None]


class DataSourcePlugin(Protocol):
    """ingest 内部插件协议。"""

    name: str

    def can_open(self, path: str) -> bool:
        """基于文件头签名判断，禁止只看扩展名。"""
        ...

    def open(self, path: str, **options) -> DataBundle:
        ...


class AnalysisEngine(Protocol):
    """引擎协议。app 只认识 DefaultEngine 的构造与本方法。"""

    def analyze(
        self,
        bundle: DataBundle,
        config: EngineConfig,
        progress: ProgressCB | None = None,
    ) -> AnalysisResult:
        ...


class Exporter(Protocol):
    """输出协议。"""

    def export(self, result: AnalysisResult, path: str) -> None:
        ...
