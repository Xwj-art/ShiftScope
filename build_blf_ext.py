"""编译 BLF / ASC 解析 C 扩展（macOS / Linux / Windows 通用）。

用法：
    python build_blf_ext.py          # 就地编译到 src/shiftscope/ingest/
    python build_blf_ext.py --clean  # 清理编译产物

依赖：C 编译器（Windows 为 MSVC，需安装 Visual Studio Build Tools 的
"C++ 生成工具"）、numpy、setuptools。编译失败不影响软件运行：
blf_fast.py / asc_fast.py 会自动回退到纯 Python 实现。
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src" / "shiftscope" / "ingest" / "_blf_fast_c.c"
BUILD = ROOT / "build" / "_blf_ext"


def clean() -> None:
    if BUILD.exists():
        shutil.rmtree(BUILD, ignore_errors=True)
    for p in (ROOT / "src" / "shiftscope" / "ingest").glob("_blf_fast_c*.so"):
        p.unlink(missing_ok=True)
    for p in (ROOT / "src" / "shiftscope" / "ingest").glob("_blf_fast_c*.pyd"):
        p.unlink(missing_ok=True)
    for p in (ROOT / "src" / "shiftscope" / "ingest").glob("_asc_fast_c*.so"):
        p.unlink(missing_ok=True)
    for p in (ROOT / "src" / "shiftscope" / "ingest").glob("_asc_fast_c*.pyd"):
        p.unlink(missing_ok=True)
    print("C 扩展产物已清理")


def main() -> int:
    if "--clean" in sys.argv:
        clean()
        return 0
    if not SRC.exists():
        print(f"找不到源码: {SRC}", file=sys.stderr)
        return 1

    try:
        import numpy
    except ImportError:
        print("缺少 numpy，请先安装依赖", file=sys.stderr)
        return 1
    try:
        from setuptools import Extension, setup
    except ImportError:
        print("缺少 setuptools，请先执行 python -m pip install setuptools", file=sys.stderr)
        return 1

    if sys.platform == "win32":
        compile_args = ["/O2", "/std:c11"]
    else:
        compile_args = ["-O3", "-std=c11", "-fPIC"]

    asc_src = ROOT / "src" / "shiftscope" / "ingest" / "_asc_fast_c.c"
    modules = ["shiftscope.ingest._blf_fast_c"]
    sources = [str(SRC)]
    if asc_src.exists():
        modules.append("shiftscope.ingest._asc_fast_c")
        sources.append(str(asc_src))
    exts = [
        Extension(
            name,
            sources=[src],
            include_dirs=[numpy.get_include()],
            extra_compile_args=compile_args,
        )
        for name, src in zip(modules, sources)
    ]

    cwd = os.getcwd()
    os.chdir(ROOT)
    try:
        setup(
            name="shiftscope_fast_c",
            version="1.0",
            description="BLF / ASC frame scanning C extensions",
            ext_modules=exts,
            script_args=[
                "build_ext",
                "--build-lib", "src",
                "--build-temp", str(BUILD.relative_to(ROOT)),
            ],
        )
    finally:
        os.chdir(cwd)

    suffix = ".pyd" if sys.platform == "win32" else ".so"
    outs = list((ROOT / "src" / "shiftscope" / "ingest").glob(f"_blf_fast_c*{suffix}"))
    outs += list((ROOT / "src" / "shiftscope" / "ingest").glob(f"_asc_fast_c*{suffix}"))
    if outs:
        for p in outs:
            print(f"已生成: {p} ({p.stat().st_size / 1024:.0f} KB)")
        print("导入验证: ", end="")
        sys.path.insert(0, str(ROOT / "src"))
        from shiftscope.ingest import _blf_fast_c, _asc_fast_c  # noqa: F401
        print("OK")
        return 0
    print("编译未产出扩展模块", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
