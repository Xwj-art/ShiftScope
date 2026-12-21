"""后台任务 worker：文件加载 / analyze / export（契约 §10）。

约束：
- 后台线程禁止直接操作 UI 控件，一律通过 Signal 回主线程。
- ingest / engine / report 的公开入口在 run() 内延迟 import（契约 §8），
  这样这三个包尚未实现时本模块也能被导入（冒烟测试需要）。
"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal

from shiftscope.core import DataBundle, EngineConfig, ShiftScopeError


class _BaseWorker(QThread):
    """公共骨架：捕获 ShiftScopeError（契约约定）并兜底其他异常，避免静默崩溃。"""

    failed = Signal(str)  # 错误消息（主线程弹窗展示）

    def _run_guarded(self, func) -> object | None:
        try:
            return func()
        except ShiftScopeError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # 兜底：实现方未按契约抛 ShiftScopeError 时也不静默崩溃
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        return None


class LoadWorker(_BaseWorker):
    """后台调用 ingest.open_many 加载数据文件。"""

    succeeded = Signal(object)  # DataBundle
    progress = Signal(str, float)  # (阶段名, 0~1)

    def __init__(self, paths: list[str], dbc_paths: list[str] | None = None, parent=None):
        super().__init__(parent)
        self._paths = list(paths)
        self._dbc = list(dbc_paths) if dbc_paths else None

    def run(self) -> None:
        def _do() -> DataBundle:
            from shiftscope.ingest import open_many  # 延迟 import（契约 §8）

            return open_many(
                self._paths,
                dbc_paths=self._dbc,
                progress=self._on_progress,
            )

        bundle = self._run_guarded(_do)
        if bundle is not None:
            self.succeeded.emit(bundle)

    def _on_progress(self, stage: str, frac: float) -> None:
        """ingest 回调（后台线程）：只发 Signal，不碰 UI。"""
        self.progress.emit(str(stage), float(frac))


class AnalyzeWorker(_BaseWorker):
    """后台调用 engine.DefaultEngine().analyze。"""

    progress = Signal(str, float)  # (阶段名, 0~1)
    succeeded = Signal(object)  # AnalysisResult

    def __init__(self, bundle: DataBundle, config: EngineConfig, parent=None):
        super().__init__(parent)
        self._bundle = bundle
        self._config = config

    def run(self) -> None:
        def _do():
            from shiftscope.engine import DefaultEngine  # 延迟 import（契约 §8）

            return DefaultEngine().analyze(
                self._bundle, self._config, progress=self._on_progress
            )

        result = self._run_guarded(_do)
        if result is not None:
            self.succeeded.emit(result)

    def _on_progress(self, stage: str, frac: float) -> None:
        """引擎回调（在后台线程）：只发 Signal，不碰 UI。"""
        self.progress.emit(str(stage), float(frac))


class ExportWorker(_BaseWorker):
    """后台调用 report.XlsxExporter().export。"""

    succeeded = Signal(str)  # 输出路径

    def __init__(self, result, path: str, parent=None):
        super().__init__(parent)
        self._result = result
        self._path = str(path)

    def run(self) -> None:
        def _do() -> str:
            from shiftscope.report import XlsxExporter  # 延迟 import（契约 §8）

            XlsxExporter().export(self._result, self._path)
            return self._path

        out = self._run_guarded(_do)
        if out is not None:
            self.succeeded.emit(out)
