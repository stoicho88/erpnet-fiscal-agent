"""Търсене на мрежови касови апарати в локалната мрежа и добавянето им в ErpNet.FP.

ErpNet.FP НЕ открива мрежови апарати сам – само COM портове. Тук:
 1. сканираме локалните подмрежи за отворен TCP 9100 (ISL/ZFP апарати) и 5063 (SIS);
 2. показваме адресите, които още НЕ са добавени в ErpNet.FP;
 3. добавяме избран адрес: /service/printers/configure + /service/detect, а ако драйверът
    не е известен – пробваме драйверите един по един, докато апаратът се появи в /printers.

Внимание: порт 9100 е и стандартният RAW порт на обикновените мрежови принтери. Ако пробваме
фискален протокол срещу такъв принтер, той може да отпечата няколко реда символи. Затова
пробата е само при изрично „Добави“, а адресите, които приличат на офис принтер, се маркират.
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

FISCAL_PORTS = {9100: "ISL/ZFP (Datecs, Daisy, Eltrade, Incotex, ISL, Tremol)", 5063: "SIS"}
OFFICE_PRINTER_PORTS = (631, 515, 80, 443)          # IPP, LPD, уеб интерфейс

# Ред на пробване при „Автоматично“: най-разпространените първо
DRIVER_ORDER_TCP = ["bg.dt.x.isl", "bg.zk.v2.zfp", "bg.dt.p.isl", "bg.dt.c.isl", "bg.dy.isl", "bg.ed.isl",
                    "bg.in.isl", "bg.zk.zfp", "bg.is.icp"]
DRIVER_ORDER_HTTP = ["bg.sis.json"]


@dataclass
class Found:
    ip: str
    port: int
    hostname: str = ""
    mac: str = ""
    extra_ports: list[int] = field(default_factory=list)
    configured_as: Optional[str] = None          # printerId, ако вече е добавен в ErpNet.FP

    @property
    def address(self) -> str:
        return f"{self.ip}:{self.port}"

    @property
    def kind(self) -> str:
        return FISCAL_PORTS.get(self.port, "")

    @property
    def looks_like_office_printer(self) -> bool:
        return self.port == 9100 and any(p in (631, 515) for p in self.extra_ports)

    @property
    def note(self) -> str:
        if self.looks_like_office_printer:
            return "Вероятно обикновен мрежов принтер (IPP/LPD)"
        if self.extra_ports:
            return "Има уеб интерфейс (порт " + ", ".join(map(str, self.extra_ports)) + ")"
        return ""


# ------------------------------------------------------------------ подмрежи
def local_ipv4() -> list[str]:
    ips: set[str] = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))                # не праща пакети – само избира интерфейс
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    good = []
    for ip in ips:
        a = ipaddress.ip_address(ip)
        if a.is_private and not a.is_loopback and not a.is_link_local:
            good.append(ip)
    return sorted(good)


def default_networks() -> list[str]:
    """/24 около всеки локален адрес (типичната мрежа в магазин/ресторант)."""
    nets = {str(ipaddress.ip_network(f"{ip}/24", strict=False)) for ip in local_ipv4()}
    return sorted(nets)


def parse_targets(text: str) -> list[str]:
    """'192.168.1.0/24, 10.0.0.5, 10.0.1.10-40' → списък с IP адреси (макс. 4096)."""
    hosts: list[str] = []
    for part in re.split(r"[,\s;]+", text.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+\.\d+\.\d+\.)(\d+)-(\d+)", part)
        if m:
            a, b = int(m.group(2)), int(m.group(3))
            hosts += [f"{m.group(1)}{i}" for i in range(min(a, b), min(max(a, b), 255) + 1)]
        elif "/" in part:
            net = ipaddress.ip_network(part, strict=False)
            if net.num_addresses > 4096:
                raise ValueError(f"{part} е твърде голяма мрежа (макс. /20)")
            hosts += [str(h) for h in (net.hosts() if net.num_addresses > 2 else net)]
        else:
            hosts.append(str(ipaddress.ip_address(part)))
    if len(hosts) > 4096:
        raise ValueError("Твърде много адреси (макс. 4096)")
    return list(dict.fromkeys(hosts))


# ------------------------------------------------------------------ сканиране
async def _probe(ip: str, port: int, timeout: float) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    w.close()                                    # затваряме веднага – НЕ пращаме нищо
    try:
        await asyncio.wait_for(w.wait_closed(), 1)
    except Exception:
        pass
    return True


async def scan_async(hosts: Iterable[str], ports: Iterable[int] = tuple(FISCAL_PORTS), timeout: float = 0.6,
                     concurrency: int = 200, progress: Optional[Callable[[int, int], None]] = None) -> list[Found]:
    hosts, ports = list(hosts), list(ports)
    sem = asyncio.Semaphore(concurrency)
    total, done = len(hosts) * len(ports), 0
    found: list[Found] = []

    async def one(ip, port):
        nonlocal done
        async with sem:
            ok = await _probe(ip, port, timeout)
        done += 1
        if progress and (done % 25 == 0 or done == total):
            progress(done, total)
        if ok:
            found.append(Found(ip, port))

    await asyncio.gather(*(one(h, p) for h in hosts for p in ports))

    async def enrich(f: Found):
        async with sem:
            checks = await asyncio.gather(*(_probe(f.ip, p, timeout) for p in OFFICE_PRINTER_PORTS))
        f.extra_ports = [p for p, ok in zip(OFFICE_PRINTER_PORTS, checks) if ok]
        try:
            f.hostname = (await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(None, socket.gethostbyaddr, f.ip), 1.5))[0]
        except Exception:
            pass

    await asyncio.gather(*(enrich(f) for f in found))
    macs = arp_table()
    for f in found:
        f.mac = macs.get(f.ip, "")
    found.sort(key=lambda f: (ipaddress.ip_address(f.ip), f.port))
    return found


def scan(hosts: Iterable[str], **kw) -> list[Found]:
    return asyncio.run(scan_async(hosts, **kw))


def arp_table() -> dict[str, str]:
    """IP → MAC от ARP кеша (полезно за разпознаване на апарата след смяна на IP)."""
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5, errors="replace",
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        return {}
    res = {}
    for m in re.finditer(r"(\d+\.\d+\.\d+\.\d+)\D+?([0-9a-fA-F]{2}(?:[-:][0-9a-fA-F]{2}){5})", out):
        res[m.group(1)] = m.group(2).replace("-", ":").upper()
    return res


def mark_configured(found: list[Found], configured: dict[str, dict], infos: dict[str, dict]) -> None:
    """Отбелязва адресите, които вече са в ErpNet.FP (ръчно добавени или открити)."""
    owners: dict[str, str] = {}
    for pid, cfg in configured.items():
        owners[_addr_of(cfg.get("uri") or cfg.get("Uri") or "")] = pid
    for pid, info in infos.items():
        owners.setdefault(_addr_of(info.get("uri", "")), pid)
    for f in found:
        f.configured_as = owners.get(f.address) or (owners.get(f.ip) if f.port == 9100 else None)


def _addr_of(uri: str) -> str:
    """'bg.dt.x.isl.tcp://192.168.1.5:9100' → '192.168.1.5:9100'; без порт → '192.168.1.5:9100'."""
    if "://" not in uri:
        return ""
    scheme, rest = uri.split("://", 1)
    rest = rest.split("/", 1)[0]
    if ":" not in rest:
        rest += ":9100" if scheme.endswith(".tcp") else ":80"
    return rest


def printer_id_for(ip: str, port: int) -> str:
    return f"net-{ip.replace('.', '-')}" + ("" if port in (9100, 5063) else f"-{port}")


def uri_for(driver: str, ip: str, port: int) -> str:
    transport = "http" if driver == "bg.sis.json" else "tcp"
    return f"{driver}.{transport}://{ip}:{port}"


# ------------------------------------------------------------------ добавяне в ErpNet.FP
def add_to_erpnet(erp_url: str, ip: str, port: int, driver: Optional[str] = None,
                  printer_id: Optional[str] = None,
                  progress: Callable[[str], None] = lambda s: None) -> tuple[bool, str, Optional[dict]]:
    """Връща (ok, съобщение, DeviceInfo). Синхронно – вика се от фонова нишка."""
    import httpx

    pid = (printer_id or printer_id_for(ip, port)).lower()
    candidates = [driver] if driver else (DRIVER_ORDER_HTTP if port == 5063 else DRIVER_ORDER_TCP)
    with httpx.Client(base_url=erp_url, timeout=15) as c:
        try:
            configured = c.get("/service/printers").json()
        except httpx.HTTPError as e:
            return False, f"ErpNet.FP не отговаря: {e}", None
        if pid in configured:
            c.post("/service/printers/delete", json={"id": pid, "uri": ""})

        for n, drv in enumerate(candidates, 1):
            uri = uri_for(drv, ip, port)
            progress(f"[{n}/{len(candidates)}] Пробвам {drv} → {uri}")
            r = c.post("/service/printers/configure", json={"id": pid, "uri": uri})
            if r.status_code != 200:
                return False, f"ErpNet.FP отказа записа (HTTP {r.status_code})", None
            ok, err = _detect(c, progress)
            if not ok:
                c.post("/service/printers/delete", json={"id": pid, "uri": ""})
                return False, err, None
            printers = c.get("/printers").json()
            if pid in printers:
                info = printers[pid]
                return True, f"Добавен като {pid}: {info.get('manufacturer')} {info.get('model')} ({drv})", info
            c.post("/service/printers/delete", json={"id": pid, "uri": ""})

        _detect(c, progress)                     # връщаме ErpNet.FP в чисто състояние
    tried = ", ".join(candidates)
    return False, f"На {ip}:{port} не отговори касов апарат (пробвани: {tried}).", None


def remove_from_erpnet(erp_url: str, printer_id: str, progress: Callable[[str], None] = lambda s: None) -> tuple[bool, str]:
    import httpx
    with httpx.Client(base_url=erp_url, timeout=15) as c:
        r = c.post("/service/printers/delete", json={"id": printer_id, "uri": ""})
        if r.status_code != 200:
            return False, f"{printer_id} не е ръчно добавен апарат (автоматично откритите не се трият)"
        ok, err = _detect(c, progress)
        return ok, f"{printer_id} е премахнат" if ok else err


def _detect(c, progress) -> tuple[bool, str]:
    """GET /service/detect е синхронен (връща след като свърши). 423 = зает → чакаме."""
    progress("ErpNet.FP търси апаратите…")
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            r = c.get("/service/detect", timeout=180)
        except Exception as e:
            return False, f"ErpNet.FP не отговаря по време на търсенето: {e}"
        if r.status_code == 200:
            return True, ""
        time.sleep(2)                            # 423 – има задачи в опашката или вече търси
    return False, "ErpNet.FP е зает твърде дълго (има неотпечатани задачи?)"
