# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for ShiftScope (onedir mode, recommended on Windows).

Build on Windows:  pyinstaller --clean --noconfirm ShiftScope.spec
Output:            dist/ShiftScope/ShiftScope.exe  (copy the whole folder)
"""
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = []

# python-can loads interface backends dynamically (socketcan/serial/vector/...).
hiddenimports += collect_submodules("can.interfaces")
hiddenimports += ["can", "can.io", "can.notifier", "can.bus", "can.listener"]

# cantools dynamically imports DBC/SYM/KCD/ARXML/CDF format parsers.
hiddenimports += collect_submodules("cantools.database")
hiddenimports += ["cantools", "cantools.database", "cantools.database.can"]

# asammdf MDF3/MDF4 readers.
hiddenimports += collect_submodules("asammdf")
hiddenimports += ["asammdf", "asammdf.blocks", "asammdf.mdf"]

# PySide6 (hook handles Qt platform plugins; list core modules explicitly).
hiddenimports += [
    "PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets",
]

# pandas / numpy / openpyxl are covered by PyInstaller hooks, but pin them.
hiddenimports += ["pandas", "numpy", "openpyxl", "openpyxl.styles", "openpyxl.utils"]
# 可选 BLF C 扩展：已编译 .pyd 时由 PyInstaller 作为二进制收集，
# 未编译则运行时自动回退 numpy 实现。
hiddenimports += ["shiftscope.ingest._blf_fast_c", "shiftscope.ingest._asc_fast_c"]

# Heavy, unused Qt modules -> exclude to keep the package small.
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

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ShiftScope",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,          # GUI app: no console window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="ShiftScope",
)
