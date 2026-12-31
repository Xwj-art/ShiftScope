"""后台任务 worker：文件加载 / analyze / export（契约 §10）。

约束：
- 后台线程禁止直接操作 UI 控件，一律通过 Signal 回主线程。
- ingest / engine / report 的公开入口在 run() 内延迟 import（契约 §8），
  这样这三个包尚未实现时本模块也能被导入（冒烟测试需要）。
"""

from __future__ import annotations

import logging
import os
import time

from PySide6.QtCore import QThread, Signal

from shiftscope.core import AnalysisResult, DataBundle, EngineConfig, ShiftScopeError

LOG = logging.getLogger(__name__)


class _BaseWorker(QThread):
    """公共骨架：捕获 ShiftScopeError（契约约定）并兜底其他异常，避免静默崩溃。"""

    failed = Signal(str)  # 错误消息（主线程弹窗展示）

    def _run_guarded(self, func) -> object | None:
        t0 = time.perf_counter()
        try:
            out = func()
            LOG.info("%s 完成: %.2fs", type(self).__name__, time.perf_counter() - t0)
            return out
        except ShiftScopeError as exc:
            LOG.warning("%s 失败: %s", type(self).__name__, exc)
            self.failed.emit(str(exc))
        except Exception as exc:  # 兜底：实现方未按契约抛 ShiftScopeError 时也不静默崩溃
            LOG.exception("%s 未预期异常", type(self).__name__)
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        return None


class LoadWorker(_BaseWorker):
    """后台调用 ingest.open_many 加载数据文件。"""

    succeeded = Signal(object)  # DataBundle
    progress = Signal(str, float)  # (阶段名, 0~1)

    def __init__(self, paths: list[str], dbc_paths: list[str] | None = None, parent=None,
                 warm_signals: set[str] | None = None):
        super().__init__(parent)
        self._paths = list(paths)
        self._dbc = list(dbc_paths) if dbc_paths else None
        self._warm_signals = set(warm_signals or ())

    def run(self) -> None:
        LOG.info("LoadWorker 开始: %d 个文件, DBC=%d 个, 预热通道=%d | 文件=%s",
                 len(self._paths), len(self._dbc or []), len(self._warm_signals), self._paths)

        def _do() -> DataBundle:
            from shiftscope.ingest import open_many  # 延迟 import（契约 §8）

            return open_many(
                self._paths,
                dbc_paths=self._dbc,
                progress=self._on_progress,
                warm_signals=self._warm_signals,
            )

        bundle = self._run_guarded(_do)
        if bundle is not None:
            assert isinstance(bundle, DataBundle), f"LoadWorker 契约破坏: {type(bundle)!r}"
            LOG.info("加载完成: %d 个文件", len(bundle.recordings))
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
        LOG.info("AnalyzeWorker 开始: %d 个文件, %d 个通道, %d 个离散信号",
                 len(self._bundle.recordings), len(self._config.channels),
                 len(self._config.discrete_signals))

        def _do():
            from shiftscope.engine import DefaultEngine  # 延迟 import（契约 §8）

            return DefaultEngine().analyze(
                self._bundle, self._config, progress=self._on_progress
            )

        result = self._run_guarded(_do)
        if result is not None:
            assert isinstance(result, AnalysisResult), f"AnalyzeWorker 契约破坏: {type(result)!r}"
            LOG.info("分析完成: %d 事件, %d 问题", len(result.events), len(result.issues))
            self.succeeded.emit(result)

    def _on_progress(self, stage: str, frac: float) -> None:
        """引擎回调（在后台线程）：只发 Signal，不碰 UI。"""
        self.progress.emit(str(stage), float(frac))


class ObservedValuesWorker(_BaseWorker):
    """后台读取离散信号的出现值（CAN 懒加载文件需读帧，放在后台避免卡 UI）。"""

    progress = Signal(int, int)      # (已完成文件数, 总文件数)
    succeeded = Signal(object)       # list[tuple[Recording, SignalMeta]]

    def __init__(self, jobs: list[tuple[object, str]], parent=None) -> None:
        super().__init__(parent)
        self._jobs = list(jobs)

    def run(self) -> None:
        def _do():
            from dataclasses import replace

            from shiftscope.core.models import MAX_OBSERVED_VALUES
            from shiftscope.ingest.values import observed

            total = len(self._jobs)
            out = []
            saturated: set[str] = set()  # 唯一值已达上限（连续量误标离散）：不再读后续文件
            done = 0
            LOG.info("ObservedValuesWorker 开始: %d 个 (文件,信号) 任务", total)
            self.progress.emit(0, total)

            # 同一文件的多个目标信号按文件合并成一批走 rec.get_many：
            # 惰性索引路径下每个文件只打开/读帧一次，替代逐信号各读一次。
            groups: dict[int, list] = {}
            for rec, name in self._jobs:
                entry = groups.get(id(rec))
                if entry is None:
                    entry = [rec, []]
                    groups[id(rec)] = entry
                entry[1].append(name)

            for rec, names in groups.values():
                metas = {m.name: m for m in rec.catalog}
                pending: list[str] = []
                for name in dict.fromkeys(names):
                    if name in saturated:
                        LOG.debug("出现值跳过（已达上限）: %s | %s", rec.file, name)
                        continue
                    meta = metas.get(name)
                    if meta is None or meta.observed_values:
                        continue
                    pending.append(name)
                if not pending:
                    continue
                t_get = time.perf_counter()
                try:
                    got = rec.get_many(pending)
                except Exception:
                    got = {}
                    for name in pending:
                        try:
                            got[name] = rec.get(name)
                        except Exception as exc:  # 单个文件解码失败不拖垮其余文件
                            LOG.warning("读取出现值失败 %s %s: %s", rec.file, name, exc)
                batch_elapsed = time.perf_counter() - t_get
                LOG.info("出现值批量读取: %s | %d 个信号 | %.2fs",
                         os.path.basename(rec.file), len(got), batch_elapsed)
                for name in pending:
                    done += 1
                    self.progress.emit(done, total)
                    if name in saturated:
                        continue
                    series = got.get(name)
                    if series is None:
                        continue
                    meta = metas.get(name)
                    if meta is None or meta.observed_values:
                        continue
                    vals, _cont, counts = observed(series.v)
                    LOG.info("出现值: %s | %s | %d 个采样 → %d 种取值",
                             os.path.basename(rec.file), name, len(series), len(vals))
                    updated = replace(
                        meta,
                        sample_count=len(series),
                        t_min=float(series.t[0]) if len(series) else 0.0,
                        t_max=float(series.t[-1]) if len(series) else 0.0,
                        observed_values=vals,
                        value_counts=counts,
                    )
                    out.append((rec, updated))
                    if len(vals) >= MAX_OBSERVED_VALUES:
                        saturated.add(name)
            self.progress.emit(total, total)
            return out

        result = self._run_guarded(_do)
        if result is not None:
            self.succeeded.emit(result)


class ExportWorker(_BaseWorker):
    """后台调用 report.XlsxExporter().export。"""

    succeeded = Signal(str)  # 输出路径

    def __init__(self, result, path: str, parent=None):
        super().__init__(parent)
        self._result = result
        self._path = str(path)

    def run(self) -> None:
        LOG.info("ExportWorker 开始: → %s（%d 个事件, %d 张表）", self._path,
                 len(getattr(self._result, "events", []) or []),
                 len(getattr(self._result, "stat_tables", []) or []))

        def _do() -> str:
            from shiftscope.report import XlsxExporter  # 延迟 import（契约 §8）

            XlsxExporter().export(self._result, self._path)
            return self._path

        out = self._run_guarded(_do)
        if out is not None:
            self.succeeded.emit(out)
