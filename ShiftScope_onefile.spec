# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onefile spec for ShiftScope (single self-contained .exe).

Single-file, no _internal folder. The exe unpacks to a temp dir on first launch.

VC runtime handling (critical):
  PyInstaller bundles VCRUNTIME140.dll but NOT MSVCP140.dll.  Mixing a bundled
  VCRUNTIME140 with the system MSVCP140 proved to cause a 0xc0000005 access
  violation on some Win10 machines (MSVCP140 14.36).  Fix: drop the bundled
  VC runtime DLLs entirely so the app uses the OS's own consistent set.
  If a target machine lacks the VC++ 2015-2022 x64 redistributable, install it.

Build: pyinstaller --clean --noconfirm ShiftScope_onefile.spec
Output: dist/ShiftScope.exe
"""
import os
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = []
hiddenimports += collect_submodules("can.interfaces")
hiddenimports += ["can", "can.io", "can.notifier", "can.bus", "can.listener"]
hiddenimports += collect_submodules("cantools.database")
hiddenimports += ["cantools", "cantools.database", "cantools.database.can"]
hiddenimports += collect_submodules("asammdf")
hiddenimports += ["asammdf", "asammdf.blocks", "asammdf.mdf"]
hiddenimports += ["PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets"]
hiddenimports += ["pandas", "numpy", "openpyxl", "openpyxl.styles", "openpyxl.utils"]
# PyArrow is the only CSV/ASCI parser (required at runtime); lazily imported.
hiddenimports += ["pyarrow", "pyarrow.csv", "pyarrow.compute", "pyarrow.lib"]
# Rust 原生扩展（BLF/ASC 帧扫描 + CAN 信号批量解码）：
# 若 src/shiftscope/ingest/_shiftscope_native.pyd 存在则由 PyInstaller 作为
# 二进制收集；不存在时该 hiddenimport 被忽略，运行时自动回退纯 Python 实现。
hiddenimports += ["shiftscope.ingest._shiftscope_native"]

excludes = [
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
    "PySide6.Qt3DCore", "PySide6.Qt3DGui", "PySide6.Qt3DRender", "PySide6.Qt3DInput",
    "PySide6.QtCharts", "PySide6.QtDataVisualization", "PySide6.QtMultimedia",
    "PySide6.QtQuick", "PySide6.QtQml", "PySide6.QtQuick3D", "PySide6.QtSql",
    "PySide6.QtTest", "PySide6.QtDesigner", "PySide6.QtHelp", "PySide6.QtBluetooth",
    "PySide6.QtNfc", "PySide6.QtPositioning", "PySide6.QtSensors", "PySide6.QtSerialPort",
    "PySide6.QtWebSockets", "PySide6.QtXmlPatterns", "PySide6.QtConcurrent",
    "matplotlib", "scipy", "IPython", "jupyter", "tkinter",
    "pytest", "setuptools", "pkg_resources",
]

a = Analysis(
    ["run_app.py"],
    pathex=["src"],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

# --- Filter out bundled VC runtime DLLs (use the OS's own consistent set) ---
# Windows is case-insensitive; PyInstaller dests look like "VCRUNTIME140.dll".
_VC_RUNTIME_DROP = {
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "msvcp140.dll",
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "concrt140.dll",
    "vcomp140.dll",
}

def _is_vc_runtime(dest_name: str) -> bool:
    base = os.path.basename(dest_name).lower()
    return base in _VC_RUNTIME_DROP or base.startswith("api-ms-win-")

_filtered_binaries = [b for b in a.binaries if not _is_vc_runtime(b[0])]
print(f"[spec] binaries {len(a.binaries)} -> {len(_filtered_binaries)} after dropping VC runtime")

exe = EXE(
    pyz,
    a.scripts,
    _filtered_binaries,
    a.datas,
    [],
    name="ShiftScope",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    onefile=True,
)
