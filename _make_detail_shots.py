"""纯标准库 PNG 裁剪+放大：从真实运行截图生成高信息密度的局部放大图。

不使用 PIL/ImageMagick，直接解析 PNG(IDAT/filter) -> 裁切 -> 2x 双线性放大 -> 写 PNG。
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "screenshots"
DST = ROOT / "screenshots" / "detail"
DST.mkdir(exist_ok=True)


def read_png(path: Path):
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not png"
    pos = 8
    idat = bytearray()
    w = h = bitdepth = colortype = None
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            w, h, bitdepth, colortype, comp, filt, inter = struct.unpack(">IIBBBBB", chunk)
            assert bitdepth == 8 and inter == 0, (bitdepth, inter)
        elif typ == b"IDAT":
            idat.extend(chunk)
        elif typ == b"IEND":
            break
        pos += 12 + ln
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[colortype]
    raw = zlib.decompress(bytes(idat))
    stride = w * channels
    rows = []
    prev = bytearray(stride)
    p = 0
    for _ in range(h):
        f = raw[p]
        p += 1
        scan = bytearray(raw[p:p + stride])
        p += stride
        if f == 1:
            for i in range(channels, stride):
                scan[i] = (scan[i] + scan[i - channels]) & 0xFF
        elif f == 2:
            for i in range(stride):
                scan[i] = (scan[i] + prev[i]) & 0xFF
        elif f == 3:
            for i in range(stride):
                a = scan[i - channels] if i >= channels else 0
                scan[i] = (scan[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif f == 4:
            for i in range(stride):
                a = scan[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                scan[i] = (scan[i] + pr) & 0xFF
        rows.append(scan)
        prev = scan
    return w, h, channels, rows


def write_png(path: Path, w: int, h: int, channels: int, rows):
    colortype = {1: 0, 2: 4, 3: 2, 4: 6}[channels]
    raw = bytearray()
    for r in rows:
        raw.append(0)
        raw.extend(r)
    comp = zlib.compress(bytes(raw), 9)

    def chunk(typ, payload):
        c = struct.pack(">I", len(payload)) + typ + payload
        return c + struct.pack(">I", zlib.crc32(typ + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, colortype, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) +
                     chunk(b"IDAT", comp) + chunk(b"IEND", b""))


def crop_scale(w, h, channels, rows, x0, y0, x1, y1, scale=2):
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w, x1), min(h, y1)
    cw, ch = x1 - x0, y1 - y0
    ow, oh = cw * scale, ch * scale
    out = []
    for oy in range(oh):
        sy = y0 + oy / scale
        iy0 = int(sy)
        iy1 = min(h - 1, iy0 + 1)
        fy = sy - iy0
        line = bytearray()
        for ox in range(ow):
            sx = x0 + ox / scale
            ix0 = int(sx)
            ix1 = min(w - 1, ix0 + 1)
            fx = sx - ix0
            for c in range(channels):
                p00 = rows[iy0][ix0 * channels + c]
                p10 = rows[iy0][ix1 * channels + c]
                p01 = rows[iy1][ix0 * channels + c]
                p11 = rows[iy1][ix1 * channels + c]
                v = (p00 * (1 - fx) + p10 * fx) * (1 - fy) + (p01 * (1 - fx) + p11 * fx) * fy
                line.append(int(v) & 0xFF)
        out.append(line)
    return ow, oh, channels, out


# (源图, 输出名, 裁剪框 x0,y0,x1,y1, 放大倍数)
JOBS = [
    ("01_打开文件_初始.png", "01a_顶部操作区_五步导航.png", (0, 0, 620, 175), 2),
    ("01_打开文件_初始.png", "01b_文件列表与状态栏.png", (150, 20, 1100, 120), 2),
    ("02_加载完成_文件列表.png", "02a_已加载文件勾选.png", (155, 25, 700, 95), 3),
    ("02_加载完成_文件列表.png", "02b_加载状态栏.png", (150, 640, 1100, 710), 2),
    ("03_信号列表_未搜索.png", "03a_信号目录表_样本数时长.png", (150, 100, 1080, 215), 2),
    ("03_信号列表_未搜索.png", "03b_保存导出导入配置按钮.png", (150, 0, 620, 50), 3),
    ("04_信号搜索_正则.png", "04a_正则搜索框与命中表.png", (150, 55, 1080, 215), 2),
    ("05_勾选信号_出现值目录.png", "05a_勾选状态与出现值目录.png", (150, 100, 1080, 590), 2),
    ("06_值语义标注完成.png", "06a_语义标注_角色含义档序号轴.png", (150, 330, 1080, 590), 2),
    ("07_通道角色配置.png", "07a_通道角色配置区.png", (150, 590, 1080, 820), 2),
    ("08_参数设置.png", "08a_六个阈值SpinBox.png", (150, 20, 1080, 180), 2),
    ("09_异常口径配置.png", "09a_异常口径表_通道信号含义阈值.png", (150, 200, 1080, 350), 2),
    ("10_运行分析_分段统计.png", "10a_分段统计表_13行.png", (150, 200, 1080, 620), 2),
    ("10_运行分析_分段统计.png", "10b_校验提示与状态栏.png", (150, 20, 1080, 200), 2),
    ("11_运行分析_换挡事件.png", "11a_换挡事件表_2事件.png", (150, 215, 1080, 330), 3),
    ("12_可视化_散点图.png", "12a_可视化控制条与统计卡片.png", (150, 15, 1080, 100), 2),
    ("12_可视化_散点图.png", "12b_散点图与图例.png", (150, 150, 1080, 700), 2),
    ("13_文件勾选控制.png", "13a_三文件勾选状态.png", (150, 30, 700, 100), 3),
    ("13_文件勾选控制.png", "13b_勾选数量状态栏.png", (150, 640, 1100, 710), 2),
    ("14_三区块折叠.png", "14a_三区块折叠贴顶.png", (150, 20, 1080, 145), 2),
    ("15_区块展开恢复.png", "15a_展开后值目录全表.png", (150, 265, 1080, 560), 2),
]

for src, out, box, scale in JOBS:
    p = SRC / src
    if not p.exists():
        print("[SKIP] missing", src)
        continue
    w, h, ch, rows = read_png(p)
    ow, oh, oc, outrows = crop_scale(w, h, ch, rows, *box, scale=scale)
    dest = DST / out
    write_png(dest, ow, oh, oc, outrows)
    print(f"[OK] {out}  {ow}x{oh}  from {src} {box}")
