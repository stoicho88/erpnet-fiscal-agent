"""Диагностика на връзката с касовия апарат на ниво Windows:
- COM портовете, които Windows вижда (pyserial), с производител и VID:PID;
- USB устройствата без драйвер или с грешка (Get-PnpDevice). Те НЕ създават COM порт,
  затова ErpNet.FP няма как да ги види. Това е най-честата причина „апаратът не се открива“.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Optional

# Известни USB производители/чипове (VID) – подсказка какво е включено
VENDOR_HINTS = {
    0xFFF0: "Datecs (виртуален сериен порт)",
    0x0403: "FTDI USB-Serial чип",
    0x10C4: "Silicon Labs CP210x чип",
    0x1A86: "WCH CH340/CH341 чип",
    0x067B: "Prolific PL2303 чип",
    0x2341: "Arduino",
    0x04B8: "Epson",
}

PNP_ERRORS = {
    "1": "устройството не е конфигурирано правилно",
    "10": "устройството не може да стартира",
    "18": "драйверът трябва да се преинсталира",
    "22": "устройството е изключено (Disabled)",
    "28": "няма инсталиран драйвер",
    "31": "драйверът не се зарежда",
    "43": "Windows спря устройството (докладва проблем)",
    "45": "устройството не е свързано в момента",
    "52": "драйверът не е подписан",
}


@dataclass
class ComPort:
    device: str                       # COM3
    description: str = ""
    manufacturer: str = ""
    vid: Optional[int] = None
    pid: Optional[int] = None
    serial_number: str = ""
    hint: str = ""
    used_by: list[str] = field(default_factory=list)   # printerId-та от ErpNet.FP на този порт

    @property
    def vid_pid(self) -> str:
        return f"{self.vid:04X}:{self.pid:04X}" if self.vid is not None and self.pid is not None else "—"


@dataclass
class ProblemDevice:
    name: str
    instance_id: str
    status: str
    problem: str
    hint: str = ""


def _vid_from_text(text: str) -> Optional[int]:
    m = re.search(r"VID_([0-9A-F]{4})", text, re.I)
    return int(m.group(1), 16) if m else None


def list_com_ports(printer_uris: Optional[dict[str, str]] = None) -> list[ComPort]:
    """printer_uris: {printerId: uri} от ErpNet.FP → кой апарат на кой порт е."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    ports = []
    for p in sorted(list_ports.comports(), key=lambda x: _port_sort_key(x.device)):
        cp = ComPort(device=p.device, description=p.description if p.description != "n/a" else "",
                     manufacturer=p.manufacturer or "", vid=p.vid, pid=p.pid, serial_number=p.serial_number or "")
        cp.hint = VENDOR_HINTS.get(p.vid, "") if p.vid is not None else ""
        if not cp.hint and "datecs" in (cp.description + cp.manufacturer).lower():
            cp.hint = "Datecs"
        if not cp.hint and "tremol" in (cp.description + cp.manufacturer).lower():
            cp.hint = "Tremol"
        ports.append(cp)
    for pid_, uri in (printer_uris or {}).items():
        target = uri.split("://", 1)[1].upper() if "://" in uri else ""
        for cp in ports:
            if cp.device.upper() == target:
                cp.used_by.append(pid_)
    return ports


def _port_sort_key(name: str):
    m = re.match(r"([A-Za-z/]*?)(\d+)$", name)
    return (m.group(1), int(m.group(2))) if m else (name, 0)


def list_problem_devices() -> list[ProblemDevice]:
    """Само Windows: USB/портове устройства със Status != OK (липсващ драйвер, изключени…)."""
    if sys.platform != "win32":
        return []
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-PnpDevice -PresentOnly | Where-Object { $_.Status -ne 'OK' -and "
        "($_.InstanceId -like 'USB\\*' -or $_.InstanceId -like 'FTDIBUS\\*' -or $_.Class -eq 'Ports') } | "
        "ForEach-Object { [pscustomobject]@{ Name=$_.FriendlyName; Id=$_.InstanceId; Status=[string]$_.Status;"
        " Code=[string]$_.ConfigManagerErrorCode } } | ConvertTo-Json -Compress"
    )
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace",
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    except Exception:
        return []
    return parse_pnp_json(out)


def parse_pnp_json(out: str) -> list[ProblemDevice]:
    if not out:
        return []
    try:
        data = json.loads(out)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    res = []
    for d in data:
        code = str(d.get("Code") or "")
        code_num = re.sub(r"\D", "", code) or code
        vid = _vid_from_text(d.get("Id", ""))
        res.append(ProblemDevice(
            name=d.get("Name") or "Неизвестно устройство",
            instance_id=d.get("Id", ""),
            status=d.get("Status", ""),
            problem=PNP_ERRORS.get(code_num, f"грешка {code}" if code else d.get("Status", "")),
            hint=VENDOR_HINTS.get(vid, "") if vid is not None else "",
        ))
    return res


def diagnose(ports: list[ComPort], problems: list[ProblemDevice], printers_found: int) -> str:
    """Кратко заключение за екрана „няма открити апарати“."""
    if printers_found:
        return ""
    if problems:
        names = ", ".join(f"{p.name} ({p.hint})" if p.hint else p.name for p in problems[:3])
        return (f"Windows вижда USB устройство без работещ драйвер: {names}. "
                "Инсталирайте драйвера на касовия апарат и го включете отново.")
    usb_ports = [p for p in ports if p.vid is not None]
    if not ports:
        return ("Windows не вижда нито един COM порт. Ако апаратът е на USB, драйверът му не е инсталиран "
                "или кабелът/апаратът не е включен.")
    if usb_ports:
        names = ", ".join(f"{p.device} – {p.hint or p.description}" for p in usb_ports[:3])
        return (f"Има USB COM порт(ове): {names}, но ErpNet.FP не намира апарат на тях. Проверете дали апаратът "
                "е включен и не е в меню/режим на настройка, после рестартирайте ErpNet.FP.")
    return ("Има само вградени COM портове. Ако апаратът е на USB, драйверът му вероятно не е инсталиран; "
            "ако е на RS-232 кабел – проверете кабела и дали апаратът е включен.")
