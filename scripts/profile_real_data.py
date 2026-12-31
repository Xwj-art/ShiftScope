"""真实数据等价类画像（只读）。

扫描用户提供的 BLF / ASC / MDF3(.dat) / CSV 四类真实数据，统计：
- 文件级：数量、体积、时间跨度；
- 内容级等价类及占比（帧类型、ID 类型、DLC、通道、方向、时间戳异常、
  MDF 组/通道/枚举转换、CSV 稀疏度等）。

用法:
    PYTHONPATH=src .venv/Scripts/python scripts/profile_real_data.py \
        --brief "D:/.../EP40D路谱1/can" --asc "D:/.../ND02513....asc" \
        --mdf "D:/.../xxx.dat" --csv-dir "D:/.../35D/35D"

缺省参数使用本机已提供的真实数据位置（不存在则跳过并提示）。
输出: 控制台分段统计（供报告/生成器参数引用）。
"""

from __future__ import annotations

import argparse
import collections
import csv as _csv
import glob
import os
import re
import sys
import time

import numpy as np

# 本机数据根目录：通过环境变量 SHIFTSCOPE_DATA_ROOT 指定（未设置时对应路径不存在会自动跳过）
DEFAULT_BASE = os.environ.get("SHIFTSCOPE_DATA_ROOT", "")
DEFAULT_ASC = os.path.join(
    DEFAULT_BASE, r"ShiftScope\整合版本\tests\ND02513_20261201_083339_277_002.asc"
)
DEFAULT_ASC_SMALL = [
    os.path.join(DEFAULT_BASE, r"ShiftScope\整合版本\tests\自学习三.asc"),
    os.path.join(DEFAULT_BASE, r"故障机构测试\手动推.asc"),
    os.path.join(DEFAULT_BASE, r"故障机构测试\挂挡.asc"),
    os.path.join(DEFAULT_BASE, r"故障机构测试\自学习.asc"),
]
DEFAULT_MDF = os.path.join(
    DEFAULT_BASE,
    r"ShiftScope\整合版本\tests\261116更新MSCFGSEQ新软件动态换挡-进挡阈值50-70_"
    r"速差补偿值28-44-128-203_二轴滤波频率80_稍颠簸路段动态升降档1升2 2降1打齿声不明显.dat",
)
DEFAULT_CSV_DIR = os.path.join(DEFAULT_BASE, r"35D\35D")
DEFAULT_BLF_DIRS = [
    os.path.join(DEFAULT_BASE, r"EP40D路谱1\can"),
    os.path.join(DEFAULT_BASE, r"EP40D路谱2\EP40D路谱\can"),
]

_FRAME_RE = re.compile(
    rb"^\s*(\d+\.\d+)\s+(\d+)\s+([0-9a-fA-F]+)(x|X)?\s+(Tx|Rx|TxRq)\s+(\S)\s+(\S+)"
)
_ERR_RE = re.compile(rb"^\s*(\d+\.\d+)\s+(\d+)\s+ErrorFrame")


def _mb(path: str) -> float:
    return os.path.getsize(path) / 1e6


# ---------------------------------------------------------------------------
# ASC
# ---------------------------------------------------------------------------


def scan_asc(path: str) -> dict:
    """逐行扫描一个 ASC：帧类型、ID 类型、DLC、通道、方向、时间戳异常、唯一 ID。"""
    kinds = collections.Counter()
    ids = collections.Counter()
    id_ext = collections.Counter()
    dlc = collections.Counter()
    chans = collections.Counter()
    dirs = collections.Counter()
    hdr = []
    bad_lines = []
    n_lines = 0
    n_frames = 0
    mono_viol = 0
    dup = 0
    prev_t = None
    t_first = None
    t_last = None
    lead_spaces = 0
    t0 = time.perf_counter()
    with open(path, "rb") as fh:
        for raw in fh:
            n_lines += 1
            line = raw.rstrip(b"\r\n")
            if not line.strip():
                kinds["blank"] += 1
                continue
            s = line.lstrip()
            if (
                s[:2] in (b"//", b";")
                or s.startswith(
                    (b"date ", b"base ", b"data ", b"Begin", b"End ", b"Start ")
                )
            ):
                if len(hdr) < 8:
                    hdr.append(line.decode("utf-8", "replace")[:100])
                kinds["header"] += 1
                continue
            if _ERR_RE.match(line):
                kinds["error_frame"] += 1
                n_frames += 1
                m = _ERR_RE.match(line)
                t = float(m.group(1))
                chans[m.group(2).decode()] += 1
                if line[:1] in (b" ", b"\t"):
                    lead_spaces += 1
                if t_first is None:
                    t_first = t
                if prev_t is not None:
                    if t < prev_t:
                        mono_viol += 1
                    elif t == prev_t:
                        dup += 1
                prev_t = t
                t_last = t
                continue
            m = _FRAME_RE.match(line)
            if not m:
                if len(bad_lines) < 5:
                    bad_lines.append(line[:120].decode("utf-8", "replace"))
                kinds["other"] += 1
                continue
            ts, ch, cid, x, dr, fmt, dlc_s = m.groups()
            n_frames += 1
            chans[ch.decode()] += 1
            dirs[dr.decode()] += 1
            dlc[dlc_s.decode()] += 1
            cid_s = cid.decode().lower()
            ids[cid_s] += 1
            is_ext = (x is not None) or len(cid_s) > 3
            id_ext["ext" if is_ext else "std"] += 1
            if fmt != b"d":
                kinds["fmt_" + fmt.decode()] += 1
            else:
                kinds["classic_data"] += 1
                if line[:1] in (b" ", b"\t"):
                    lead_spaces += 1
            t = float(ts)
            if t_first is None:
                t_first = t
            if prev_t is not None:
                if t < prev_t:
                    mono_viol += 1
                elif t == prev_t:
                    dup += 1
            prev_t = t
            t_last = t
    return {
        "file": path,
        "size_mb": _mb(path),
        "lines": n_lines,
        "frames": n_frames,
        "kinds": dict(kinds),
        "id_ext": dict(id_ext),
        "dlc": dict(dlc),
        "chans": dict(chans),
        "dirs": dict(dirs),
        "hdr": hdr[:6],
        "lead_spaces": lead_spaces,
        "mono_viol": mono_viol,
        "dup": dup,
        "t0": t_first,
        "t1": t_last,
        "unique_ids": len(ids),
        "scan_s": round(time.perf_counter() - t0, 1),
        "bad": bad_lines,
    }


def profile_asc(paths: list[str]) -> dict:
    print("=" * 78)
    print("ASC  (%d files)" % len(paths))
    agg = collections.Counter()
    tot_frames = 0
    all_ids = collections.Counter()
    for p in paths:
        if not os.path.exists(p):
            print("  [skip missing]", p)
            continue
        r = scan_asc(p)
        tot_frames += r["frames"]
        for k, v in r["kinds"].items():
            agg["kind_" + k] += v
        for k, v in r["id_ext"].items():
            agg["id_" + k] += v
        for k, v in r["dirs"].items():
            agg["dir_" + k] += v
        agg["dup"] += r["dup"]
        agg["mono_viol"] += r["mono_viol"]
        agg["lead_spaces"] += r["lead_spaces"]
        for k in r["chans"]:
            agg["chan_" + k] += r["chans"][k]
        for k in r["dlc"]:
            agg["dlc_" + k] += r["dlc"][k]
        print(
            f"  {os.path.basename(p):<44} {r['size_mb']:6.1f}MB frames={r['frames']:>8} "
            f"ids={r['unique_ids']:>3} ext={r['id_ext'].get('ext', 0)/max(1, r['frames']):.2%} "
            f"span={r['t0']}..{r['t1']}  dup={r['dup']} back={r['mono_viol']} "
            f"lead_space={r['lead_spaces']}/{r['frames']} [{r['scan_s']}s]"
        )
        print("      hdr:", [h[:48] for h in r["hdr"][:4]])
        print("      kinds:", r["kinds"], "dirs:", r["dirs"], "dlc:", r["dlc"])
        if r["bad"]:
            print("      bad:", r["bad"][:2])
    print("-" * 78)
    if tot_frames:
        print(f"  AGGREGATE frames={tot_frames}")
        for k in sorted(agg):
            if k.startswith(("kind_", "id_", "dir_", "dlc_", "chan_")):
                print(f"    {k:<22} {agg[k]:>9}  {agg[k] / tot_frames:.4%}")
        print(
            f"    dup={agg['dup']} ({agg['dup']/tot_frames:.4%}) "
            f"back={agg['mono_viol']} ({agg['mono_viol']/tot_frames:.5%}) "
            f"lead_space={agg['lead_spaces']/tot_frames:.2%}"
        )
    return {"agg": dict(agg), "frames": tot_frames}


# ---------------------------------------------------------------------------
# BLF
# ---------------------------------------------------------------------------


def scan_blf(path: str) -> dict:
    from shiftscope.ingest import blf_fast as bf

    cont, oc = bf._read_containers(path)
    blob = b"".join(b for b, _ in cont) + b"\0" * 16
    arr = np.frombuffer(blob, dtype=np.uint8)
    pos = np.nonzero(
        (arr[:-3] == 0x4C) & (arr[1:-2] == 0x4F)
        & (arr[2:-1] == 0x42) & (arr[3:] == 0x4A)
    )[0]
    otype = bf._u32(arr, pos, 12)
    obj = collections.Counter(otype.tolist())
    names = {
        bf._CAN_MESSAGE: "CAN_MSG",
        bf._CAN_MESSAGE2: "CAN_MSG2",
        bf._CAN_ERROR_EXT: "ERR",
        bf._CAN_FD_MESSAGE: "FD",
        bf._CAN_FD_MESSAGE_64: "FD64",
    }
    return {
        "file": path,
        "size_mb": _mb(path),
        "object_count": oc,
        "objects": len(pos),
        "types": {names.get(k, hex(k)): v for k, v in obj.most_common()},
    }


def profile_blf(dirs: list[str], sample: int = 3) -> None:
    paths = []
    for d in dirs:
        paths += sorted(glob.glob(os.path.join(d, "*.BLF")))
    if not paths:
        print("[skip BLF] 无文件")
        return
    sizes = np.array([_mb(p) for p in paths])
    print("=" * 78)
    print(f"BLF  ({len(paths)} files, {sizes.sum():.1f}MB)")
    print(
        f"  size MB: min {sizes.min():.2f} / median {np.median(sizes):.2f} / "
        f"max {sizes.max():.2f}"
    )
    step = max(1, len(paths) // sample)
    for p in paths[::step][:sample]:
        r = scan_blf(p)
        print(
            f"  sample {os.path.basename(p)[-24:]} {r['size_mb']:.1f}MB "
            f"objs={r['objects']} types={r['types']}"
        )


# ---------------------------------------------------------------------------
# MDF3 / MF4
# ---------------------------------------------------------------------------


def profile_mdf(path: str) -> None:
    if not os.path.exists(path):
        print("[skip MDF] 无文件")
        return
    import asammdf

    print("=" * 78)
    print(f"MDF  {os.path.basename(path)[:40]}… {_mb(path):.1f}MB")
    t0 = time.perf_counter()
    mdf = asammdf.MDF(path)
    print(f"  open MDF() {time.perf_counter() - t0:.2f}s version={mdf.version}")
    print(
        f"  groups={len(mdf.groups)} cycles={[g.channel_group.cycles_nr for g in mdf.groups]}"
    )
    print(f"  channels per group={[len(g.channels) for g in mdf.groups]}")
    conv = collections.Counter()
    total_ch = 0
    for g in mdf.groups:
        for c in g.channels:
            total_ch += 1
            cv = getattr(c, "conversion", None)
            conv[getattr(cv, "conversion_type", None) if cv is not None else None] += 1
    print(f"  total channels(incl master)={total_ch} conversion_types={dict(conv)}")
    db = mdf.channels_db
    names = list(db)
    xcp = [n for n in names if "\\XCP:1" in n]
    alias = [n for n in xcp if n.endswith("\\XCP:1") and n[:-6] in db]
    print(
        f"  channels_db names={len(names)} with '\\XCP:1'={len(xcp)} "
        f"alias(duplicated in db)={len(alias)}"
    )
    masters = getattr(mdf, "masters_db", {}) or {}
    data_names = [
        n for n, occ in db.items()
        if not (len(occ) == 1 and occ[0][1] == masters.get(occ[0][0]))
    ]
    print(f"  non-master catalog names≈{len(data_names)}")


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def profile_csv(paths: list[str]) -> None:
    print("=" * 78)
    print(f"CSV  ({len(paths)} files)")
    tot_bytes = sum(os.path.getsize(p) for p in paths)
    rows_all = []
    empty_ratio = []
    ncols_all = collections.Counter()
    nonnum = 0
    mono = 0
    hdr_widths = collections.Counter()
    bad_rows = 0
    for p in paths:
        n = 0
        empty = 0
        cells = 0
        prev = None
        with open(p, "r", encoding="utf-8", errors="replace", newline="") as fh:
            r = _csv.reader(fh)
            header = next(r)
            hdr_widths[len(header)] += 1
            for row in r:
                n += 1
                ncols_all[len(row)] += 1
                t = float(row[0])
                if prev is not None and t < prev:
                    mono += 1
                prev = t
                for v in row[1:]:
                    cells += 1
                    if v == "":
                        empty += 1
                    else:
                        try:
                            float(v)
                        except ValueError:
                            nonnum += 1
        rows_all.append(n)
        if cells:
            empty_ratio.append(empty / cells)
    print(
        f"  total {tot_bytes/1e6:.1f}MB; rows min/median/max = "
        f"{min(rows_all)} / {int(np.median(rows_all))} / {max(rows_all)}"
    )
    print(
        f"  header widths={dict(hdr_widths)} row widths={dict(ncols_all)} "
        f"empty-cell ratio(avg)={np.mean(empty_ratio):.3%} "
        f"non-numeric={nonnum} non-monotonic={mono}"
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--asc", nargs="*", default=[DEFAULT_ASC, *DEFAULT_ASC_SMALL])
    ap.add_argument("--mdf", default=DEFAULT_MDF)
    ap.add_argument("--csv-dir", default=DEFAULT_CSV_DIR)
    ap.add_argument("--blf-dirs", nargs="*", default=DEFAULT_BLF_DIRS)
    ap.add_argument("--skip", nargs="*", default=[], help="跳过: asc mdf csv blf")
    args = ap.parse_args(argv)
    if "asc" not in args.skip:
        profile_asc(args.asc)
    if "blf" not in args.skip:
        profile_blf(args.blf_dirs)
    if "mdf" not in args.skip:
        profile_mdf(args.mdf)
    if "csv" not in args.skip:
        csvs = sorted(glob.glob(os.path.join(args.csv_dir, "*.csv")))
        if csvs:
            profile_csv(csvs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
