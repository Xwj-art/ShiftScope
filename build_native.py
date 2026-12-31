"""编译 ShiftScope 的 Rust 原生扩展（BLF/ASC 帧扫描 + CAN 信号批量解码）。

用法：
    python build_native.py           # cargo build --release，并把产物复制到
                                     # src/shiftscope/ingest/_shiftscope_native.pyd
    python build_native.py --clean   # 清理 native/target 与已复制的 .pyd

依赖：Rust 工具链（rustup + cargo，stable；Windows 需 MSVC Build Tools 或
GNU 工具链）、Python 开发头（PyO3 构建时使用当前解释器）。
编译失败不影响软件运行：blf_fast.py / asc_fast.py / can_source.py 都会自动
回退到纯 Python / numpy / cantools 实现。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CRATE = ROOT / "native"
INGEST = ROOT / "src" / "shiftscope" / "ingest"
EXT_NAMES = ("_shiftscope_native.pyd", "_shiftscope_native.so", "_shiftscope_native.dylib")


def _set_env(env: dict[str, str], name: str, value: str) -> None:
    """按 Windows 环境变量大小写不敏感的方式写入（避免 Path / PATH 并存被忽略）。"""
    for k in list(env):
        if k.upper() == name.upper():
            env[k] = value
            return
    env[name] = value


def _cargo_env() -> dict[str, str]:
    """拼出 cargo 可用的环境：补 ~/.cargo/bin、GNU 工具链自包含 bin、指定 Python。"""
    env = dict(os.environ)
    extra: list[str] = []
    cargo_bin = Path.home() / ".cargo" / "bin"
    if cargo_bin.is_dir():
        extra.append(str(cargo_bin))
    # x86_64-pc-windows-gnu 依赖的 dlltool/ld 等随 rust-mingw 提供，默认不在 PATH
    sysroot = Path.home() / ".rustup" / "toolchains"
    for tc in sysroot.glob("stable-*"):
        mingw = tc / "lib" / "rustlib" / "x86_64-pc-windows-gnu" / "bin" / "self-contained"
        if mingw.is_dir():
            extra.insert(0, str(mingw))
    if extra:
        cur_path = next((v for k, v in env.items() if k.upper() == "PATH"), "")
        _set_env(env, "PATH", os.pathsep.join(extra + [cur_path]))
    _set_env(env, "PYO3_PYTHON", sys.executable)
    # Windows GNU 工具链下 pyo3 默认尝试 raw-dylib 生成导入库会失败，改用传统链接
    env.setdefault("PYO3_USE_RAW_DYLIB", "0")
    env.setdefault("CARGO_TARGET_DIR", str(CRATE / "target"))
    return env


def clean() -> None:
    if (CRATE / "target").exists():
        shutil.rmtree(CRATE / "target", ignore_errors=True)
    for name in EXT_NAMES:
        p = INGEST / name
        if p.exists():
            p.unlink()
    print("Rust 原生扩展产物已清理")


def main() -> int:
    if "--clean" in sys.argv:
        clean()
        return 0
    env = _cargo_env()
    cargo = shutil.which("cargo", path=next((v for k, v in env.items() if k.upper() == "PATH"), None))
    if not cargo:
        print("[build_native] 未找到 cargo，请先安装 Rust：https://rustup.rs")
        return 127
    cmd = [cargo, "build", "--release"]
    print("$", " ".join(cmd), f"(cwd={CRATE})")
    proc = subprocess.run(cmd, cwd=str(CRATE), env=env)
    if proc.returncode != 0:
        print("[build_native] cargo build 失败，运行时将回退纯 Python 实现")
        return proc.returncode

    out_dir = Path(env["CARGO_TARGET_DIR"]) / "release"
    dll = out_dir / "_shiftscope_native.dll"
    so = out_dir / "_shiftscope_native.so"
    dylib = out_dir / "_shiftscope_native.dylib"
    if dll.exists():
        dst = INGEST / "_shiftscope_native.pyd"
        shutil.copy2(dll, dst)
    elif so.exists():
        dst = INGEST / "_shiftscope_native.so"
        shutil.copy2(so, dst)
    elif dylib.exists():
        dst = INGEST / "_shiftscope_native.so"
        shutil.copy2(dylib, dst)
    else:
        print(f"[build_native] 未找到编译产物（{out_dir}）")
        return 1
    print(f"[build_native] 已生成 {dst} ({dst.stat().st_size / 1024:.0f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
