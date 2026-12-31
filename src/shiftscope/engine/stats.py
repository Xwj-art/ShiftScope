"""engine.stats —— 两张输出表的构建（契约 §5.5）。

输出表结构由用户输入的值语义动态编排：
- 分段统计：**严格以阶段信号为主体**（只列阶段段）；别的信号在阶段信号后面加列：
  离散信号 → 「值」「含义」两列；连续信号 → 数值一列。
- 换挡事件：基础列 + cfg.phase_columns() 动态阶段列
"""

from __future__ import annotations

from shiftscope.core import (
    KIND_GEAR,
    KIND_PHASE,
    EngineConfig,
    PhaseSegment,
    ShiftEvent,
    SignalMeta,
    StatTable,
    Value,
    format_value,
    value_key,
)

SEGMENT_BASE_COLUMNS = [
    "通道", "文件", "信号", "段号", "起始(相对s)", "结束(相对s)", "持续(ms)",
    "信号值", "阶段", "轴", "跨缺口", "是否失败",
]
EVENT_BASE_COLUMNS = [
    "序号", "通道", "文件", "起始(相对s)", "结束(相对s)", "时长(ms)",
    "档位切换", "是否失败", "状态序列", "是否重复",
]

#: 时间基准说明：相对每个文件的最早采样，单文件即从 0 开始。
TIME_NOTE = "起始/结束时间均为相对时间：以每个文件的最早采样为 0（单文件从 0 开始）。"


def _relative(t: float, origin: float) -> float:
    """绝对时间戳 → 文件内相对秒数（原点=文件最早采样）。"""
    return round(float(t) - float(origin), 6)


def event_columns(cfg: EngineConfig) -> list[str]:
    """换挡事件表的列：基础列 + 用户标注出的阶段列（label 决定列名）。"""
    cols = list(EVENT_BASE_COLUMNS)
    for label, axis in cfg.phase_columns():
        cols.append(f"{axis}{label}(ms)")
    cols += ["未归属(ms)", "异常项"]
    return cols


def _other_signals(
    cfg: EngineConfig, metas: dict[str, SignalMeta] | None = None
) -> list[tuple[str, str, bool, bool]]:
    """分段统计附加列的信号列表：(signal, 显示名, 是否连续量, 是否档位)。

    顺序：当前档、目标档、其他信号（按通道声明顺序去重）。
    多通道时同名显示（如两个通道的「当前档」）会加通道名前缀区分。
    其他信号按 cfg.is_discrete 决定：连续量一列数值，离散量「值+含义」两列。
    """
    metas = metas or {}
    entries: list[tuple[str, str, bool, bool, str]] = []  # (sig, disp, is_cont, is_gear, ch_name)
    seen: set[str] = set()
    for ch in cfg.channels:
        for sig, disp in (
            (ch.current_gear_signal, "当前档"),
            (ch.target_gear_signal, "目标档"),
        ):
            if sig and sig not in seen:
                seen.add(sig)
                entries.append((sig, disp, False, True, ch.name))
        for sig in ch.other_signals:
            if sig and sig not in seen:
                seen.add(sig)
                disp = cfg.signal_labels.get(sig) or sig
                is_cont = not cfg.is_discrete(sig)
                entries.append((sig, disp, is_cont, False, ch.name))
    counts: dict[str, int] = {}
    for _sig, disp, _c, _g, _ch in entries:
        counts[disp] = counts.get(disp, 0) + 1
    out: list[tuple[str, str, bool, bool]] = []
    for sig, disp, is_cont, is_gear, ch_name in entries:
        name = f"{ch_name}·{disp}" if counts[disp] > 1 else disp
        out.append((sig, name, is_cont, is_gear))
    return out


def _code_of(meta: SignalMeta | None, value: Value) -> str:
    """枚举文本 → 真实数值码（来自 MDF3 转换表）；无则原样格式化。"""
    if meta is not None:
        k = value_key(value)
        for v, code in meta.value_codes:
            if value_key(v) == k:
                return format_value(code)
    return format_value(value)


def _fmt_num(v: Value) -> str:
    if isinstance(v, float):
        text = f"{v:.3f}".rstrip("0").rstrip(".")
        return text or "0"
    return format_value(v)


def build_segment_table(
    segments: list[PhaseSegment],
    cfg: EngineConfig,
    metas: dict[str, SignalMeta] | None = None,
    time_origins: dict[str, float] | None = None,
    file_labels: dict[str, str] | None = None,
) -> StatTable:
    """分段统计：只列阶段段；其他信号以列形式附加。时间按文件取相对值。

    file_labels: 文件路径 → 展示名（「序号. 文件名」，与曲线窗口文件胶囊一致）；
    未提供时原样写 file。
    """
    metas = metas or {}
    time_origins = time_origins or {}
    file_labels = file_labels or {}
    others = _other_signals(cfg, metas)
    columns = list(SEGMENT_BASE_COLUMNS)
    for _sig, disp, is_cont, _is_gear in others:
        if is_cont:
            columns.append(disp)
        else:
            columns += [f"{disp}值", f"{disp}含义"]

    phase_segs = [s for s in segments if s.kind == KIND_PHASE]
    phase_segs.sort(key=lambda x: (x.channel, x.file, x.source_signal, x.t0, x.t1))
    counters: dict[tuple[str, str, str], int] = {}
    rows: list[list] = []
    for s in phase_segs:
        key = (s.channel, s.file, s.source_signal)
        counters[key] = counters.get(key, 0) + 1
        origin = time_origins.get(s.file, 0.0)
        row: list = [
            s.channel, file_labels.get(s.file, s.file), s.source_signal, counters[key],
            _relative(s.t0, origin), _relative(s.t1, origin), round(s.duration_ms, 3),
            format_value(s.raw_value) if s.raw_value is not None else "",
            s.label, s.axis, "Y" if s.spans_gap else "",
            "Y" if s.is_failure else "",
        ]
        for sig, _disp, is_cont, is_gear in others:
            v = s.extra.get(sig)
            if v is None:
                row += ["/"] if is_cont else ["/", "/"]
                continue
            if is_cont:
                row.append(_fmt_num(v))
                continue
            vd = cfg.value_def(sig, v)
            label = vd.label if vd is not None else ""
            # 档位信号：值列直接写用户标注的档名（1档/2档），不再写原始信号码 120/119。
            if is_gear and vd is not None and vd.kind == KIND_GEAR and label:
                shown = label
            else:
                shown = _code_of(metas.get(sig), v)
            row += [shown, label or "/"]
        rows.append(row)
    return StatTable(name="分段统计", columns=columns, rows=rows, note=TIME_NOTE)


def build_event_table(
    events: list[ShiftEvent],
    cfg: EngineConfig,
    time_origins: dict[str, float] | None = None,
    metas: dict[str, SignalMeta] | None = None,
    file_labels: dict[str, str] | None = None,
) -> StatTable:
    time_origins = time_origins or {}
    metas = metas or {}
    file_labels = file_labels or {}
    cols = event_columns(cfg)
    # 每个「其他信号」在异常项之前加两列：起始值 / 结束值
    endpoint_signals = _other_signals(cfg, metas)
    endpoint_signals = [(sig, disp) for sig, disp, _c, _g in endpoint_signals
                        if any(sig in ev.signal_endpoints for ev in events)]
    insert_at = len(cols) - 1  # 异常项列之前
    endpoint_cols: list[str] = []
    for _sig, disp in endpoint_signals:
        endpoint_cols += [f"{disp}起始值", f"{disp}结束值"]
    cols = cols[:insert_at] + endpoint_cols + cols[insert_at:]
    rows: list[list] = []
    for ev in events:
        origin = time_origins.get(ev.file, 0.0)
        row: list = [
            ev.index, ev.channel, file_labels.get(ev.file, ev.file),
            _relative(ev.t0, origin), _relative(ev.t1, origin),
            round(ev.total_ms, 3), f"{ev.from_gear}→{ev.to_gear}",
            "Y" if ev.failed else "N", ev.state_sequence(),
            ev.repeated_detail if ev.repeated else "N",
        ]
        for label, axis in cfg.phase_columns():
            row.append(ev.phase_total_ms(label, axis))
        assigned = min(ev.assigned_ms(), ev.total_ms)
        row.append(round(max(0.0, ev.total_ms - assigned), 3))
        # 其他信号起始/结束值（与列顺序一致）
        for sig, _disp in endpoint_signals:
            ep = ev.signal_endpoints.get(sig)
            if ep is None:
                row += ["/", "/"]
            else:
                row += [_fmt_num(ep[0]), _fmt_num(ep[1])]
        row.append("; ".join(ev.abnormal) or "")
        rows.append(row)

    # 末尾按「通道 + 档位切换」追加各类换挡的平均值行（跨文件合并，不分文件）。
    # 序号列写非数字的「平均」：可视化解析时会自动跳过这些汇总行（它们不是事件）。
    # 平均值只统计已完成事件（done=True）：被文件末尾截断的未完成事件不计入，
    # 避免把半截换挡的时长混进均值。
    # 无阶段且窗口宽度为 0 的瞬时档位翻转已在组装阶段不列为事件；这里保留防御性
    # 过滤，避免外部直接构造的事件用 0ms 拉低同类均值。
    phase_cols = cfg.phase_columns()
    groups: dict[tuple[str, str], list[ShiftEvent]] = {}
    for ev in events:
        if not ev.done:
            continue
        if not ev.phases and ev.t1 - ev.t0 <= 1e-9:
            continue
        gkey = (ev.channel, f"{ev.from_gear}→{ev.to_gear}")
        groups.setdefault(gkey, []).append(ev)
    for (channel, gear_text), evs in groups.items():
        n = len(evs)
        avg_total = sum(ev.total_ms for ev in evs) / n
        summary: list = [
            "平均", channel, "全部文件", "", "", round(avg_total, 3), gear_text,
            "", "", "",
        ]
        for label, axis in phase_cols:
            vals = [
                v for ev in evs
                if (v := ev.phase_total_ms(label, axis)) is not None
            ]
            summary.append(round(sum(vals) / len(vals), 3) if vals else None)
        unassigned = [
            max(0.0, ev.total_ms - min(ev.assigned_ms(), ev.total_ms)) for ev in evs
        ]
        summary.append(round(sum(unassigned) / n, 3))
        # 其他信号的起始值/结束值是物理量瞬时值，不做平均，留空；
        # 平均值只统计时间列（时长、各阶段耗时、未归属）。
        summary += [""] * (2 * len(endpoint_signals))
        summary.append("")
        rows.append(summary)
    return StatTable(name="换挡事件", columns=cols, rows=rows, note=TIME_NOTE)
