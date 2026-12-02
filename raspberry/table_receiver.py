#!/usr/bin/env python3
"""
Приемник за бутоните на масите (Raspberry Pi + 433 MHz радио модул).

  бутон на масата ──433 MHz──► приемник (RXB6/SRX882/XY-MK-5V) ──GPIO──► този скрипт
       ──WebSocket :8770──► ErpNet Фискален Агент (Windows) ──► POS/ERP

• Декодира кодовете с rpi-rf (EV1527 / PT2262 – протоколи 1–6). На Raspberry Pi 5
  RPi.GPIO не работи – инсталирайте rpi-lgpio (съвместим заместител), install.sh го прави.
• Едно натискане праща кода ~10 пъти → обединяваме повторенията (DEBOUNCE_SEC).
• Обявява се в мрежата: UDP broadcast на порт 47800 на всеки 3 сек + отговаря на „discover“.
• WebSocket сървър на порт 8770: праща {"type":"button", ...} на всички свързани клиенти.

Без хардуер (на всеки компютър):  python3 table_receiver.py --source sim
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

VERSION = "1.0.0"
DISCOVERY_PORT = 47800
SERVICE = "table-buttons"
log = logging.getLogger("receiver")


def receiver_id() -> str:
    """Стабилно ID на приемника: серийния номер на Pi, иначе MAC."""
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("Serial"):
                return "rpi-" + line.split(":")[1].strip()[-8:]
    except OSError:
        pass
    return "rcv-" + f"{uuid.getnode():012x}"[-8:]


# ------------------------------------------------------------------ източници на кодове
class RFSource:
    """433 MHz чрез rpi-rf. Извиква on_code(code, protocol, pulse) от фонова нишка."""

    def __init__(self, gpio: int):
        self.gpio = gpio

    def run(self, on_code, stop: threading.Event) -> None:
        from rpi_rf import RFDevice                       # pip install rpi-rf (+ rpi-lgpio на Pi 5)
        dev = RFDevice(self.gpio)
        dev.enable_rx()
        log.info("Слушам 433 MHz на GPIO%d", self.gpio)
        ts = None
        try:
            while not stop.is_set():
                if dev.rx_code_timestamp != ts:
                    ts = dev.rx_code_timestamp
                    on_code(dev.rx_code, dev.rx_proto, dev.rx_pulselength)
                time.sleep(0.01)
        finally:
            dev.cleanup()


class SimSource:
    """Симулатор: 6 маси × 3 бутона. Enter = случайно натискане, или автоматично на N сек."""

    CODES = [0xA10000 + t * 0x10 + k for t in range(1, 7) for k in (1, 2, 4)]

    def __init__(self, every: float):
        self.every = every

    def run(self, on_code, stop: threading.Event) -> None:
        log.info("СИМУЛАТОР: кодове %s", ", ".join(f"{c:06X}" for c in self.CODES[:6]) + "…")
        if self.every > 0:
            while not stop.wait(self.every):
                self._press(on_code, random.choice(self.CODES))
        else:
            print("Enter = натискане на случаен бутон, или въведете код (hex), напр. A10011")
            for line in sys.stdin:
                line = line.strip()
                self._press(on_code, int(line, 16) if line else random.choice(self.CODES))

    @staticmethod
    def _press(on_code, code):
        for _ in range(8):                                # като истински бутон – повтаря кода
            on_code(code, 1, 350)
            time.sleep(0.02)


# ------------------------------------------------------------------ приемник
class Receiver:
    def __init__(self, name: str, ws_port: int, debounce: float, key: str, min_bits_code: int):
        self.id = receiver_id()
        self.name = name
        self.ws_port = ws_port
        self.debounce = debounce
        self.key = key
        self.min_code = min_bits_code
        self.clients: set = set()
        self.last: dict[int, float] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.presses = 0
        self.started = time.time()

    def info(self) -> dict:
        return {"service": SERVICE, "id": self.id, "name": self.name, "ws_port": self.ws_port,
                "version": VERSION, "host": socket.gethostname(), "auth": bool(self.key)}

    # извиква се от нишката на радиото
    def on_code(self, code: int, protocol: int, pulse: int) -> None:
        if code is None or code < self.min_code:          # шум
            return
        now = time.monotonic()
        if now - self.last.get(code, 0) < self.debounce:
            self.last[code] = now
            return
        self.last[code] = now
        self.presses += 1
        msg = {"type": "button", "code": f"{code:06X}", "protocol": protocol, "pulse": pulse,
               "receiverId": self.id, "ts": time.time()}
        log.info("Бутон %s (протокол %s, %s µs)", msg["code"], protocol, pulse)
        if self.loop:
            self.loop.call_soon_threadsafe(asyncio.ensure_future, self.broadcast(msg))

    async def broadcast(self, msg: dict) -> None:
        data = json.dumps(msg)
        for ws in list(self.clients):
            try:
                await ws.send(data)
            except Exception:
                self.clients.discard(ws)

    async def ws_handler(self, ws) -> None:
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(ws.request.path).query)
        if self.key and q.get("key", [""])[0] != self.key:
            await ws.close(1008, "bad key")
            return
        self.clients.add(ws)
        peer = ws.remote_address[0] if ws.remote_address else "?"
        log.info("Клиент %s се свърза (%d общо)", peer, len(self.clients))
        try:
            await ws.send(json.dumps({"type": "hello", **self.info(), "presses": self.presses,
                                      "uptime": int(time.time() - self.started)}))
            async for raw in ws:                          # единствената команда: ping
                try:
                    if json.loads(raw).get("type") == "ping":
                        await ws.send(json.dumps({"type": "pong", "ts": time.time()}))
                except ValueError:
                    pass
        except Exception:
            pass
        finally:
            self.clients.discard(ws)
            log.info("Клиент %s прекъсна", peer)

    # ------------------------------------------------------------- UDP откриване
    async def discovery(self) -> None:
        loop = asyncio.get_running_loop()
        recv = self

        class Proto(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.t = transport

            def datagram_received(self, data, addr):
                try:
                    req = json.loads(data)
                except ValueError:
                    return
                if req.get("discover") == SERVICE:
                    self.t.sendto(json.dumps(recv.info()).encode(), addr)

        listen = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listen.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listen.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        listen.bind(("", DISCOVERY_PORT))
        await loop.create_datagram_endpoint(Proto, sock=listen)

        beacon = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        beacon.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        payload = json.dumps(self.info()).encode()
        while True:
            for target in ("255.255.255.255", "127.0.0.1"):
                try:
                    beacon.sendto(payload, (target, DISCOVERY_PORT))
                except OSError:
                    pass
            await asyncio.sleep(3)

    async def run(self, source) -> None:
        from websockets.asyncio.server import serve
        self.loop = asyncio.get_running_loop()
        stop = threading.Event()
        threading.Thread(target=source.run, args=(self.on_code, stop), daemon=True, name="radio").start()
        async with serve(self.ws_handler, "0.0.0.0", self.ws_port, ping_interval=20):
            log.info("Приемник %s (%s) – WebSocket :%d, откриване UDP :%d", self.name, self.id,
                     self.ws_port, DISCOVERY_PORT)
            try:
                await self.discovery()
            finally:
                stop.set()


def main() -> None:
    ap = argparse.ArgumentParser(description="Приемник за бутоните на масите (433 MHz)")
    ap.add_argument("--source", choices=["rf", "sim"], default=os.getenv("RECEIVER_SOURCE", "rf"))
    ap.add_argument("--gpio", type=int, default=int(os.getenv("RECEIVER_GPIO", "27")),
                    help="BCM номер на пина с DATA на приемника (по подразбиране 27)")
    ap.add_argument("--name", default=os.getenv("RECEIVER_NAME", socket.gethostname()))
    ap.add_argument("--port", type=int, default=int(os.getenv("RECEIVER_PORT", "8770")))
    ap.add_argument("--debounce", type=float, default=float(os.getenv("RECEIVER_DEBOUNCE", "1.5")),
                    help="сек, в които повторенията на същия код се броят за едно натискане")
    ap.add_argument("--min-code", type=int, default=int(os.getenv("RECEIVER_MIN_CODE", "4096")),
                    help="кодове под тази стойност се смятат за шум")
    ap.add_argument("--key", default=os.getenv("RECEIVER_KEY", ""), help="незадължителен ключ за достъп")
    ap.add_argument("--sim-every", type=float, default=0, help="симулатор: натискане на всеки N сек (0 = с Enter)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    src = SimSource(a.sim_every) if a.source == "sim" else RFSource(a.gpio)
    try:
        asyncio.run(Receiver(a.name, a.port, a.debounce, a.key, a.min_code).run(src))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
