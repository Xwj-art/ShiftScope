"""数据层：读取换挡统计 xlsx，构建图表所需的事件、时间列与换挡类型。

数据约定与原前端 index.html 保持一致，兼容 Tep / Test / 35D / 40D 的列名差异，
以及 35D / 40D 中桥与后桥事件合并在同一张表（「桥」列）的情况。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from .theme import SERIES_PALETTE

# 元数据列：不作为绘图时间列
META_RE = re.compile(
    r"^(序号|文件|桥|桥别|起始|结束|时长|未归属|异常项|档位切换|是否|状态|步骤|"
    r".*序列|信号|原始值|含义|阶段|类型|次数|平均|合计|项目|值)"
)

# 换挡类型标注配色（1→2、2→1 排在最前）
GEAR_PALETTE = [
    "#325AB4", "#C2410C", "#0E7490", "#7C3AED", "#B45309",
    "#BE185D", "#3F6212", "#0369A1", "#6D28D9", "#475569",
]
# 时间列配色：与主程序主题一致的 12 个可区分色
COL_PALETTE = list(SERIES_PALETTE)

DEFAULT_UPPER = 350.0
DEFAULT_LOWER = 50.0

# 「总时间」作为可选绘图序列使用的伪列键：不落在事件 values 里，
# 统一由 event_value() 取 Event.total_ms，独立于阶段耗时列。
TOTAL_KEY = "__total_ms__"
TOTAL_LABEL = "总时间"
TOTAL_COLOR = "#475569"


def event_value(e: "Event", key: str) -> float | None:
    """取事件在某数据列（含「总时间」伪列）上的值。"""
    if key == TOTAL_KEY:
        return e.total_ms
    return e.values.get(key)


def num(v) -> float | None:
    """按前端 Number(v) 的语义解析数值；空值、'/'、非数值返回 None。"""
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s or s == "/":
            return None
        try:
            n = float(s)
        except ValueError:
            return None
    else:
        try:
            n = float(v)
        except (TypeError, ValueError):
            return None
    return n if math.isfinite(n) else None


def strv(v) -> str:
    if v is None:
        return ""
    try:
        if bool(pd.isna(v)):
            return ""
    except (TypeError, ValueError):
        pass
    return str(v).strip()


def short_gear(s: str) -> str:
    """「1档→2档」-> 「1→2」。"""
    return re.sub(r"\s+", "", str(s or "")).replace("档", "")


def js_round1(v: float) -> float:
    """等价 Math.round(v * 10) / 10。"""
    return math.floor(v * 10 + 0.5) / 10.0


def fmt_ms(v: float | None) -> str:
    if v is None:
        return "—"
    n = js_round1(v)
    return str(int(n)) if float(n).is_integer() else str(n)


def fmt_count(v: int) -> str:
    return f"{v} 个"


def find_key(keys: list[str], candidates: list[str]) -> str | None:
    for c in candidates:
        for k in keys:
            if k == c:
                return k
    for c in candidates:
        for k in keys:
            if c in k:
                return k
    return None


@dataclass
class Column:
    key: str
    label: str
    color: str
    checked: bool = True


@dataclass
class ShiftType:
    value: str
    label: str
    count: int
    color: str = ""
    checked: bool = True


@dataclass
class Event:
    no: float
    file: str
    gear: str
    dup: str
    axle: str
    values: dict[str, float | None] = field(default_factory=dict)
    total_ms: float | None = None  # 「时长(ms)」列：整次换挡总时长，独立于阶段列参与总时间统计


@dataclass
class ColStat:
    label: str
    color: str
    avg: float | None
    above: int
    below: int


@dataclass
class SheetData:
    name: str
    columns: list[Column] = field(default_factory=list)
    shift_types: list[ShiftType] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    error: str = ""


def _norm_headers(df: pd.DataFrame) -> pd.DataFrame:
    rename, drop = {}, []
    for c in df.columns:
        s = strv(c)
        if not s:
            drop.append(c)
        elif s != c:
            rename[c] = s
    work = df.drop(columns=drop) if drop else df
    if rename:
        work = work.rename(columns=rename)
    return work


def parse_sheet(name: str, df: pd.DataFrame, prev_checked: dict[str, bool] | None = None) -> SheetData:
    """把一张工作表解析成绘图模型。"""
    df = _norm_headers(df)
    keys = [str(c) for c in df.columns]
    if not keys:
        return SheetData(name=name)

    k_no = find_key(keys, ["序号"])
    k_file = find_key(keys, ["文件"])
    k_gear = find_key(keys, ["档位切换"])
    k_dup = find_key(keys, ["是否重复"])
    k_axle = find_key(keys, ["桥", "桥别"])
    # 换挡总时间：取「时长(ms)」列；它不进入绘图时间列，仅供总时间统计使用
    k_total = find_key(keys, ["时长"])

    # 自动枚举数值列作为可选时间列（扫描前 60 行）。
    # 只接受阶段耗时列（统一以 "(ms)" 结尾）；电机扭矩/转速起始值/结束值等
    # 非阶段数值列一律不进入可视化。
    found, sample_n = [], min(60, len(df))
    for k in keys:
        if META_RE.match(k):
            continue
        if not k.endswith("(ms)"):
            continue
        if any(num(df.iloc[i][k]) is not None for i in range(sample_n)):
            found.append(k)

    prev = prev_checked or {}
    columns: list[Column] = []
    for i, k in enumerate(found):
        # 每个信号列独立取色：不按阶段名复用颜色，避免 2轴/4轴同名阶段撞色
        color = COL_PALETTE[i % len(COL_PALETTE)]
        checked = prev.get(k, bool(re.search(r"摘档|调速|进档", k)))
        columns.append(Column(k, re.sub(r"\s*\(ms\)\s*$", "", k), color, checked))
    if columns and not any(c.checked for c in columns):
        columns[0].checked = True

    events: list[Event] = []
    for i in range(len(df)):
        row = df.iloc[i]
        raw_no = num(row[k_no]) if k_no else None
        # 导出表末尾的备注行没有序号，不属于事件
        if k_no and raw_no is None:
            continue
        gear = strv(row[k_gear]) if k_gear else ""
        events.append(Event(
            no=raw_no if raw_no is not None else float(i + 1),
            file=strv(row[k_file]) if k_file else "",
            gear=gear or "未知",
            dup=strv(row[k_dup]) if k_dup else "",
            axle=strv(row[k_axle]) if k_axle else "",
            values={c.key: num(row[c.key]) for c in columns},
            total_ms=num(row[k_total]) if k_total else None,
        ))

    counts: dict[str, int] = {}
    for e in events:
        counts[e.gear] = counts.get(e.gear, 0) + 1

    def prio(t: ShiftType):
        p = 0 if t.label == "1→2" else (1 if t.label == "2→1" else 2)
        return (p, -t.count, t.label)

    types = sorted(
        [ShiftType(v, short_gear(v), cnt) for v, cnt in counts.items()],
        key=prio,
    )
    for i, t in enumerate(types):
        t.color = GEAR_PALETTE[i % len(GEAR_PALETTE)]
    return SheetData(name=name, columns=columns, shift_types=types, events=events)


class ShiftWorkbook:
    """一个 xlsx 文件：懒加载各工作表。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.name = self.path.name
        self.xls = pd.ExcelFile(self.path)
        self.sheet_names = list(self.xls.sheet_names)
        self._cache: dict[str, SheetData] = {}
        self.target_sheet = self._pick_sheet()

    def _pick_sheet(self) -> str:
        for n in self.sheet_names:
            if n == "换挡事件":
                return n
        for n in self.sheet_names:
            if "换挡事件" not in n:
                continue
            try:
                probe = self.xls.parse(n, nrows=1)
            except Exception:
                continue
            if len(probe):
                return n
        return ""

    def sheet(self, name: str, prev_checked: dict[str, bool] | None = None) -> SheetData:
        if name not in self._cache:
            try:
                self._cache[name] = parse_sheet(name, self.xls.parse(name), prev_checked)
            except Exception as exc:
                self._cache[name] = SheetData(name=name, error=str(exc))
        return self._cache[name]


def visible_events(events: list[Event], types: list[ShiftType]) -> list[Event]:
    allowed = {t.value for t in types if t.checked}
    return [e for e in events if e.gear in allowed]


def plottable_events(events: list[Event], columns: list[Column]) -> list[Event]:
    return [
        e for e in events
        if any(event_value(e, c.key) is not None for c in columns)
    ]


def interval_stats(
    events: list[Event], columns: list[Column], upper: float, lower: float
) -> list[ColStat]:
    out: list[ColStat] = []
    for c in columns:
        total, cnt, above, below = 0.0, 0, 0, 0
        for e in events:
            v = event_value(e, c.key)
            if v is None:
                continue
            if v > upper:
                above += 1
            elif v < lower:
                below += 1
            else:
                total += v
                cnt += 1
        out.append(ColStat(c.label, c.color, total / cnt if cnt else None, above, below))
    return out


@dataclass
class TypeTotal:
    """某换挡类型的换挡总时间汇总。"""

    value: str
    label: str
    color: str
    count: int          # 有有效时长的事件数
    total_ms: float | None  # 该类型所有事件「时长」之和
    avg_ms: float | None    # 平均换挡时长


def total_time_by_type(events: list[Event], types: list[ShiftType]) -> list[TypeTotal]:
    """按换挡类型汇总整次换挡的「时长(ms)」。

    统计口径：每个事件取「时长(ms)」整段时长，不做上/下界过滤；
    仅汇总当前勾选的类型，缺少时长列/无有效值的事件不计入计数。
    """
    out: list[TypeTotal] = []
    for t in types:
        vals = [
            e.total_ms for e in events
            if e.gear == t.value and e.total_ms is not None
        ]
        total = sum(vals) if vals else None
        out.append(TypeTotal(
            value=t.value,
            label=t.label,
            color=t.color,
            count=len(vals),
            total_ms=total,
            avg_ms=(total / len(vals)) if (total is not None and vals) else None,
        ))
    return out
