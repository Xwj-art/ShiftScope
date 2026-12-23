#!/usr/bin/env python3
"""解压 tests/data 下的 .gz 原始测试数据。

大于 GitHub 单文件限制（100MB）的两个真实数据以 gzip 入库：
- tests/data/asc/ND02513_20261201_083339_277_002.asc.gz  (约 17MB)
- tests/data/mdf/261116...MSCFGSEQ....dat.gz             (约 12MB)

运行后会解压到同目录（raw 文件被 .gitignore 忽略）。测试代码会按需自动调用
同一逻辑，也可以手动执行本脚本一次性准备：

    python scripts/unpack_test_data.py
"""
from __future__ import annotations

import gzip
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = ROOT / "tests" / "data"


def unpack_one(gz_path: Path) -> bool:
    target = gz_path.with_suffix("")
    if target.exists():
        print(f"[skip]    {target.relative_to(ROOT)}")
        return False
    tmp = target.with_name(target.name + ".part")
    print(f"[extract] {gz_path.relative_to(ROOT)}")
    with gzip.open(gz_path, "rb") as src, open(tmp, "wb") as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
    tmp.replace(target)
    return True


def main() -> int:
    gz_files = sorted(DATA_ROOT.rglob("*.gz"))
    if not gz_files:
        print("没有找到 .gz 测试数据")
        return 1
    changed = sum(1 for p in gz_files if unpack_one(p))
    print(f"完成：解压 {changed} 个文件，跳过 {len(gz_files) - changed} 个已存在文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
