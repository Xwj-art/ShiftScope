# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for ShiftScope (onefile mode, single .exe).

Slower first launch (extracts to temp), but produces one self-contained .exe.
Build: pyinstaller --clean --noconfirm ShiftScope_onefile.spec
Output: dist/ShiftScope.exe
"""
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
    a.binaries,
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
