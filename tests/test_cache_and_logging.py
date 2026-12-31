"""缓存 / 批量解码 / 中文路径 / 日志 回归测试。

对应本轮修复：
- 中文目录 + 中文文件名 + 中文 DBC 路径（源码运行必须能打开）；
- 帧缓存多文件 LRU（不再「只留 1 个文件」导致逐信号重读整文件）；
- Recording.get 同一信号二次访问不再进 loader，多线程并发只解码一次；
- CurveLoaderWorker 按「文件 → 信号」批量取数（同批信号同文件帧只读一次）；
- SignalCurvesWindow.set_bundle 同源复用不清空已绘曲线；
- setup_logging 生成 UTF-8 日志文件且内容可还原操作场景；
- sniff_format 失败时对「疑似加密/DLP」给出提示。
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

from _data import DATA_ROOT
from shiftscope.core import DataBundle, Recording, SignalMeta, SignalSeries
from shiftscope.core.errors import FormatNotRecognizedError, UnknownSignalError

BLF_SMALL = DATA_ROOT / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_13-19-19.BLF"
BLF_MED = DATA_ROOT / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-41-16.BLF"
DBC = DATA_ROOT / "dbc" / "EP35D4_KT5P_DFCV.dbc"


@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


# ------------------------------------------------------------------ 中文路径
def test_open_chinese_path_csv_blf_and_relative(tmp_path, monkeypatch):
    """中文目录/中文文件名/中文 DBC 路径：CSV、BLF、相对路径都能打开取数。"""
    from shiftscope.ingest import open_any, open_many

    root = tmp_path / "中文目录"
    sub = root / "子文件夹 带空格"
    sub.mkdir(parents=True)

    csv_path = sub / "换挡统计 数据.csv"
    csv_path.write_text("Time[s],SIG_A\n0.0,1\n0.1,2\n0.2,3\n", encoding="utf-8")
    b = open_any(str(csv_path))
    assert b.recordings[0].format == "csv"
    assert len(b.recordings[0].get("SIG_A")) == 3

    if BLF_SMALL.exists() and DBC.exists():
        blf_path = sub / "换挡 原始数据.BLF"
        dbc_path = sub / "中文 配置.dbc"
        shutil.copyfile(BLF_SMALL, blf_path)
        shutil.copyfile(DBC, dbc_path)
        bb = open_many([str(blf_path)], dbc_paths=[str(dbc_path)])
        rec = bb.recordings[0]
        assert rec.format == "blf"
        assert len(rec.catalog) > 0
        # 能按信号取数（触发读帧），不因中文路径抛异常
        rec.get(rec.catalog[0].name)

    # 相对路径（当前目录为中文目录的父目录）
    monkeypatch.chdir(tmp_path)
    rel = os.path.join("中文目录", "子文件夹 带空格", "换挡统计 数据.csv")
    b_rel = open_any(rel)
    assert len(b_rel.recordings[0].get("SIG_A")) == 3


# ------------------------------------------------------------------ 帧缓存
def test_frame_cache_keeps_multiple_files_by_default(monkeypatch):
    """整文件读帧回退路径：多文件帧数组可同时驻留，不重读帧。

    索引不可用（原生扩展缺失/特殊格式）时才走该路径；正常路径走帧索引，见下方索引/列缓存用例。
    """
    from shiftscope.ingest import open_many
    from shiftscope.ingest import can_source as cs
    from shiftscope.ingest import frame_index

    if not (BLF_MED.exists() and DBC.exists()):
        pytest.skip("BLF/DBC 测试数据不可用")
    monkeypatch.setattr(frame_index, "load_or_build", lambda path, fmt: None)
    cs._frame_cache_reset()
    try:
        b = open_many([str(BLF_MED), str(BLF_MED)], dbc_paths=[str(DBC)], eager=False)
        r0, r1 = b.recordings
        sig = r0.catalog[0].name
        assert not r0._loader.frames_loaded and not r1._loader.frames_loaded
        s0 = r0.get(sig)
        assert r0._loader.frames_loaded
        s1 = r1.get(sig)
        assert r1._loader.frames_loaded
        assert r0._loader.frames_loaded  # 多文件驻留（旧实现会在这里被淘汰）
        st = cs.frame_cache_stats()
        assert st["files"] >= 2 and st["evictions"] == 0 and st["misses"] == 2
        # 已解码信号再访问：返回同一对象、不进入 loader、不增加未命中
        assert r0.get(sig) is s0 and r1.get(sig) is s1
        assert r0.cache_misses == 1 and r0.cache_hits >= 1
        assert cs.frame_cache_stats()["misses"] == 2
    finally:
        cs._frame_cache_reset()


def test_frame_cache_evicts_by_file_limit_and_budget(monkeypatch):
    from shiftscope.ingest import open_many
    from shiftscope.ingest import can_source as cs
    from shiftscope.ingest import frame_index

    if not (BLF_MED.exists() and DBC.exists()):
        pytest.skip("BLF/DBC 测试数据不可用")
    monkeypatch.setattr(frame_index, "load_or_build", lambda path, fmt: None)

    # 文件个数上限 = 1：载入第二个文件的帧时淘汰第一个
    monkeypatch.setattr(cs, "_FRAME_CACHE_MAX_FILES", 1)
    cs._frame_cache_reset()
    try:
        b = open_many([str(BLF_MED), str(BLF_MED)], dbc_paths=[str(DBC)], eager=False)
        r0, r1 = b.recordings
        sig = r0.catalog[0].name
        r0.get(sig)
        assert r0._loader.frames_loaded
        r1.get(sig)
        assert r1._loader.frames_loaded
        assert not r0._loader.frames_loaded
        st = cs.frame_cache_stats()
        assert st["files"] == 1 and st["evictions"] >= 1
    finally:
        cs._frame_cache_reset()

    # 内存预算 = 1 字节：第二个文件进来时按 LRU 淘汰最早的
    monkeypatch.setattr(cs, "_FRAME_CACHE_MAX_FILES", 12)
    monkeypatch.setattr(cs, "_FRAME_CACHE_BUDGET", 1)
    cs._frame_cache_reset()
    try:
        b = open_many([str(BLF_MED), str(BLF_MED)], dbc_paths=[str(DBC)], eager=False)
        r0, r1 = b.recordings
        sig = r0.catalog[0].name
        r0.get(sig)
        assert r0._loader.frames_loaded  # 只有 1 个文件时受保护，不淘汰自己
        r1.get(sig)
        assert r1._loader.frames_loaded and not r0._loader.frames_loaded
        assert cs.frame_cache_stats()["files"] == 1
    finally:
        cs._frame_cache_reset()


# ------------------------------------------------------------ Recording.get
def test_recording_get_hits_cache_and_decodes_once_under_concurrency():
    """同一信号并发访问：只解码一次；后续访问直接命中（不重读/重解码）。"""
    calls: list[str] = []

    def loader(name: str) -> SignalSeries:
        calls.append(name)
        time.sleep(0.05)
        return SignalSeries(name, np.array([0.0, 1.0]), np.array([1.0, 2.0]))

    rec = Recording(
        "x.blf", "blf", [SignalMeta(name="S", source="x.blf")], loader=loader
    )
    out: list[SignalSeries] = []
    threads = [threading.Thread(target=lambda: out.append(rec.get("S"))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert calls == ["S"]  # 并发 8 次只调用 loader 一次
    assert len(out) == 8
    assert len({id(s) for s in out}) == 1
    assert rec.cache_misses == 1
    assert rec.cache_hits >= 7
    assert rec.get("S") is out[0]
    assert rec.cache_misses == 1

    # 未知信号（loader 抛 KeyError）→ UnknownSignalError，且不写缓存
    def bad_loader(name: str) -> SignalSeries:
        raise KeyError(name)

    rec2 = Recording("y.blf", "blf", [SignalMeta(name="Z", source="y.blf")], loader=bad_loader)
    with pytest.raises(UnknownSignalError):
        rec2.get("NOPE")
    assert rec2.cache_misses == 0


# ------------------------------------------------------- 曲线批量 / 同源复用
def _make_loader_rec(path: str, order: list, names=("A", "B")):
    def loader(name: str) -> SignalSeries:
        order.append((path, name))
        t = np.arange(0.0, 1.0, 0.1)
        return SignalSeries(name, t, np.arange(t.size, dtype=np.float64))

    cat = [
        SignalMeta(name=n, source=path, sample_count=10, t_min=0.0, t_max=0.9)
        for n in names
    ]
    return Recording(path, "csv", cat, loader=loader)


def test_curve_worker_batches_by_file_order():
    """批内多个信号按「文件 → 信号」取数：每个文件的帧只会加载一次。"""
    from shiftscope.app.signal_curves_window import CurveLoaderWorker
    from shiftscope.viz.signal_curves import build_file_spans

    order: list[tuple[str, str]] = []
    r0 = _make_loader_rec("f1.csv", order)
    r1 = _make_loader_rec("f2.csv", order)
    bundle = DataBundle([r0, r1])
    spans = build_file_spans(bundle)
    worker = CurveLoaderWorker(bundle, spans, recordings=bundle.recordings)
    out = worker._load_batch(["A", "B"])
    assert order == [("f1.csv", "A"), ("f1.csv", "B"), ("f2.csv", "A"), ("f2.csv", "B")]
    for name in ("A", "B"):
        assert not out[name].error
        assert len(out[name].segments) == 2
        assert [s.file_index for s in out[name].segments] == [0, 1]

    # 通过队列 run()：启动前入队的两个信号合并为同一批、全部回传
    from PySide6.QtCore import Qt

    got: dict[str, object] = {}
    worker2 = CurveLoaderWorker(bundle, spans, recordings=bundle.recordings)
    worker2.ready.connect(
        lambda n, d: got.__setitem__(n, d), Qt.ConnectionType.DirectConnection
    )
    worker2.enqueue("A")
    worker2.enqueue("B")
    th = threading.Thread(target=worker2.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 5.0
    while len(got) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    worker2.stop()
    th.join(5.0)
    assert set(got) == {"A", "B"}
    assert not th.is_alive()


def test_set_bundle_same_source_keeps_curve_data(qapp):
    """数据源未变时 set_bundle 不清空已绘曲线、不重建 worker。"""
    from shiftscope.app.signal_curves_window import SignalCurvesWindow
    from shiftscope.viz.signal_curves import CurveData, CurveSegment

    t = np.arange(0.0, 1.0, 0.1)
    series = {"A": SignalSeries("A", t, np.arange(t.size, dtype=np.float64))}
    cat = [SignalMeta(name="A", source="a.csv", sample_count=t.size, t_min=0.0, t_max=0.9)]
    bundle = DataBundle([Recording("a.csv", "csv", cat, series=series)])

    win = SignalCurvesWindow()
    try:
        win.set_bundle(bundle)
        win.add_signals(["A"], checked=True)
        deadline = time.monotonic() + 3.0
        while "A" not in win.canvas.data and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert "A" in win.canvas.data
        worker_before = win._worker

        # 同一 bundle 再灌一次：曲线数据保留、worker 不重建
        win.set_bundle(bundle)
        assert "A" in win.canvas.data
        assert win._worker is worker_before

        # 换了 bundle 对象：清空并按新数据源重建 worker
        gate = threading.Event()

        def slow_loader(name: str) -> SignalSeries:
            gate.wait(3.0)
            return SignalSeries(name, t, np.arange(t.size, dtype=np.float64))

        rec2 = Recording("a.csv", "csv", cat, loader=slow_loader)
        win.set_bundle(DataBundle([rec2]))
        assert "A" not in win.canvas.data
        assert win._worker is not worker_before
        gate.set()
        deadline = time.monotonic() + 3.0
        while "A" not in win.canvas.data and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert "A" in win.canvas.data
        # 手工注入的数据也能在同样数据源下存活（不依赖 worker 何时完成）
        win.canvas.set_data("A", CurveData("A", [CurveSegment(0, t, t * 0)]))
        win._pending.clear()
        w2 = win._worker
        win.set_bundle(win._bundle)
        assert "A" in win.canvas.data and win._worker is w2

        # 懒加载文件解码后目录时间被回填（跨度差几毫秒）不算换了数据源：
        # 仍保留已绘曲线（旧实现会把曲线清空、反复显示「加载中…」）
        from dataclasses import replace

        rec2.catalog = tuple(
            replace(m, t_min=0.001, t_max=0.999) for m in rec2.catalog
        )
        win.set_bundle(win._bundle)
        assert "A" in win.canvas.data
        assert win._worker is w2
        assert win._spans[0].origin == pytest.approx(0.001)
    finally:
        win.close()


# ---------------------------------------------------------------------- 日志
def test_setup_logging_writes_utf8_file_with_scene(tmp_path, monkeypatch):
    from shiftscope.core import logging_setup as ls

    root = logging.getLogger()
    saved = list(root.handlers)
    for h in saved:
        root.removeHandler(h)
    monkeypatch.setattr(ls, "_configured", False)
    monkeypatch.setattr(ls, "_current_file", None)
    monkeypatch.setenv("SHIFTSCOPE_LOG_DIR", str(tmp_path / "logs"))
    try:
        path = ls.setup_logging()
        assert path is not None and path.exists()
        logging.getLogger("shiftscope.test").info(
            "测试消息: 用户选择 D:/中文目录/换挡.blf"
        )
        for h in root.handlers:
            h.flush()
        text = path.read_text(encoding="utf-8")
        assert "ShiftScope 启动 pid=" in text
        assert "帧缓存上限" in text
        assert "测试消息: 用户选择 D:/中文目录/换挡.blf" in text
        assert ls.current_log_file() == path
        # 重复调用幂等：不再新建第二个文件
        assert ls.setup_logging() == path
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        for h in saved:
            root.addHandler(h)
        ls._configured = False
        ls._current_file = None


def test_sniff_binary_header_gives_dlp_hint(tmp_path):
    from shiftscope.ingest.sniff import sniff_format

    enc = tmp_path / "加密文件.blf"
    enc.write_bytes(bytes([0x18, 0x1B, 0x03, 0x1A, 0x15, 0x10, 0x19, 0x7C, 0x0A, 0x19]) + b"\x00" * 40)
    with pytest.raises(FormatNotRecognizedError) as ei:
        sniff_format(str(enc))
    msg = str(ei.value)
    assert "无法识别文件格式" in msg and "前 32 字节 hex" in msg
    assert "疑似被加密/DLP" in msg

    # 普通文本垃圾没有 DLP 提示（避免误导演示）
    plain = tmp_path / "plain.csv"
    plain.write_text("just some text\nnothing here\n", encoding="utf-8")
    with pytest.raises(FormatNotRecognizedError) as ei2:
        sniff_format(str(plain))
    assert "疑似被加密/DLP" not in str(ei2.value)


def test_signal_runs_lossless_and_cached():
    """行程压缩缓存：精确等值段、无精度损失、重复调用直接复用同一对象。"""
    import numpy as np
    from shiftscope.core.models import SignalSeries

    t = np.array([0.0, 0.1, 0.2, 0.3, 0.4, 0.5], dtype=np.float64)
    v = np.array([1.1234567, 1.1234567, 2.0, 2.0, 1.1234567, 1.1234567])
    s = SignalSeries("X", t, v)
    starts, vals = s.runs()
    # 时间点精确保留 float64；数值按项目契约 norm_value 统一 6 位小数
    assert starts.tolist() == [0, 2, 4]
    assert vals == [1.123457, 2.0, 1.123457]
    assert s.runs()[0] is starts and s.runs()[1] is vals

    # 字符串枚举（MDF3 bytes 数组）：同样无损压缩
    sb = SignalSeries("E", t, np.array([b"A"] * 3 + [b"B"] * 3, dtype="S8"))
    starts_b, vals_b = sb.runs()
    assert starts_b.tolist() == [0, 3]
    assert vals_b == ["A", "B"]

    # 从行程展开的逐点值与按 norm_value 归一后的原始序列逐值一致
    expanded = np.repeat(np.asarray(vals, dtype=np.float64), np.diff(np.append(starts, len(v))))
    assert np.array_equal(expanded, np.round(v, 6))


def test_lossless_runs_and_explicit_approximate_runs(monkeypatch):
    """生产路径严格无损；显式有损近似仅供评估：频率触发、预算反解 ε、误差有界。"""
    import numpy as np
    from shiftscope.core.models import SignalSeries
    from shiftscope.core.run_compression import CompressionConfig

    rng = np.random.default_rng(7)
    n = 20000
    t = np.arange(n, dtype=np.float64) * 0.01  # 200s
    # 斜坡 + 周期波动 + 小抖动：无损 RLE 几乎每段都变
    v = 1000.0 * np.sin(t / 20.0) + 0.5 * t + rng.normal(0, 2.0, n)
    s = SignalSeries("Speed", t, v, unit="rpm")
    lossless_runs = s.runs()[0].size
    assert lossless_runs > 0.9 * n

    # 生产默认路径：严格无损，逐点复原完全一致
    cr_lossless = s.compressed_runs()
    assert cr_lossless.approx is False and cr_lossless.max_error == 0.0
    assert cr_lossless.n_runs == lossless_runs
    assert s.compressed_runs() is cr_lossless
    segs_lossless = s.state_segments()
    expanded_lossless = np.repeat(
        np.asarray(cr_lossless.values, dtype=np.float64),
        np.diff(np.append(cr_lossless.starts, n)),
    )
    assert np.array_equal(expanded_lossless, np.round(v, 6))
    assert segs_lossless[0][0] == t[0]
    assert segs_lossless[-1][1] == t[-1] + (t[-1] - t[-2])
    assert all(segs_lossless[i][1] == segs_lossless[i + 1][0]
               for i in range(len(segs_lossless) - 1))
    # 精确取值不受压缩影响
    for ts in (0.0, 10.17, 99.5, t[-1]):
        assert s.value_at(ts) == round(float(v[int(np.searchsorted(t, ts, side="right")) - 1]), 6)

    # 显式有损近似（仅评估）：频率触发、预算反解 ε、误差有界、代表值为实测值
    cfg = CompressionConfig(enabled=True, trigger_runs_per_s=5.0, target_runs_per_s=2.0)
    cr = s.approximate_runs(cfg)
    assert cr.approx is True
    assert cr.lossless_runs == lossless_runs
    assert cr.n_runs <= cr.budget <= 400
    assert cr.n_runs < lossless_runs // 10
    assert cr.budget_met is True
    assert cr.eps > 0
    assert cr.max_error <= 2 * cr.eps + 1e-9
    assert set(cr.values).issubset(set(np.round(v, 6).tolist()))
    expanded = np.repeat(np.asarray(cr.values, dtype=np.float64),
                         np.diff(np.append(cr.starts, n)))
    assert np.isclose(np.max(np.abs(np.round(v, 6) - expanded)), cr.max_error)


def test_adaptive_run_compression_discrete_and_threshold(monkeypatch):
    """离散状态/低频信号不触发压缩；开关与触发阈值生效；缓存复用。"""
    import numpy as np
    from shiftscope.core.models import SignalSeries
    from shiftscope.core.run_compression import CompressionConfig

    t = np.arange(1000, dtype=np.float64) * 0.01
    v = np.array([0.0] * 300 + [1.0] * 400 + [2.0] * 300)
    s = SignalSeries("Gear", t, v)
    cr = s.compressed_runs()
    assert cr.approx is False and cr.max_error == 0.0 and cr.eps == 0.0
    assert cr.n_runs == 3 and cr.values == [0.0, 1.0, 2.0]
    assert s.compressed_runs() is cr
    assert s.approximate_runs().approx is False

    # 字符串枚举：无损、零误差
    sb = SignalSeries("State", t, np.array([b"A"] * 500 + [b"B"] * 500, dtype="S4"))
    crb = sb.compressed_runs()
    assert crb.approx is False and crb.max_error == 0.0 and crb.values == ["A", "B"]

    # 高频信号：默认关闭 / 提高触发阈值 均退回无损
    rng = np.random.default_rng(3)
    vv = rng.normal(0, 1, 5000)
    st = np.arange(5000, dtype=np.float64) * 0.01
    sh = SignalSeries("Noisy", st, vv)
    assert sh.compressed_runs().approx is False
    assert sh.approximate_runs(CompressionConfig(enabled=False)).approx is False
    assert sh.approximate_runs(CompressionConfig(trigger_runs_per_s=1e9)).approx is False
    assert sh.approximate_runs(CompressionConfig(
        enabled=True, target_runs_per_s=50.0)).n_runs < sh.runs()[0].size

    # 显式开启环境变量时，approximate_runs 才走有损；生产路径仍无损
    monkeypatch.setenv("SHIFTSCOPE_COMPRESS_CONTINUOUS", "1")
    s2 = SignalSeries("Noisy2", st, vv)
    assert s2.compressed_runs().approx is False
    assert s2.approximate_runs().approx is True


def test_full_flow_no_duplicate_full_reads(tmp_path, qapp, monkeypatch):
    """完整链路审计：出现值/曲线/分析/导出/复看/复算均不重复全量解码信号。"""
    import numpy as np
    from types import SimpleNamespace

    from shiftscope import ingest
    from shiftscope.app.signal_curves_window import CurveLoaderWorker
    from shiftscope.core import ChannelConfig, EngineConfig, ValueDef, KIND_PHASE
    from shiftscope.engine import DefaultEngine
    from shiftscope.report import XlsxExporter

    monkeypatch.setattr(ingest.cache, "_cache_dir", lambda: tmp_path / "cache")
    paths = []
    for k in range(3):
        n = 120
        t = np.arange(n, dtype=np.float64) * 0.01
        state = np.where(t < 0.6, 0, 1)
        cont = np.round(100 * np.sin(t) + k, 6)
        other = np.full(n, 2.0)
        p = tmp_path / f"flow_{k}.csv"
        p.write_text(
            "Time,State,Cont,Other\n"
            + "\n".join(f"{ti:.6f},{si},{ci:.6f},{oi}" for ti, si, ci, oi in
                        zip(t, state, cont, other)) + "\n",
            encoding="utf-8",
        )
        paths.append(str(p))

    decodes: dict[tuple[str, str], int] = {}
    orig_get = Recording.get

    def counted_get(self, name):
        before = self.cache_misses
        try:
            return orig_get(self, name)
        finally:
            if self.cache_misses > before:
                key = (self.file, name)
                decodes[key] = decodes.get(key, 0) + 1

    monkeypatch.setattr(Recording, "get", counted_get)
    bundle = ingest.open_many(paths)
    recs = bundle.recordings
    spans = [SimpleNamespace(origin=0.0) for _ in recs]
    curve = CurveLoaderWorker(None, spans, recordings=recs)

    # ① 出现值
    for rec in recs:
        for name in ("State", "Other"):
            rec.get(name)
    # ② 曲线首绘 + 同源复绘
    curve._load_batch(["State", "Cont"])
    curve._load_batch(["State", "Cont"])
    # ③ 分析 + 导出
    cfg = EngineConfig(
        name="flow",
        channels=[ChannelConfig("ch", "State", "Other", other_signals=["Cont"])],
        values=[ValueDef("State", 0.0, KIND_PHASE, "摘档"),
                ValueDef("State", 1.0, KIND_PHASE, "进档")],
        event_gap_s=0.5, glitch_ms=5.0, min_shift_ms=30.0, min_phase_ms=8.0,
    )
    result = DefaultEngine().analyze(bundle, cfg)
    XlsxExporter().export(result, str(tmp_path / "out.xlsx"))
    # ④ 再分析 + 再看新信号 + 复绘
    DefaultEngine().analyze(bundle, cfg)
    curve._load_batch(["Other", "Cont"])
    curve._load_batch(["State", "Cont", "Other"])

    # CSV 为 eager 解析（打开时一次成型，后续全部命中内存）；
    # 无论 eager 还是 lazy，任何 (文件, 信号) 都不允许重复解码超过一次。
    assert all(n <= 1 for n in decodes.values()), f"存在重复全量解码: {decodes}"
    assert sum(r.cache_hits for r in recs) > 20


def test_column_cache_roundtrip_hits_on_reopen_and_misses_after_change(tmp_path, monkeypatch):
    """按 (文件签名, 信号) 的列缓存：首开解码落盘，再开命中不再解码，文件变化失效。"""
    from shiftscope.ingest import cache as cache_mod
    from shiftscope.ingest import column_cache, open_many
    from shiftscope.ingest.can_source import _CanSignalLoader

    blf = DATA_ROOT / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF"
    dbc = DATA_ROOT / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not (blf.is_file() and dbc.is_file()):
        pytest.skip("BLF/DBC 测试数据不可用")

    monkeypatch.setenv("SHIFTSCOPE_SIGNAL_CACHE_MB", "64")
    monkeypatch.setattr(cache_mod, "_cache_dir", lambda: tmp_path / "cache")
    b1 = open_many([str(blf)], dbc_paths=[str(dbc)])
    r1 = b1.recordings[0]
    name = next(m.name for m in r1.catalog if m.sample_count > 0)
    s1 = r1.get(name)
    sig_dir = tmp_path / "cache" / "signals"
    files = list(sig_dir.glob("*.sig.npz"))
    assert len(files) == 1
    # 只缓存取过的那个信号，其余信号未解码
    assert list(r1._cache) == [name]

    # 再开同一文件：命中列缓存，内层解码器不应被调用
    b2 = open_many([str(blf)], dbc_paths=[str(dbc)])
    r2 = b2.recordings[0]
    def _boom(self, *a, **k):
        raise AssertionError("列缓存命中时不应再触发解码")
    orig_call = _CanSignalLoader.__call__
    monkeypatch.setattr(_CanSignalLoader, "__call__", _boom)
    s2 = r2.get(name)
    assert np.array_equal(s2.t, s1.t) and np.array_equal(s2.v, s1.v)
    assert r2.cache_misses == 1 and list(r2._cache) == [name]
    monkeypatch.setattr(_CanSignalLoader, "__call__", orig_call)

    # 另一路径的同内容文件：签名不同 → 不串用缓存，独立解码落盘
    other = tmp_path / "copy_blf.bin"
    shutil.copyfile(blf, other)
    b3 = open_many([str(other)], dbc_paths=[str(dbc)])
    r3 = b3.recordings[0]
    s3 = r3.get(name)
    assert np.array_equal(s3.t, s1.t) and np.array_equal(s3.v, s1.v)
    assert len(list(sig_dir.glob("*.sig.npz"))) == 2


def test_column_cache_used_by_batch_get_many(tmp_path, monkeypatch):
    """批量取数同样走磁盘列缓存：未命中批量解码并落盘，再次批量取数不再触发解码。"""
    from shiftscope.ingest import cache as cache_mod
    from shiftscope.ingest import column_cache, open_many
    from shiftscope.ingest.can_source import _CanSignalLoader

    blf = DATA_ROOT / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF"
    dbc = DATA_ROOT / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not (blf.is_file() and dbc.is_file()):
        pytest.skip("BLF/DBC 测试数据不可用")

    monkeypatch.setenv("SHIFTSCOPE_SIGNAL_CACHE_MB", "64")
    monkeypatch.setattr(cache_mod, "_cache_dir", lambda: tmp_path / "cache")
    b1 = open_many([str(blf)], dbc_paths=[str(dbc)])
    r1 = b1.recordings[0]
    names = [m.name for m in r1.catalog if m.sample_count > 0][:3]
    got = r1.get_many(names)
    assert set(got) == set(names)
    sig_dir = tmp_path / "cache" / "signals"
    assert len(list(sig_dir.glob("*.sig.npz"))) == len(names)

    # 再开同一文件批量取数：全部命中磁盘列缓存，内层解码器不应被调用
    b2 = open_many([str(blf)], dbc_paths=[str(dbc)])
    r2 = b2.recordings[0]

    def _boom(*a, **k):
        raise AssertionError("列缓存命中时不应再触发批量/单个解码")

    orig_many = _CanSignalLoader.get_many
    orig_call = _CanSignalLoader.__call__
    monkeypatch.setattr(_CanSignalLoader, "get_many", _boom)
    monkeypatch.setattr(_CanSignalLoader, "__call__", _boom)
    got2 = r2.get_many(names)
    for n in names:
        assert np.array_equal(got2[n].t, got[n].t)
        assert np.array_equal(got2[n].v, got[n].v, equal_nan=True)
    monkeypatch.setattr(_CanSignalLoader, "get_many", orig_many)
    monkeypatch.setattr(_CanSignalLoader, "__call__", orig_call)


def test_asc_get_many_single_pass_matches_single_get(tmp_path, monkeypatch):
    """ASC 批量取数合并为一次文件读取，逐信号与单取结果一致。"""
    from shiftscope.ingest import cache as cache_mod, open_many
    from shiftscope.ingest import _shiftscope_native as native

    if not hasattr(native, "asc_read_at"):
        pytest.skip("原生扩展未包含 asc_read_at")
    asc = DATA_ROOT / "asc" / "自学习三.asc"
    dbc = DATA_ROOT / "dbc" / "EP35D4_KT5P_DFCV.dbc"
    if not (asc.is_file() and dbc.is_file()):
        pytest.skip("ASC/DBC 测试数据不可用")
    monkeypatch.setenv("SHIFTSCOPE_SIGNAL_CACHE_MB", "64")
    monkeypatch.setattr(cache_mod, "_cache_dir", lambda: tmp_path / "cache")

    b1 = open_many([str(asc)], dbc_paths=[str(dbc)])
    rec1 = b1.recordings[0]
    cands = [m for m in rec1.catalog if m.sample_count > 0]
    # 取不同报文的前几个信号（覆盖多 fid 合并路径）
    picked, seen = [], set()
    for m in cands:
        fid = rec1._loader._index.get(m.name, (None,))[0]
        if fid not in seen:
            seen.add(fid)
            picked.append(m.name)
        if len(picked) == 3:
            break
    assert len(picked) >= 2
    got = rec1.get_many(picked)
    b2 = open_many([str(asc)], dbc_paths=[str(dbc)])
    rec2 = b2.recordings[0]
    for name in picked:
        ref = rec2.get(name)
        assert np.array_equal(got[name].t, ref.t), name
        assert np.array_equal(got[name].v, ref.v, equal_nan=True), name
