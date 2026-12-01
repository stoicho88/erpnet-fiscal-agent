"""Генерира packaging/version_info.txt (Windows версия/свойства на .exe) от app.__version__."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import __version__  # noqa: E402

parts = [int(x) for x in (__version__.split(".") + ["0", "0", "0"])[:4]]
t = tuple(parts)
(ROOT / "packaging" / "version_info.txt").write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={t}, prodvers={t}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040204B0', [
      StringStruct('CompanyName', 'Devixa'),
      StringStruct('FileDescription', 'ErpNet Fiscal Agent'),
      StringStruct('FileVersion', '{__version__}'),
      StringStruct('InternalName', 'ErpNetFiscalAgent'),
      StringStruct('OriginalFilename', 'ErpNetFiscalAgent.exe'),
      StringStruct('ProductName', 'ErpNet Fiscal Agent'),
      StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [0x0402, 1200])])
  ]
)
""", encoding="utf-8")
print(__version__)
