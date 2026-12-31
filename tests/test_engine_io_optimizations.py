"""晚开始信号覆盖检查（B）、CSV/ASCI 解析引擎与列式缓存回归测试。"""
from __future__ import annotations

import logging
import os
import shutil

import numpy as np
import pytest

from shiftscope.core import (
    DataBundle,
    EngineConfig,
    KIND_GEAR,
    KIND_IDLE,
    KIND_PHASE,
    PhaseSegment,
    Recording,
    ShiftEvent,
    SignalMeta,
    SignalSeries,
    ValueDef,
)
from shiftscope.core.config import ChannelConfig
from shiftscope.engine.assembler import assemble_events, split_events_by_phase_gaps
from shiftscope.engine.pipeline import DefaultEngine, _check_value_ranges
from shiftscope.engine.resolver import Resolver
from shiftscope.engine.segmenter import _batch_values_at, semantic_segments


# ---- 晚开始信号：value_at 兼容保留，但引擎/输出边界做覆盖检查 ----


def test_covered_and_value_at_or_none():
    s = SignalSeries("a", [1.0, 2.0], [10, 20])
    assert not s.covered(0.999)
    assert s.covered(1.0) and s.covered(99.0)
    assert s.value_at_or_none(0.5) is None
    assert s.value_at_or_none(1.5) == 10
    # 兼容旧约定
    assert s.value_at(0.5) == 10
    empty = SignalSeries("e", [], [])
    assert not empty.covered(0.0)
    assert empty.value_at_or_none(0.0) is None


def test_batch_values_at_marks_uncovered_as_none():
    s = SignalSeries("X", [1.0, 2.0], [5.0, 6.0])
    assert _batch_values_at(s, [0.0, 1.0, 1.5, 2.0, 3.0]) == [
        None, 5.0, 5.0, 6.0, 6.0,
    ]
    # 字符串枚举同样不向前外推
    e = SignalSeries("E", [2.0], np.array(["On"], dtype=object))
    assert _batch_values_at(e, [0.0, 2.0]) == [None, "On"]


def test_late_current_gear_is_unknown_not_v0():
    """事件起点早于当前档信号首采样：不得用 v[0] 判同档而丢弃事件。"""
    tgt = SignalSeries("Tgt", [0.0, 1.0, 2.0], [1.0, 2.0, 2.0])
    cur = SignalSeries("Cur", [1.5, 2.0], [2.0, 2.0])  # 晚开始，v[0] 恰好等于目标档
    ch = ChannelConfig("C", current_gear_signal="Cur", target_gear_signal="Tgt")
    cfg = EngineConfig(
        channels=[ch],
        values=[
            ValueDef("Tgt", 1, KIND_GEAR, "1档", 1),
            ValueDef("Tgt", 2, KIND_GEAR, "2档", 2),
            ValueDef("Cur", 2, KIND_GEAR, "2档", 2),
        ],
    )
    issues = []
    evs = assemble_events(
        "f.csv", ch, cfg, Resolver(cfg, issues), issues, [],
        {"Tgt": tgt, "Cur": cur}, 0.0, 3.0,
    )
    assert len(evs) == 1
    assert evs[0].from_gear == "未标注"
    assert evs[0].to_gear == "2档"
    assert any(i.code == "GEAR_UNCOVERED" for i in issues)
    # 不会拿 Cur=2 去触发 UNLABELLED_VALUE
    assert not any(i.code == "UNLABELLED_VALUE" for i in issues)


def test_late_gears_leave_segment_table_blank_and_partial_endpoint_placeholder():
    """分段表档位未覆盖留 '/'；事件端点只在覆盖范围外留 '/'，不编造 v[0]。"""
    St = SignalSeries("St", [0.0, 0.1, 0.2, 0.4], [3.0, 0.0, 0.0, 0.0])
    Tgt = SignalSeries("Tgt", [0.0, 0.05, 0.3], [0.0, 1.0, 1.0])
    Cur = SignalSeries("Cur", [0.2, 0.4], [0.0, 1.0])       # 事件起点 0.05 早于它
    Temp = SignalSeries("Temp", [0.06, 0.1, 0.2], [100.0, 200.0, 300.0])
    series = {"St": St, "Tgt": Tgt, "Cur": Cur, "Temp": Temp}
    catalog = [
        SignalMeta(
            name=s.name, sample_count=len(s), t_min=s.t_start, t_max=s.t_end,
            observed_values=tuple(sorted(set(float(x) for x in s.v))),
        )
        for s in series.values()
    ]
    rec = Recording("f.csv", "csv", catalog, series=series)
    ch = ChannelConfig(
        "C", current_gear_signal="Cur", target_gear_signal="Tgt",
        state_signal="St", other_signals=["Temp"],
    )
    cfg = EngineConfig(
        name="coverage",
        channels=[ch],
        values=[
            ValueDef("St", 3, KIND_PHASE, "进档"),
            ValueDef("St", 0, KIND_IDLE, "空闲"),
            ValueDef("Tgt", 0, KIND_GEAR, "空档", 0),
            ValueDef("Tgt", 1, KIND_GEAR, "1档", 1),
            ValueDef("Cur", 0, KIND_GEAR, "空档", 0),
            ValueDef("Cur", 1, KIND_GEAR, "1档", 1),
        ],
    )
    cfg.validate()
    out = DefaultEngine().analyze(DataBundle([rec]), cfg)
    assert len(out.events) == 1
    ev = out.events[0]
    # 事件由当前档实际变化定义：Cur 0→1（空档→1档），不再用窗口端点外推档位
    assert ev.from_gear == "空档" and ev.to_gear == "1档"
    # Temp 在 ev.t0=0 尚未开始、在 ev.t1=0.1 已覆盖
    assert ev.signal_endpoints["Temp"] == ("/", 200.0)

    seg_tbl, ev_tbl = out.stat_tables
    row = seg_tbl.rows[0]
    # 阶段段 t0=0 早于 Cur 首采样 0.2 → 当前档两列留 "/"
    assert row[seg_tbl.columns.index("当前档值")] == "/"
    assert row[seg_tbl.columns.index("当前档含义")] == "/"
    # Temp 也晚于段起点 0 → 连续量列留 "/"
    assert row[seg_tbl.columns.index("Temp")] == "/"

    erow = ev_tbl.rows[0]
    assert erow[ev_tbl.columns.index("Temp起始值")] == "/"
    assert erow[ev_tbl.columns.index("Temp结束值")] == "200"


def test_abnormal_range_skips_window_without_samples():
    """事件窗口内无采样（早于信号首采样）→ 跳过，不拿 v[0] 兜底误报。"""
    ev = ShiftEvent(1, "C", "f", 0.0, 1.0, "1", "2")
    ch = ChannelConfig("C", abnormal_value_ranges={"S": (None, -1.0)})
    s = SignalSeries("S", [5.0, 6.0], [0.0, 0.0])
    _check_value_ranges([ev], ch, {"S": s})
    assert ev.abnormal == []
    # 窗口内确有采样时仍正常判定
    ev2 = ShiftEvent(2, "C", "f", 5.0, 6.0, "1", "2")
    _check_value_ranges([ev2], ch, {"S": s})
    assert any("S" in a and "max" in a for a in ev2.abnormal)


def test_split_events_does_not_extrapolate_late_gears():
    """拆分出的后段事件起点早于档位信号首采样时保持原标签，不拿 v[0] 覆盖。"""

    def seg(t0, t1, label):
        return PhaseSegment(
            "St", channel="C", file="f", t0=t0, t1=t1,
            raw_value=label, label=label, kind=KIND_PHASE,
        )

    cfg = EngineConfig(
        channels=[ChannelConfig("C", current_gear_signal="Cur",
                                target_gear_signal="Tgt", state_signal="St")],
        values=[
            ValueDef("Cur", 1, KIND_GEAR, "1档", 1),
            ValueDef("Cur", 2, KIND_GEAR, "2档", 2),
            ValueDef("Tgt", 1, KIND_GEAR, "1档", 1),
            ValueDef("Tgt", 2, KIND_GEAR, "2档", 2),
            ValueDef("St", "降扭", KIND_PHASE, "降扭"),
            ValueDef("St", "进档", KIND_PHASE, "进档"),
        ],
        min_phase_ms=20.0, glitch_ms=5.0,
    )
    ev = ShiftEvent(1, "C", "f", 1.0, 1.9, "1档", "2档")
    ev.phases = [
        seg(1.0, 1.1, "降扭"), seg(1.1, 1.3, "进档"),
        seg(1.4, 1.5, "降扭"), seg(1.5, 1.7, "进档"),
    ]
    # 档位信号从 5s 才开始，值是 2档；若不检查覆盖会把后段重标成 2档→2档
    late_cur = SignalSeries("Cur", [5.0, 6.0], [2.0, 2.0])
    late_tgt = SignalSeries("Tgt", [5.0, 6.0], [2.0, 2.0])
    out = split_events_by_phase_gaps(
        [ev], cfg, Resolver(cfg, []), {"Cur": late_cur, "Tgt": late_tgt},
    )
    assert len(out) == 2
    assert (out[1].from_gear, out[1].to_gear) == ("1档", "2档")


def test_semantic_segments_late_gear_extra_blank():
    """semantic_segments 不在覆盖范围外填档位标签。"""
    st = SignalSeries("St", [0.0, 0.5, 1.0], [1.0, 2.0, 0.0])
    tgt = SignalSeries("Tgt", [2.0, 2.5], [10.0, 20.0])
    ch = ChannelConfig("C", state_signal="St", target_gear_signal="Tgt")
    cfg = EngineConfig(
        channels=[ch],
        values=[
            ValueDef("St", 1, KIND_PHASE, "降扭"),
            ValueDef("St", 2, KIND_PHASE, "进档"),
            ValueDef("St", 0, KIND_IDLE, "空闲"),
            ValueDef("Tgt", 10, KIND_GEAR, "1档", 1),
            ValueDef("Tgt", 20, KIND_GEAR, "2档", 2),
        ],
    )
    segs = semantic_segments(
        "f", "C", "St", st, tgt, None, cfg, Resolver(cfg, []),
    )
    assert segs and all(s.target_gear == "" for s in segs)


# ---- 解析引擎：PyArrow 唯一引擎（边缘输入语义 + 缺依赖/坏字节处理） ----


@pytest.mark.parametrize(
    "name,content,fmt,enc",
    [
        ("basic.csv", "time,A,B\n0,1,10\n1,2,20\n2,3,30\n", "csv", "utf-8"),
        ("late.csv", "time,A,State,B\n0,1,,10\n1,2,,\n2,3,X,30\n3,4,,40\n", "csv", "utf-8"),
        ("mixed.csv", "time,Gear,Mode\n0,1,On\n1,2,Off\n2,Err,On\n3,,Off\n4,3,On\n", "csv", "utf-8"),
        ("lead_mixed.csv", "time,A,Gear\n0,10,Err\n1,20,1\n2,30,2\n", "csv", "utf-8"),
        ("enum_stray.csv", "time,State\n0,On\n1,Off\n2,1\n3,On\n", "csv", "utf-8"),
        ("rollback.csv", "time,State,Temp\n0.0,No,20\n1.0,Dis,21\n0.5,Spd,22\n1.0,Adv,23\n", "csv", "utf-8"),
        ("empty_col.csv", "time,A,Empty\n0,1,\n1,2,-\n2,3,nan\n", "csv", "utf-8"),
        ("bad_rows.csv", "time,A,B\n0,1,2\n1,x\n2,3,4,5\n3,4,5\n4,,\n", "csv", "utf-8"),
        ("only_header.csv", "time,A\n", "csv", "utf-8"),
        ("no_numeric_time.csv", "time,A\nfoo,1\nbar,2\n", "csv", "utf-8"),
        ("time_mid.csv", "A,time,B\n1,0,10\n2,1,20\n3,2,30\n", "csv", "utf-8"),
        ("semi.csv", "time;A;B\n0;1;2\n1;3;4\n", "csv", "utf-8"),
        ("gbk.csv", "时间,A\n0,1\n1,2\n", "csv", "gbk"),
        ("utf16.csv", "time,A\n0,1\n1,2\n", "csv", "utf-16"),
        (
            "sample.asci",
            "ETAS ASCI\nTime\tA\tState\ndouble\tfloat\tstring\n0\t1\tX\n1\t2\tY\n",
            "asci", "utf-8",
        ),
        (
            "meta.asci",
            "Header\nTime\tA\tB\nunit\tunit\tunit\ndouble\tfloat\tfloat\n0\t1\t2\n1\t\t3\n2\t4\t5\n",
            "asci", "utf-8",
        ),
        (
            # 短行/元数据行：类型行文字不能漏进字符串列作为前值
            "ascii_short.asci",
            "Time\tA\tState\tdouble\tfloat\tstring\n0\t1\n1\t2\tY\n",
            "asci", "utf-8",
        ),
        (
            # 下划线数字、特殊字面量与字符串枚举混合
            "odd_tokens.csv",
            "time,A,B,State\n0,1_000,inf,x\n1,NaN,-nan,On\n2,,0x10,\n3,2,3.5,Off\n",
            "csv", "utf-8",
        ),
    ],
)
def test_arrow_engine_edge_cases(tmp_path, name, content, fmt, enc):
    from shiftscope.ingest.text_source import open_text

    p = tmp_path / name
    p.write_bytes(content.encode(enc))
    rec = open_text(str(p), fmt).recordings[0]
    assert [m.name for m in rec.catalog] == list(rec.signal_names())
    for meta in rec.catalog:
        s = rec.get(meta.name)
        assert len(s.t) == len(s.v) == meta.sample_count
        assert s.t.dtype == np.float64
        assert s.v.dtype in (np.float64, object)
        if s.t.size:
            assert meta.t_min == float(s.t[0]) and meta.t_max == float(s.t[-1])
        assert s.t.size <= 1 or bool((np.diff(s.t) > 0).all())
    if name == "mixed.csv":
        assert rec.get("Gear").v.dtype == np.float64
        assert rec.get("Mode").v.dtype == object
    if name == "enum_stray.csv":
        assert rec.get("State").v.dtype == object
    if name == "empty_col.csv":
        assert len(rec.get("Empty")) == 0
        assert len(rec.get("A")) == 3
    if name == "bad_rows.csv":
        # 列数多于表头的行被跳过，短行按缺失补齐 → 时间轴为 0,1,3,4
        assert list(rec.get("A").t) == [0.0, 1.0, 3.0, 4.0]


def test_open_text_uses_arrow_and_requires_pyarrow(monkeypatch, tmp_path):
    import sys

    import shiftscope.ingest.text_source as ts
    from shiftscope.core.errors import ShiftScopeError

    p = tmp_path / "f.csv"
    p.write_text("time,A\n0,1\n1,2\n", encoding="utf-8")
    calls = []
    real_arrow = ts._open_text_arrow

    def spy_arrow(path, fmt):
        calls.append("arrow")
        return real_arrow(path, fmt)

    monkeypatch.setattr(ts, "_open_text_arrow", spy_arrow)
    ts.open_text(str(p), "csv")
    assert calls == ["arrow"]
    assert not hasattr(ts, "_open_text_pandas")

    # pyarrow 是硬依赖：缺失时明确报错，不再静默降级到第二套引擎
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    with pytest.raises(ShiftScopeError, match="pyarrow"):
        ts.open_text(str(p), "csv")


def test_arrow_cleans_invalid_bytes_and_retries(tmp_path, caplog):
    from shiftscope.ingest.text_source import open_text

    # 非法字节位于 64KB 预读块之后：编码探测按 UTF-8 通过，Arrow 读全文时报非法 UTF-8，
    # 再走 errors="replace" 清洗重试。
    p = tmp_path / "bad_utf8.csv"
    head = b"time,A,State\n"
    rows = b"".join(b"%d,%d,On\n" % (i, i) for i in range(9000))
    assert len(head) + len(rows) > 65536
    p.write_bytes(head + rows + b"9000,9000,\xff\n9001,9001,Off\n")
    with caplog.at_level(logging.WARNING, logger="shiftscope.ingest.text_source"):
        rec = open_text(str(p), "csv").recordings[0]
    assert len(rec.get("State")) == 9002
    assert rec.get("State").t[-1] == 9001.0
    assert rec.get("State").v.dtype == object
    assert any("容错解码" in r.getMessage() for r in caplog.records)


def test_arrow_reads_header_beyond_head_block(tmp_path):
    from shiftscope.ingest.text_source import open_text

    p = tmp_path / "blank_prefix.csv"
    p.write_text("\n" * 70000 + "time,A\n0,1\n1,2\n", encoding="utf-8")
    rec = open_text(str(p), "csv").recordings[0]
    assert list(rec.get("A").t) == [0.0, 1.0]
    assert list(rec.get("A").v) == [1.0, 2.0]


# ---- 列式缓存：manifest + 每信号 .npy，命中时惰性加载 ----


def test_columnar_cache_roundtrip_lazy_and_late_signal(tmp_path, monkeypatch):
    import shiftscope.ingest.cache as cache_mod
    from shiftscope.ingest import open_any

    monkeypatch.setattr(cache_mod, "_cache_dir", lambda: tmp_path / "cache")
    p = tmp_path / "data.csv"
    p.write_text(
        "time,A,State,Late\n"
        "0,1,On,\n"
        "1,2,Off,\n"
        "2,3,On,5\n"
        "3,4,Off,6\n",
        encoding="utf-8",
    )
    b1 = open_any(str(p))
    r1 = b1.recordings[0]
    assert r1._loader is None  # 首次解析为 eager
    key = cache_mod.cache_key(str(p), "csv")
    entry = tmp_path / "cache" / f"{key}.col"
    assert (entry / "manifest.pkl").is_file()
    files = sorted(x.name for x in entry.iterdir())
    # 3 个数据信号，A/State 共享同一时间轴，Late 从第 3 行起单独一份 → 2 个 t 文件
    assert sum(f.startswith("t_") for f in files) == 2
    assert sum(f.startswith("v_") for f in files) == 3

    b2 = open_any(str(p))  # 命中缓存
    r2 = b2.recordings[0]
    assert r2._loader is not None
    assert r2._cache == {}  # 未访问任何信号前不加载数组
    # 只访问一个信号时只加载该信号
    late = r2.get("Late")
    assert list(r2._cache) == ["Late"]
    assert list(late.t) == [2.0, 3.0]
    assert list(late.v) == [5.0, 6.0]
    for m1, m2 in zip(r1.catalog, r2.catalog):
        assert m1 == m2
    for name in r1.signal_names():
        s1, s2 = r1.get(name), r2.get(name)
        assert np.array_equal(s1.t, s2.t) and np.array_equal(s1.v, s2.v)
        assert s1.v.dtype == s2.v.dtype

    # 文件变更 → key 变化、缓存失效重解析
    p.write_text("time,A\n0,9\n", encoding="utf-8")
    os.utime(p, (2e9, 2e9))
    b3 = open_any(str(p))
    r3 = b3.recordings[0]
    assert r3.file == os.path.abspath(str(p))
    assert list(r3.get("A").v) == [9.0]
    assert r3.signal_names() == ["A"]


def test_columnar_cache_corruption_falls_back_to_reparse(tmp_path, monkeypatch):
    import shiftscope.ingest.cache as cache_mod
    from shiftscope.ingest import open_any

    monkeypatch.setattr(cache_mod, "_cache_dir", lambda: tmp_path / "cache")
    p = tmp_path / "data.csv"
    p.write_text("time,A\n0,1\n1,2\n", encoding="utf-8")
    open_any(str(p))
    key = cache_mod.cache_key(str(p), "csv")
    entry = tmp_path / "cache" / f"{key}.col"

    # manifest 损坏
    (entry / "manifest.pkl").write_bytes(b"not a pickle")
    assert cache_mod.get_cached(key) is None
    b = open_any(str(p))
    assert list(b.recordings[0].get("A").v) == [1.0, 2.0]

    # 某个信号 .npy 数组损坏/截断 → get_cached 识别头部失败并重新解析
    v_file = next(entry.glob("v_*.npy"))
    v_file.write_bytes(b"")
    assert cache_mod.get_cached(key) is None
    b2 = open_any(str(p))
    assert list(b2.recordings[0].get("A").v) == [1.0, 2.0]
