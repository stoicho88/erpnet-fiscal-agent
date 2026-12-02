"""Бутони на масите: откриване на Raspberry Pi приемниците, връзка към тях, обвързване
код на бутон → маса + действие (Сервитьор / Сметка / Отказ).

Нишки: ButtonsHub работи в собствен asyncio loop; callback-ите се викат от тази нишка
(GUI-то ги препраща през Qt сигнали).
"""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlencode

log = logging.getLogger("buttons")

DISCOVERY_PORT = 47800
SERVICE = "table-buttons"
ACTIONS = {"call": "Сервитьор", "bill": "Сметка", "cancel": "Отказ"}
ACTION_ORDER = ("call", "bill", "cancel")
CROSS_RECEIVER_DEDUP_SEC = 2.0          # същият код от два приемника (застъпващо се покритие)


def _no_proxy_kwargs() -> dict:
    """Приемниците са в локалната мрежа → никога през системния/корпоративен прокси.
    websockets >= 15 по подразбиране ползва прокси от средата/системата."""
    import inspect
    from websockets.asyncio.client import connect
    return {"proxy": None} if "proxy" in inspect.signature(connect.__init__).parameters else {}


NO_PROXY = _no_proxy_kwargs()


# ---------------------------------------------------------------------------
# Обвързване бутон → маса
# ---------------------------------------------------------------------------
class ButtonMap:
    """Масите идват от POS (id, име, зона); бутоните се обвързват по id на масата.
    Файлът е локален кеш, за да работи и когато POS временно не е достъпен.
    {"tables": {"t12": {"call": "A10011", ...}}, "names": {"t12": "12"}, "areas": {"t12": "Зала"}}"""

    def __init__(self, path: Path):
        self.path = path
        self.tables: dict[str, dict[str, str]] = {}
        self.names: dict[str, str] = {}
        self.areas: dict[str, str] = {}
        self.from_pos = False
        if path.exists():
            try:
                d = json.loads(path.read_text("utf-8"))
                self.tables, self.names, self.areas = d.get("tables", {}), d.get("names", {}), d.get("areas", {})
            except ValueError:
                log.error("Повреден %s – започвам с празен списък", path)
        self._lock = threading.Lock()

    def save(self) -> None:
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"tables": self.tables, "names": self.names, "areas": self.areas},
                                      ensure_ascii=False, indent=2), "utf-8")
            tmp.replace(self.path)

    def name(self, tid: str) -> str:
        return self.names.get(tid, tid)

    def lookup(self, code: str) -> Optional[tuple[str, str]]:
        code = code.upper()
        for tid, acts in self.tables.items():
            for action, c in acts.items():
                if c and c.upper() == code:
                    return tid, action
        return None

    def assign(self, tid: str, action: str, code: str) -> Optional[tuple[str, str]]:
        """Записва кода; ако е бил на друго място – маха го оттам и връща старото място."""
        if action not in ACTIONS:
            raise ValueError(action)
        code = code.upper()
        old = self.lookup(code)
        if old and old != (tid, action):
            self.tables[old[0]].pop(old[1], None)
        self.tables.setdefault(tid, {})[action] = code
        self.save()
        return old if old != (tid, action) else None

    def unassign(self, tid: str, action: str) -> Optional[str]:
        code = self.tables.get(tid, {}).pop(action, None)
        self.save()
        return code

    def set_pos_tables(self, tables: list[dict]) -> None:
        """Списъкът от POS е истината: маси, които ги няма, отпадат; ако POS праща "buttons",
        те заменят локалните (POS пази обвързванията в своята база)."""
        names, areas, bindings = {}, {}, {}
        for t in tables:
            tid = str(t.get("id", t.get("name", "")))
            if not tid:
                continue
            names[tid] = str(t.get("name", tid))
            areas[tid] = str(t.get("area") or "")
            if isinstance(t.get("buttons"), dict):
                bindings[tid] = {a: str(c).upper() for a, c in t["buttons"].items() if a in ACTIONS and c}
            else:
                bindings[tid] = self.tables.get(tid, {})
        self.names, self.areas, self.tables = names, areas, bindings
        self.from_pos = True
        self.save()

    def sorted_tables(self) -> list[str]:
        import re

        def key(tid):
            n = self.name(tid)
            m = re.match(r"\D*?(\d+)", n)                 # „3 VIP“ → 3, „Т12“ → 12
            return (self.areas.get(tid, ""), int(m.group(1)) if m else 10 ** 9, n.lower())
        return sorted(self.names or self.tables, key=key)


# ---------------------------------------------------------------------------
# Приемници
# ---------------------------------------------------------------------------
@dataclass
class ReceiverInfo:
    id: str
    name: str = ""
    ip: str = ""
    ws_port: int = 8770
    host: str = ""
    version: str = ""
    auth: bool = False
    manual: bool = False
    connected: bool = False
    last_seen: float = 0.0
    last_press: float = 0.0
    presses: int = 0
    error: str = ""

    def public(self) -> dict:
        return asdict(self)


class ButtonsHub:
    def __init__(self, button_map: ButtonMap,
                 on_receivers: Callable[[list[dict]], None],
                 on_press: Callable[[dict], None],
                 key: str = ""):
        self.map = button_map
        self.on_receivers = on_receivers
        self.on_press = on_press
        self.key = key
        self.receivers: dict[str, ReceiverInfo] = {}
        self.manual: list[tuple[str, int]] = []
        self._tasks: dict[str, asyncio.Task] = {}
        self._recent: dict[str, float] = {}
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self._main: Optional[asyncio.Task] = None

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return

        def target():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                self.loop.run_until_complete(self._run())
            except asyncio.CancelledError:
                pass
            finally:
                pending = [t for t in asyncio.all_tasks(self.loop) if not t.done()]
                for t in pending:
                    t.cancel()
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                self.loop.close()

        self.thread = threading.Thread(target=target, name="table-buttons", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.loop and self._main:
            self.loop.call_soon_threadsafe(self._main.cancel)
            self.thread.join(3)

    def add_manual(self, ip: str, port: int = 8770) -> None:
        """Ръчно добавяне по IP (ако UDP broadcast е блокиран в мрежата)."""
        if self.loop:
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._probe_manual(ip, port)))

    def set_key(self, key: str) -> None:
        """Нов ключ → прекъсваме връзките, те се свързват наново с него."""
        self.key = key
        if self.loop:
            def _reset():
                for task in self._tasks.values():
                    task.cancel()
                self._tasks.clear()
                for rid in list(self.receivers):
                    self._tasks[rid] = asyncio.ensure_future(self._client(rid))
            self.loop.call_soon_threadsafe(_reset)

    def rediscover(self) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._send_discover()))

    # ------------------------------------------------------------- internals
    async def _run(self) -> None:
        self._main = asyncio.current_task()
        await self._listen_beacons()
        while True:
            await self._send_discover()
            for ip, port in list(self.manual):
                if not any(r.ip == ip and r.ws_port == port for r in self.receivers.values()):
                    await self._probe_manual(ip, port)
            await asyncio.sleep(15)

    async def _listen_beacons(self) -> None:
        hub = self

        class Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                hub._on_announce(data, addr[0])

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", DISCOVERY_PORT))
            await asyncio.get_running_loop().create_datagram_endpoint(Proto, sock=sock)
        except OSError as e:
            log.warning("Не мога да слушам UDP %d (%s) – ползвам само активно търсене", DISCOVERY_PORT, e)
            sock.close()

    async def _send_discover(self) -> None:
        hub = self

        class Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                hub._on_announce(data, addr[0])

        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", 0))
        transport, _ = await loop.create_datagram_endpoint(Proto, sock=sock)
        msg = json.dumps({"discover": SERVICE}).encode()
        for target in ("255.255.255.255", "127.0.0.1"):
            try:
                transport.sendto(msg, (target, DISCOVERY_PORT))
            except OSError:
                pass
        await asyncio.sleep(1.5)
        transport.close()

    def _on_announce(self, data: bytes, ip: str) -> None:
        try:
            info = json.loads(data)
        except ValueError:
            return
        if info.get("service") != SERVICE or not info.get("id"):
            return
        if ip.startswith("127.") and any(r.id == info["id"] and not r.ip.startswith("127.")
                                          for r in self.receivers.values()):
            return                                  # същият Pi вече е известен по реален адрес
        self._upsert(info, ip)

    def _upsert(self, info: dict, ip: str, manual: bool = False) -> None:
        rid = info["id"]
        r = self.receivers.get(rid)
        new = r is None
        if new:
            r = self.receivers[rid] = ReceiverInfo(id=rid)
            log.info("Намерен приемник %s (%s) на %s", info.get("name"), rid, ip)
        changed_addr = (r.ip, r.ws_port) != (ip, int(info.get("ws_port", 8770)))
        r.name = info.get("name", r.name)
        r.host = info.get("host", r.host)
        r.version = info.get("version", r.version)
        r.auth = bool(info.get("auth"))
        r.manual = r.manual or manual
        r.last_seen = time.time()
        if changed_addr and not (r.connected and ip.startswith("127.")):
            r.ip, r.ws_port = ip, int(info.get("ws_port", 8770))
            old = self._tasks.pop(rid, None)
            if old:
                old.cancel()
        if rid not in self._tasks or self._tasks[rid].done():
            self._tasks[rid] = asyncio.ensure_future(self._client(rid))
        if new or changed_addr:
            self._emit_receivers()

    async def _probe_manual(self, ip: str, port: int) -> None:
        from websockets.asyncio.client import connect
        if (ip, port) not in self.manual:
            self.manual.append((ip, port))
        try:
            async with connect(self._url(ip, port), open_timeout=4, **NO_PROXY) as ws:
                hello = json.loads(await asyncio.wait_for(ws.recv(), 4))
            if hello.get("type") == "hello":
                self._upsert(hello, ip, manual=True)
        except Exception as e:
            log.warning("Няма приемник на %s:%s (%s)", ip, port, e)

    def _url(self, ip: str, port: int) -> str:
        return f"ws://{ip}:{port}/" + (("?" + urlencode({"key": self.key})) if self.key else "")

    async def _client(self, rid: str) -> None:
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed, InvalidStatus
        backoff = 1.0
        while rid in self.receivers:
            r = self.receivers[rid]
            try:
                async with connect(self._url(r.ip, r.ws_port), open_timeout=5, ping_interval=15,
                                   ping_timeout=15, **NO_PROXY) as ws:
                    r.connected, r.error, backoff = True, "", 1.0
                    self._emit_receivers()
                    log.info("Свързан с приемник %s (%s:%s)", r.name, r.ip, r.ws_port)
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except ValueError:
                            continue
                        if msg.get("type") == "hello":
                            r.presses = msg.get("presses", r.presses)
                        elif msg.get("type") == "button":
                            self._on_button(r, msg)
            except asyncio.CancelledError:
                raise
            except InvalidStatus as e:
                r.error = f"HTTP {e.response.status_code}"
            except ConnectionClosed as e:
                r.error = "грешен ключ" if e.rcvd and e.rcvd.code == 1008 else "връзката прекъсна"
            except Exception as e:
                r.error = str(e) or type(e).__name__
            finally:
                if r.connected:
                    log.warning("Връзката с приемник %s прекъсна", r.name)
                r.connected = False
                self._emit_receivers()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    def _on_button(self, r: ReceiverInfo, msg: dict) -> None:
        code = str(msg.get("code", "")).upper()
        if not code:
            return
        now = time.monotonic()
        if now - self._recent.get(code, -99) < CROSS_RECEIVER_DEDUP_SEC:
            return
        self._recent[code] = now
        r.presses += 1
        r.last_press = time.time()
        hit = self.map.lookup(code)
        evt = {
            "code": code, "receiverId": r.id, "receiverName": r.name, "ts": msg.get("ts", time.time()),
            "protocol": msg.get("protocol"), "pulse": msg.get("pulse"),
            "tableId": hit[0] if hit else None, "table": self.map.name(hit[0]) if hit else None,
            "action": hit[1] if hit else None,
            "actionLabel": ACTIONS.get(hit[1]) if hit else None,
        }
        self.on_press(evt)
        self._emit_receivers()

    def _emit_receivers(self) -> None:
        self.on_receivers([r.public() for r in self.receivers.values()])


def pos_event(evt: dict) -> dict:
    """Натиснат бутон → POS."""
    return {"type": "event", "event": "table_button", "tableId": evt["tableId"], "table": evt["table"],
            "action": evt["action"], "actionLabel": evt.get("actionLabel"), "buttonId": evt["code"],
            "receiverId": evt["receiverId"], "ts": evt["ts"]}


def binding_event(op: str, tid: str, name: str, action: str, code: Optional[str],
                  previous: Optional[tuple[str, str]] = None) -> dict:
    """Обвързване/изчистване на бутон → POS (записва се в базата му, потвърждава с event_ack)."""
    ev = {"type": "event", "event": "button_binding", "op": op, "tableId": tid, "table": name,
          "action": action, "actionLabel": ACTIONS[action], "buttonId": code, "ts": time.time()}
    if previous:
        ev["previous"] = {"tableId": previous[0], "action": previous[1]}
    return ev
