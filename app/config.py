"""Настройки на приложението: %APPDATA%\\ErpNetFiscalAgent\\config.json (Windows),
~/.config/ErpNetFiscalAgent/config.json (Linux/macOS). Токенът се пази криптиран с DPAPI на Windows."""
from __future__ import annotations

import base64
import json
import os
import socket
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

APP_NAME = "ErpNetFiscalAgent"
APP_TITLE = "ErpNet Фискален Агент"


def data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    d = base / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_dir() -> Path:
    d = data_dir() / "logs"
    d.mkdir(exist_ok=True)
    return d


# ---------------------------------------------------------------- DPAPI
def _protect(text: str) -> str:
    if not text:
        return ""
    if sys.platform != "win32":
        return "plain:" + text
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    raw = text.encode("utf-8")
    inp = BLOB(len(raw), ctypes.cast(ctypes.create_string_buffer(raw, len(raw)), ctypes.POINTER(ctypes.c_char)))
    out = BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out)):
        return "plain:" + text
    try:
        return "dpapi:" + base64.b64encode(ctypes.string_at(out.pbData, out.cbData)).decode()
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _unprotect(value: str) -> str:
    if not value:
        return ""
    if value.startswith("plain:"):
        return value[6:]
    if value.startswith("dpapi:") and sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        raw = base64.b64decode(value[6:])
        inp = BLOB(len(raw), ctypes.cast(ctypes.create_string_buffer(raw, len(raw)), ctypes.POINTER(ctypes.c_char)))
        out = BLOB()
        if ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out)):
            try:
                return ctypes.string_at(out.pbData, out.cbData).decode("utf-8")
            finally:
                ctypes.windll.kernel32.LocalFree(out.pbData)
    return ""          # друг потребител/компютър → токенът трябва да се въведе отново


@dataclass
class AppConfig:
    pos_url: str = "ws://localhost:8000/ws/agent"
    token: str = ""
    agent_id: str = field(default_factory=socket.gethostname)
    erpnet_url: str = "http://localhost:8001"
    default_printer: str = ""
    autostart_agent: bool = True          # агентът тръгва веднага при стартиране на приложението
    start_minimized: bool = False
    status_refresh_sec: int = 60          # 0 = без автоматична проверка на апаратите
    net_autoscan: bool = True             # търсене на мрежови апарати при стартиране
    net_ranges: str = ""                  # празно = /24 около локалните адреси
    buttons_enabled: bool = True          # бутони на масите (Raspberry Pi приемници)
    receiver_key: str = ""                # ключ за достъп до приемниците (ако е зададен на Pi)

    @classmethod
    def path(cls) -> Path:
        return data_dir() / "config.json"

    @classmethod
    def load(cls) -> "AppConfig":
        cfg = cls()
        p = cls.path()
        if p.exists():
            try:
                raw = json.loads(p.read_text("utf-8"))
            except ValueError:
                raw = {}
            known = {f.name for f in fields(cls)}
            for k, v in raw.items():
                if k in known and k != "token":
                    setattr(cfg, k, v)
            cfg.token = _unprotect(raw.get("token_enc", ""))
        return cfg

    def save(self) -> None:
        d = asdict(self)
        d["token_enc"] = _protect(d.pop("token"))
        tmp = self.path().with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self.path())

    def validate(self) -> list[str]:
        errs = []
        if not self.pos_url.startswith(("ws://", "wss://", "http://", "https://")):
            errs.append("Адресът на POS трябва да започва с https:// (Laravel POS) или wss:// (WebSocket)")
        if not self.erpnet_url.startswith(("http://", "https://")):
            errs.append("Адресът на ErpNet.FP трябва да започва с http://")
        if not self.agent_id.strip():
            errs.append("Липсва име на агента")
        if not self.token:
            errs.append("Липсва токен за достъп до POS")
        return errs
