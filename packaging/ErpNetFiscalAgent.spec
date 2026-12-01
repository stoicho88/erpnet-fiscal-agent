# -*- mode: python ; coding: utf-8 -*-
# PyInstaller: pyinstaller packaging/ErpNetFiscalAgent.spec --noconfirm
# Резултат: dist/ErpNetFiscalAgent/ErpNetFiscalAgent.exe (onedir – по-бързо стартиране, по-малко фалшиви антивирусни аларми)
import os
from pathlib import Path

ROOT = Path(SPECPATH).parent
ICON = str(ROOT / "assets" / "icon.ico")

# Махаме тежки Qt модули, които не ползваме
EXCLUDES = [
    "tkinter", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtQml", "PySide6.QtQuick",
    "PySide6.Qt3DCore", "PySide6.QtMultimedia", "PySide6.QtPdf", "PySide6.QtSql", "PySide6.QtTest",
    "PySide6.QtOpenGL", "PySide6.QtSvg", "PySide6.QtCharts", "PySide6.QtDataVisualization",
    "uvicorn", "uvloop", "fastapi", "starlette", "simulators", "backend",
    "numpy", "PIL", "cryptography", "matplotlib", "pandas", "IPython", "pytest",
]

a = Analysis(
    [str(ROOT / "run_app.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "assets" / "icon.png"), "assets"), (str(ROOT / "assets" / "icon.ico"), "assets")],
    hiddenimports=["websockets.asyncio.client", "serial.tools.list_ports"],
    excludes=EXCLUDES,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ErpNetFiscalAgent",
    console=False,                       # без черен прозорец
    icon=ICON,
    version=str(ROOT / "packaging" / "version_info.txt") if os.path.exists(ROOT / "packaging" / "version_info.txt") else None,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="ErpNetFiscalAgent")
