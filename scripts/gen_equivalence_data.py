"""等价类参考测试数据生成器（ASC / MDF3(.dat) / CSV）。

生成结构与比例来自 scripts/profile_real_data.py 对真实数据的画像：

ASC（5 个真实文件，共 3,219,630 帧）:
  - 99.8% 经典 CAN 数据帧（d, DLC=8），0.2% ErrorFrame 占位行；无 FD/远程帧/dec 进制
  - 99.62% 29-bit 扩展帧（带 x 后缀），0.19% 标准帧（仅 27c 一型，全部来自 166MB 大文件）
  - 通道：大文件 4 通道(1/2/4/5)，小文件 2 通道(1/2)；方向 Rx 96.6% / Tx 3.2%
  - 时间戳：重复 3.6%（小文件每 2~3 帧就有一帧同时间戳），回退 0.0077%（247 次/257 万帧）
  - 两种表头：'//MDF 3.30' 大文件（行首 3 空格）与 'date ...' 小文件两类
  - 报文集合跨文件异构（大文件 203 型 / 自学习三 90 型 / 手动推 12 型…）
BLF（85 个真实文件，1044MB 抽样）:
  - 100% CAN_FD_MESSAGE_64 对象；100% 扩展 ID；payload 8B 52% / 64B 27% / 12B 12% / 16B 7%
MDF3（1 个真实文件）:
  - 8 组，cycles [2,9,0,0,11508,83206,2295,2295]，通道数 [3,2,2,2,11,365,2,2]
  - 76/381 通道为文本表(TABX)枚举；通道名带 '\\XCP:1' 后缀（asammdf 会额外注册
    去后缀别名 → channels_db 出现重复名字）
CSV（24 个真实文件，37.5MB）:
  - 固定 4 列（Time[s] + 3 路信号），报文名带 [rpm] 单位后缀
  - 稀疏行：每行仅 1 列有值、另 2 列为空（空格率 66.7%），数值全为整数取值域
  - 时间严格递增；UTF-8；无 '-'/'nan' 缺失 token

用法:
    PYTHONPATH=src .venv/Scripts/python scripts/gen_equivalence_data.py
    PYTHONPATH=src .venv/Scripts/python scripts/gen_equivalence_data.py --out D:/tmp/ref --scale 0.25
"""

from __future__ import annotations

import argparse
import os
import sys

import numpy as np

# ---------------------------------------------------------------------------
# 真实数据画像常量（详见模块 docstring / 报告）
# ---------------------------------------------------------------------------

# 166MB 大文件（ND02513）：扩展 ID 权重取自真实频次
_ND_EXT_IDS = [
    (0xCF00203, 180000), (0xCFF0931, 119994), (0xCFFEAF4, 90006),
    (0xCFF11EF, 90000), (0xCF00400, 89994), (0x18FF0B03, 60000),
    (0xCFFDC31, 59997), (0xCFF4031, 59996), (0xCFF0A31, 59996),
    (0xCFF1A31, 59996), (0x18F0090B, 59888), (0xCFF08D0, 59807),
    (0xCFF0308, 59666), (0xCFE6CEE, 35997), (0xCF00300, 35997),
    (0xCFF0803, 30000), (0xCFF0A03, 30000),
]
_ND_EXT_P = np.asarray([w for _, w in _ND_EXT_IDS], dtype=np.float64)
_ND_EXT_P /= _ND_EXT_P.sum()
_ND_EXT_IDS = [cid for cid, _ in _ND_EXT_IDS]
_ND_STD_IDS = [0x27C]  # 大文件唯一的标准帧 ID（5981 帧 / 0.186%）
_ND_CHANNELS = [1, 2, 4, 5]
_ND_CHAN_P = np.asarray([832719, 624163, 722618, 383658], dtype=np.float64)
_ND_CHAN_P /= _ND_CHAN_P.sum()
_ND_ERR_RATE = 6413 / 2569571       # ErrorFrame 占全部帧
_ND_DUP_RATE = 19610 / 2570000      # 重复时间戳（沿用上一帧时间）
_ND_BACK_RATE = 247 / 2569571       # 时间戳回退
_ND_STD_RATE = 5981 / 2563158

# 3.4MB 小文件（自学习三/挂挡/自学习）：全扩展 ID、2 通道、无 ErrorFrame
_SMALL_IDS_RX = [
    0xC0AF003, 0xC0BF003, 0x18FF0001, 0x701, 0x702, 0x703, 0x704,
    0x705, 0x706, 0x707, 0x708, 0xC0203D0, 0xC0A00A0, 0xCFF0A31,
    0x18FFE699, 0x19FFB0F4,
]
# 异构小文件：少 8 型、多 1 型（0x208 只在 手动推.asc 出现，KL_V6 DBC 有 TR1_TCU）
_SMALL_IDS_TX = _SMALL_IDS_RX[8:] + [0x208]
_SMALL_CHANNELS = [1, 2]
_SMALL_CHAN_P = np.asarray([0.35, 0.65])
_SMALL_TX_RX = 0.18  # 挂挡 18.75% / 自学习 18.0% / 自学习三 0%

CSV_HEADER = (
    "Time[s],"
    "EP35D4_KL_V6::TS1_TCU::TS1_TC1_shiftgeartarget[rpm],"
    "EP35D4_KL_V6::TS5_TCU::TS5_TCU_Shift_exp_step[rpm],"
    "EP35D4_KL_V6::TS6_TCU::TS6_TCU_motor_Curret_Gear[rpm]"
)
_CSV_VALUES = (
    [-1, 0, 1, 2],
    [0, 2, 3, 4, 5, 6, 7, 8,9],
    [-2, -1, 0, 1, 2, 9],
)


def _dt_bursts(rng: np.random.Generator, n: int, burst_p=0.62) -> np.ndarray:
    """两段式时间间隔：密集突发 1~5µs + 背景间隔(中位 ~1ms)。"""
    small = rng.uniform(1e-6, 5e-6, size=n)
    big = rng.exponential(scale=1.2e-3, size=n)
    use_small = rng.random(n) < burst_p
    return np.where(use_small, small, big)


def _hex_bytes(rng: np.random.Generator, n: int) -> list[str]:
    raw = rng.integers(0, 256, size=(n, 8), dtype=np.uint8)
    return [" ".join(f"{b:02x}" for b in row) for row in raw]


# ---------------------------------------------------------------------------
# ASC
# ---------------------------------------------------------------------------


def gen_asc_nd_like(path: str, frames: int = 51200, seed: int = 26) -> None:
    """复刻 166MB 大文件（ND02513）的等价类比例。"""
    rng = np.random.default_rng(seed)
    n_err = max(1, int(round(frames * _ND_ERR_RATE)))
    n_data = max(1, frames - n_err)
    # 帧种类：-1 表示 ErrorFrame，否则是行索引
    is_err = np.zeros(frames, dtype=bool)
    is_err[rng.choice(frames, size=n_err, replace=False)] = True

    # 时间戳：突发+背景间隔；注入重复与回退
    cum = np.cumsum(_dt_bursts(rng, frames))
    ts = np.round(cum, 6)
    dup_idx = rng.choice(np.arange(1, frames), size=int(frames * _ND_DUP_RATE), replace=False)
    for i in dup_idx:
        ts[i] = ts[i - 1]
    n_back = max(1, int(round(frames * _ND_BACK_RATE)))
    back_idx = rng.choice(np.arange(1, frames), size=n_back, replace=False)
    ts[back_idx] -= rng.uniform(0.007, 0.024, size=n_back)
    ts[0] = 0.0

    chans = rng.choice(_ND_CHANNELS, size=frames, p=_ND_CHAN_P)
    ext_mask = rng.random(frames) >= _ND_STD_RATE
    ext_ids = rng.choice(len(_ND_EXT_IDS), size=frames, p=_ND_EXT_P)
    data_hex = _hex_bytes(rng, frames)

    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("//NANDOUZHENGJW V001\n")
        fh.write("//MDF     3.30    \n")
        fh.write("data 26/12/1/8/33/39\n")
        fh.write("base hex  timestamps absolute\n")
        for i in range(frames):
            t = ts[i]
            ch = int(chans[i])
            if is_err[i]:
                fh.write(f"   {t:.6f} {ch}  ErrorFrame\n")
                continue
            if ext_mask[i]:
                cid = f"{_ND_EXT_IDS[ext_ids[i]]:x}x"
            else:
                cid = f"{_ND_STD_IDS[0]:x}"
            fh.write(
                f"   {t:.6f} {ch} {cid:<13} Rx   d 8  {data_hex[i]}\n"
            )


def gen_asc_small_like(
    path: str, frames: int = 16384, tx_ratio: float = 0.0, seed: int = 35,
    ids: list[int] | None = None,
) -> None:
    """复刻小 ASC（自学习三/挂挡/自学习）：2 通道、全扩展帧、date 表头。"""
    rng = np.random.default_rng(seed)
    ids_pool = list(ids) if ids is not None else _SMALL_IDS_RX
    ts = np.round(np.cumsum(_dt_bursts(rng, frames, burst_p=0.45)), 6)
    ts[0] = 0.0
    chans = rng.choice(_SMALL_CHANNELS, size=frames, p=_SMALL_CHAN_P)
    ids = rng.choice(ids_pool, size=frames)
    dirs = np.where(rng.random(frames) < tx_ratio, "Tx", "Rx")
    data_hex = _hex_bytes(rng, frames)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("date Wed Dec 09 09:11:39 AM 2026\n")
        fh.write("base hex timestamps absolute\n")
        fh.write("// version 7.0.0\n")
        fh.write("End Triggerblock\t\n")
        for i in range(frames):
            fh.write(
                f"{ts[i]:.6f} {int(chans[i])} {ids[i]:x}x {dirs[i]} d 8 {data_hex[i]} \n"
            )


def gen_asc_fd_boundary(path: str) -> None:
    """含 CAN FD 行的边界类（真实数据 0 例，代码会回退 python-can）。"""
    text = (
        "date Wed Dec 09 09:11:39 AM 2026\n"
        "base hex timestamps absolute\n"
        "// version 7.0.0\n"
        "0.000000 1 123x Rx d 8 01 02 03 04 05 06 07 08 \n"
        "0.001000 CANFD   1 Rx      124x  0 0 8 8  01 02 03 04 05 06 07 08\n"
        "0.002000 1 125x Rx d 8 08 07 06 05 04 03 02 01 \n"
    )
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def gen_asc_remote_boundary(path: str) -> None:
    """含远程帧(r) 的边界类（真实数据 0 例，代码会回退 python-can）。"""
    text = (
        "date Wed Dec 09 09:11:39 AM 2026\n"
        "base hex timestamps absolute\n"
        "// version 7.0.0\n"
        "0.000000 1 123x Rx d 8 01 02 03 04 05 06 07 08 \n"
        "0.001000 1 456x Rx r 8\n"
    )
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def gen_asc_dec_boundary(path: str) -> None:
    """base dec 的边界类（真实数据 0 例，代码会回退 python-can）。"""
    text = (
        "date Wed Dec 09 09:11:39 AM 2026\n"
        "base dec timestamps absolute\n"
        "// version 7.0.0\n"
        "0.000000 1 291 Rx d 8 1 2 3 4 5 6 7 8 \n"
    )
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


# ---------------------------------------------------------------------------
# MDF3 (.dat)
# ---------------------------------------------------------------------------


def _text_table(texts: list[str]) -> dict:
    """asammdf v3 ChannelConversion (TABX, type=11) kwargs。"""
    kwargs: dict = {
        "conversion_type": 11,
        "ref_param_nr": len(texts),
        "range_flag": 0,
        "min_phy_value": 0.0,
        "max_phy_value": float(len(texts) - 1),
    }
    for i, s in enumerate(texts):
        kwargs[f"param_val_{i}"] = float(i)
        kwargs[f"text_{i}"] = s.encode("latin-1")[:32].ljust(32, b"\0")
    return kwargs


def gen_mdf3(path: str, scale: float = 1.0, seed: int = 40) -> None:
    """复刻真实 .dat 的结构：8 组、组 5 为 365 通道大组（76 枚举 + 288 数值），
    通道名带 '\\XCP:1' 以复现 asammdf 的 channels_db 别名重复。

    scale=1.0 对应 cycles ≈ 真实值的 1/50（c4=230, c5=1664, c6=46），
    结构比例不变、单文件约 2~4MB；需要压测时乘大 scale。
    """
    from asammdf import MDF, Signal
    from asammdf.blocks import v2_v3_blocks as v3

    rng = np.random.default_rng(seed)
    c4 = max(2, int(round(230 * scale)))
    c5 = max(2, int(round(1664 * scale)))
    c6 = max(2, int(round(46 * scale)))
    # 结构比例：组 5 共 364 个数据通道（76 枚举 + 288 数值），组 4 共 10 个
    n_enum5 = 76
    n_num5 = 364 - n_enum5

    def _sig(name, n, dtype, conversion=None, n_codes=4):
        t = np.arange(n, dtype=np.float64) * 0.0072
        if dtype == np.uint8:
            vals = rng.integers(0, max(1, n_codes), size=n).astype(np.uint8)
        else:
            vals = (rng.standard_normal(n) * 100.0).astype(np.float32)
        return Signal(vals, t, name=name, conversion=conversion)

    groups: list[list] = []

    # g0: 2 cycles；g1: 9；g2/g3: 0 cycle
    g0 = [
        Signal(np.arange(2, dtype=np.uint8), np.arange(2) * 0.01, name="$ActiveCalibrationPage\\XCP:1"),
        Signal(np.arange(2, dtype=np.uint8), np.arange(2) * 0.01, name="$CalibrationLog\\XCP:1"),
    ]
    groups.append(g0)
    groups.append([Signal(np.arange(9, dtype=np.uint8), np.arange(9) * 0.01, name="$EVENT_COMMENTS")])
    groups.append([Signal(np.empty(0, dtype=np.uint8), np.empty(0), name="$PAUSE_COMMENTS")])
    groups.append([Signal(np.empty(0, dtype=np.uint8), np.empty(0), name="$SNAPSHOT")])

    g4_names = [
        "TO2Dve_T_OilTemperature", "GCTDve_T_IGBT_WTempFilt",
        "GCTDve_T_IGBT_VTempFilt", "MCTDve_T_IGBT_WTempFilt",
        "MOTDve_T_OilTemperature", "MCTDve_T_IGBT_VTempFilt",
        "TO1Dve_T_OilTemperature", "MCTDve_T_OilTemperature",
        "TO2Dve_T_OilTemperatureRaw", "GCTDve_T_IGBT_Max",
    ]
    groups.append([_sig(f"{n}\\XCP:1", c4, np.float32) for n in g4_names])

    g5: list = []
    for i in range(n_enum5):
        texts = [f"SIG{i}_STATE_{k}" for k in range(3 + (i % 4))]
        conv = v3.ChannelConversion(**_text_table(texts))
        g5.append(_sig(
            f"TSDCva_e_Enum_{i:03d}\\XCP:1", c5, np.uint8,
            conversion=conv, n_codes=len(texts),
        ))
    for i in range(n_num5):
        g5.append(_sig(f"TSDCva_M_Num_{i:03d}\\XCP:1", c5, np.float32))
    groups.append(g5)

    groups.append([_sig("MCTCve_M_DampTrqComp_M1\\XCP:1", c6, np.float32)])
    groups.append([_sig("MCTCve_M_DampTrqComp_M2\\XCP:1", c6, np.float32)])

    mdf = MDF(version="3.00")
    for sigs in groups:
        mdf.append(sigs)
    base = os.path.splitext(path)[0]
    tmp_out = base + ".mdf"
    out = mdf.save(tmp_out, overwrite=True)
    try:
        mdf.close()
    except Exception:
        pass
    # asammdf 对 MDF3 会把扩展名强制为 .mdf；统一改名到请求的 .dat
    if os.path.abspath(out) != os.path.abspath(path):
        if os.path.exists(path):
            os.remove(path)
        os.replace(out, path)


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def gen_csv_sparse(path: str, rows: int = 8192, seed: int = 57) -> None:
    """复刻 35D 真实 CSV：4 列（Time + 3 信号），每行仅 1 个信号有值（2/3 为空）。"""
    rng = np.random.default_rng(seed)
    t = 0.0
    dts = rng.exponential(scale=4.7e-3, size=rows)
    lines = [CSV_HEADER + "\n"]
    which = rng.integers(0, 3, size=rows)
    vals = [
        rng.choice(_CSV_VALUES[j], size=rows) for j in range(3)
    ]
    for i in range(rows):
        t = round(t + max(float(dts[i]), 0.0001), 6)
        j = int(which[i])
        cells = ["", "", ""]
        cells[j] = f"{float(vals[j][i]):.6f}"
        lines.append(f"{t:.6f},{cells[0]},{cells[1]},{cells[2]}\n")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.writelines(lines)


def gen_csv_dense_numeric(path: str, rows: int = 2048, seed: int = 58) -> None:
    rng = np.random.default_rng(seed)
    t = np.cumsum(rng.uniform(0.001, 0.02, size=rows))
    a = rng.standard_normal(rows) * 10
    b = rng.uniform(-1, 1, size=rows)
    c = rng.integers(0, 100, size=rows).astype(float)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("Time[s],Speed,Accel,State\n")
        for i in range(rows):
            fh.write(f"{t[i]:.6f},{a[i]:.6f},{b[i]:.6f},{c[i]:.0f}\n")


def gen_csv_enum_strings(path: str, rows: int = 1024, seed: int = 59) -> None:
    rng = np.random.default_rng(seed)
    t = np.cumsum(rng.uniform(0.001, 0.01, size=rows))
    modes = ["Off", "Idle", "Drive", "Reverse"]
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("Time[s],GearName,Mode,Aux\n")
        for i in range(rows):
            g = rng.choice(modes)
            m = rng.choice(["On", "Off", ""])
            fh.write(f"{t[i]:.6f},{g},{m},{i % 7}\n")


def gen_csv_missing_tokens(path: str, rows: int = 1024, seed: int = 60) -> None:
    rng = np.random.default_rng(seed)
    toks = ["", "-", "nan", " NaN ", "1.5", "2", "3.25"]
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("Time[s],A,B\n")
        t = 0.0
        for i in range(rows):
            t += 0.01
            a = toks[int(rng.integers(0, len(toks)))]
            b = toks[int(rng.integers(0, len(toks)))]
            if a in ("", "-", "nan", " NaN ") and b in ("", "-", "nan", " NaN "):
                a = "1.5"
            fh.write(f"{t:.6f},{a},{b}\n")


def gen_csv_unsorted(path: str, rows: int = 512, seed: int = 61) -> None:
    """重复时间戳 + 局部回退（检验稳定排序后保最后值）。"""
    rng = np.random.default_rng(seed)
    t = 0.0
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("Time[s],A,B\n")
        for i in range(rows):
            if i % 50 == 0 and i > 0:
                tv = t - 0.02          # 回退
            elif i % 7 == 0:
                tv = t                  # 重复时间戳
            else:
                t += 0.002
                tv = t
            fh.write(f"{tv:.6f},{i},{i * 0.5}\n")


def gen_csv_gbk(path: str, rows: int = 256) -> None:
    with open(path, "w", encoding="gbk", newline="") as fh:
        fh.write("时间[s],目标档位,当前档位\n")
        for i in range(rows):
            fh.write(f"{i * 0.01:.6f},{i % 3},{i % 2}\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def generate_all(out_dir: str, scale: float = 1.0, only: set[str] | None = None) -> dict[str, list[str]]:
    os.makedirs(out_dir, exist_ok=True)
    made: dict[str, list[str]] = {"asc": [], "mdf": [], "csv": []}

    def want(fmt: str) -> bool:
        return only is None or fmt in only

    if want("asc"):
        p = os.path.join(out_dir, "asc_nd_like.asc")
        gen_asc_nd_like(p, frames=max(2000, int(round(51200 * scale))))
        made["asc"].append(p)
        p = os.path.join(out_dir, "asc_2ch_rx.asc")
        gen_asc_small_like(
            p, frames=max(2000, int(round(16384 * scale))), tx_ratio=0.0,
            seed=35, ids=_SMALL_IDS_RX,
        )
        made["asc"].append(p)
        p = os.path.join(out_dir, "asc_2ch_tx.asc")
        gen_asc_small_like(
            p, frames=max(2000, int(round(16384 * scale))), tx_ratio=_SMALL_TX_RX,
            seed=36, ids=_SMALL_IDS_TX,
        )
        made["asc"].append(p)
        for fn, name in (
            (gen_asc_fd_boundary, "asc_fd_boundary.asc"),
            (gen_asc_remote_boundary, "asc_remote_boundary.asc"),
            (gen_asc_dec_boundary, "asc_dec_boundary.asc"),
        ):
            p = os.path.join(out_dir, name)
            fn(p)
            made["asc"].append(p)

    if want("mdf"):
        p = os.path.join(out_dir, "mdf3_real_like.dat")
        gen_mdf3(p, scale=scale, seed=40)
        made["mdf"].append(p)

    if want("csv"):
        for i in range(6):
            rows = max(256, int(round(([8192, 12288, 16384, 8192, 24576, 6144][i]) * scale)))
            p = os.path.join(out_dir, f"csv_sparse_{i + 1:02d}.csv")
            gen_csv_sparse(p, rows=rows, seed=57 + i)
            made["csv"].append(p)
        for fn, name in (
            (gen_csv_dense_numeric, "csv_dense_numeric.csv"),
            (gen_csv_enum_strings, "csv_enum_strings.csv"),
            (gen_csv_missing_tokens, "csv_missing_tokens.csv"),
            (gen_csv_unsorted, "csv_unsorted_dup.csv"),
            (gen_csv_gbk, "csv_gbk.csv"),
        ):
            p = os.path.join(out_dir, name)
            fn(p)
            made["csv"].append(p)
    return made


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=os.path.join("tests", "data", "ref"))
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--only", default="asc,mdf,csv")
    args = ap.parse_args(argv)
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    made = generate_all(args.out, scale=args.scale, only=only)
    for fmt, files in made.items():
        if files:
            total = sum(os.path.getsize(p) for p in files)
            print(f"[{fmt}] {len(files)} files, {total / 1e6:.2f}MB -> {args.out}")
            for p in files:
                print(f"   {os.path.basename(p):<28} {os.path.getsize(p)/1e6:7.2f}MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
