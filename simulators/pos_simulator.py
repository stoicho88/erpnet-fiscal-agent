"""
Симулатор на POS система: WebSocket сървър, към който се връзва fiscal_agent.py.
Изпраща команди за печат на касови бонове (с произволни колички) и други операции.

    python simulators/pos_simulator.py                 # интерактивно меню, ws://localhost:8765/ws/agent
    python simulators/pos_simulator.py --auto          # автоматичен тест на всички апарати и сценарии
    python agent/fiscal_agent.py --pos ws://localhost:8765/ws/agent
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from backend.fiscal_core import CartItem, SaleRequest, UnpGenerator, build_erpnet_receipt

PRODUCTS = [
    ("Кафе еспресо", "2.50"), ("Капучино", "3.80"), ("Минерална вода 0.5л", "1.60"),
    ("Сандвич с пилешко филе и печени зеленчуци", "6.90"), ("Кроасан с шоколад", "2.90"),
    ("Салата Шопска", "7.50"), ("Хляб Добруджа 500г", "1.95"), ("Сирене краве БДС 1кг", "16.40"),
    ("Бира Загорка 0.5л", "2.70"), ("Прясно мляко 3.6% 1л", "2.85"),
]

C = {"ok": "\033[92m", "err": "\033[91m", "warn": "\033[93m", "dim": "\033[90m", "b": "\033[1m", "x": "\033[0m"}


class PosSimulator:
    def __init__(self, token: str):
        self.token = token
        self.agent: ServerConnection | None = None
        self.hello: dict = {}
        self.pending: dict[str, asyncio.Future] = {}
        self.unp = UnpGenerator(Path("pos_sim_unp.json"))
        self.connected = asyncio.Event()
        self.last_unp: dict | None = None
        # маси на симулирания POS (в истинския – от базата)
        self.tables = [{"id": f"t{i}", "name": str(i), "area": "Зала", "buttons": {}} for i in range(1, 7)]

    # ---------------------------------------------------------------- server
    async def handler(self, ws: ServerConnection) -> None:
        q = parse_qs(urlparse(ws.request.path).query)
        if q.get("token", [""])[0] != self.token:
            print(f"{C['err']}Агент с грешен токен – отказан{C['x']}")
            await ws.close(1008, "bad token")
            return
        self.agent = ws
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg["type"] == "hello":
                    self.hello = msg
                    self.connected.set()
                    self.print_hello()
                elif msg["type"] == "get_tables":
                    await ws.send(json.dumps({"type": "tables", "tables": self.tables}, ensure_ascii=False))
                elif msg["type"] == "event" and msg.get("event") == "button_binding":
                    t = next((x for x in self.tables if x["id"] == msg.get("tableId")), None)
                    if t is not None:
                        if msg["op"] == "assign":
                            for x in self.tables:
                                x["buttons"] = {a: c for a, c in x["buttons"].items() if c != msg["buttonId"]}
                            t["buttons"][msg["action"]] = msg["buttonId"]
                        else:
                            t["buttons"].pop(msg["action"], None)
                    print(f"\n💾 Обвързване: {msg['op']} маса {msg.get('table')} / {msg.get('actionLabel')} = {msg.get('buttonId')}")
                    await ws.send(json.dumps({"type": "event_ack", "id": msg.get("id"), "ok": t is not None,
                                              "error": None if t else "няма такава маса"}))
                elif msg["type"] == "event" and msg.get("event") == "table_button":
                    print(f"\n{C['b']}🔔 Маса {msg['table']} – {msg['actionLabel']}{C['x']} (бутон {msg['buttonId']})")
                elif msg["type"] == "result":
                    fut = self.pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
        except ConnectionClosed:
            pass
        finally:
            if self.agent is ws:
                self.agent = None
                self.connected.clear()
                print(f"\n{C['warn']}Агентът прекъсна{C['x']}")

    def print_hello(self) -> None:
        h = self.hello
        print(f"\n{C['ok']}Агент '{h['agentId']}' свързан{C['x']} (host {h.get('host')}), "
              f"ErpNet.FP: {'OK' if h['erpnetOk'] else C['err'] + str(h.get('erpnetError')) + C['x']}")
        for p in h.get("printers", []):
            print(f"   {p['id']:10} {p['manufacturer']:15} {p['model']:14} {p['driver']:13} "
                  f"плащания: {','.join(p['paymentTypes'] or [])}")

    async def send(self, op: str, printer_id: str | None = None, data: dict | None = None,
                   force: bool = False, timeout: float = 45) -> dict:
        if not self.agent:
            raise RuntimeError("Няма свързан агент")
        cid = str(uuid.uuid4())
        fut = asyncio.get_running_loop().create_future()
        self.pending[cid] = fut
        cmd = {"type": "command", "id": cid, "op": op, "printerId": printer_id, "data": data or {}}
        if force:
            cmd["force"] = True
        await self.agent.send(json.dumps(cmd, ensure_ascii=False))
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self.pending.pop(cid, None)

    # --------------------------------------------------------------- helpers
    def random_sale(self, payment: str = "cash", device_serial: str = "DT000000",
                    long_names: bool = False) -> dict:
        items = []
        for name, price in random.sample(PRODUCTS, random.randint(1, 4)):
            if long_names:
                name = name + " – промо пакет със специална отстъпка за лоялни клиенти"
            items.append(CartItem(name=name, quantity=Decimal(random.choice(["1", "2", "0.5", "1.250"])),
                                  unit_price=Decimal(price), vat_group=2,
                                  discount_percent=Decimal("10") if random.random() < 0.2 else None))
        sale = SaleRequest(items=items, payment_method=payment, device_serial=device_serial,
                           operator_code="0001", footer="Благодарим Ви!")
        if payment == "cash":
            sale.cash_given = (sale.total + Decimal("5")).quantize(Decimal("1"))
        unp = self.unp.next(sale.device_serial, sale.operator_code)
        return build_erpnet_receipt(sale, unp)

    def show(self, title: str, res: dict) -> bool:
        if res.get("ok"):
            d = res.get("data") or {}
            extra = f" бон №{d['receiptNumber']} сума {d['receiptAmount']}" if isinstance(d, dict) and "receiptNumber" in d else ""
            dup = f" {C['warn']}(ДУБЛИКАТ – не е печатан отново){C['x']}" if res.get("duplicate") else ""
            print(f"{C['ok']}✓ {title}{C['x']}{extra}{dup}")
            for w in res.get("warnings", []):
                print(f"   {C['warn']}! {w}{C['x']}")
            if not extra and d:
                print(f"   {C['dim']}{json.dumps(d, ensure_ascii=False)[:300]}{C['x']}")
            return True
        e = res.get("error", {})
        print(f"{C['err']}✗ {title}: {e.get('code')} – {e.get('text')}{C['x']}")
        for d in e.get("details") or []:
            print(f"   {C['dim']}{d}{C['x']}")
        return False

    def printers(self) -> list[dict]:
        return self.hello.get("printers", [])

    async def print_receipt(self, pid: str, payment: str = "cash", long_names: bool = False) -> dict:
        serial = next((p["serialNumber"] for p in self.printers() if p["id"] == pid), "DT000000")
        doc = self.random_sale(payment, serial, long_names)
        self.last_unp = {"pid": pid, "doc": doc}
        return await self.send("print_receipt", pid, doc)

    # --------------------------------------------------------------- modes
    async def interactive(self) -> None:
        loop = asyncio.get_running_loop()
        menu = (f"\n{C['b']}POS симулатор{C['x']}  "
                "[1] бон в брой  [2] бон с карта  [3] същия УНП отново  [4] дълги имена  "
                "[5] неподдържано плащане  [s] статус  [x] X-отчет  [z] Z-отчет  [c] каса  "
                "[d] дубликат  [p] смени апарат  [a] всички апарати  [q] изход")
        current: str | None = None
        while True:
            if not self.connected.is_set():
                print(f"{C['dim']}Чакам агент…{C['x']}")
                await self.connected.wait()
            ids = [p["id"] for p in self.printers()]
            if current not in ids:
                current = ids[0] if ids else None
            print(menu)
            ch = (await loop.run_in_executor(None, input, f"[{current}]> ")).strip().lower()
            try:
                if ch == "q":
                    return
                elif ch == "1":
                    self.show("Бон в брой", await self.print_receipt(current, "cash"))
                elif ch == "2":
                    self.show("Бон с карта", await self.print_receipt(current, "card"))
                elif ch == "3":
                    if not self.last_unp:
                        print("Още няма отпечатан бон")
                    else:
                        r = await self.send("print_receipt", self.last_unp["pid"], self.last_unp["doc"])
                        self.show(f"Повторно изпращане на {self.last_unp['doc']['uniqueSaleNumber']}", r)
                elif ch == "4":
                    self.show("Бон с дълги имена", await self.print_receipt(current, "cash", long_names=True))
                elif ch == "5":
                    self.show("Бон с плащане 'damage'", await self.print_receipt(current, "damage"))
                elif ch in ("s", "x", "z", "c", "d"):
                    op = {"s": "status", "x": "x_report", "z": "z_report", "c": "cash", "d": "duplicate"}[ch]
                    self.show(op, await self.send(op, current))
                elif ch == "p":
                    for i, pid in enumerate(ids, 1):
                        print(f"  {i}. {pid}")
                    n = await loop.run_in_executor(None, input, "Номер: ")
                    current = ids[int(n) - 1]
                elif ch == "a":
                    await self.all_printers()
            except Exception as e:
                print(f"{C['err']}{type(e).__name__}: {e}{C['x']}")

    async def all_printers(self) -> tuple[int, int]:
        ok = fail = 0
        for p in self.printers():
            r = await self.print_receipt(p["id"], "cash", long_names=True)
            if self.show(f"{p['manufacturer']} {p['model']} ({p['driver']})", r):
                ok += 1
            else:
                fail += 1
        return ok, fail

    async def auto(self) -> int:
        await asyncio.wait_for(self.connected.wait(), 30)
        await asyncio.sleep(0.2)
        fails = 0

        def check(cond: bool, label: str):
            nonlocal fails
            print(f"{C['ok'] + 'PASS' if cond else C['err'] + 'FAIL'}{C['x']} {label}")
            fails += 0 if cond else 1

        print(f"\n{C['b']}1) Бон на всеки апарат (дълги имена → съкращаване по лимита на апарата){C['x']}")
        ok, fail = await self.all_printers()
        check(fail == 0 and ok == len(self.printers()), f"{ok}/{len(self.printers())} апарата")

        pid = self.printers()[0]["id"]
        print(f"\n{C['b']}2) Двоен печат със същия УНП{C['x']}")
        first = await self.print_receipt(pid, "card")
        again = await self.send("print_receipt", pid, self.last_unp["doc"])
        self.show("повторно", again)
        check(first["ok"] and again.get("duplicate") is True, "вторият път не се печата")

        print(f"\n{C['b']}3) Неподдържано плащане (Tremol V2 приема само cash/card/check){C['x']}")
        v2 = next((p["id"] for p in self.printers() if p["driver"] == "bg.zk.v2.zfp"), None)
        if v2:
            r = await self.print_receipt(v2, "bank")
            self.show("bank на Tremol V2", r)
            check(not r["ok"] and r["error"]["code"] == "E406", "отказано локално с E406")

        print(f"\n{C['b']}4) Фактура на апарат без поддръжка → E413{C['x']}")
        r = await self.send("invoice", pid, self.random_sale())
        self.show("invoice", r)
        check(not r["ok"] and r["error"]["code"] == "E413", "E413")

        print(f"\n{C['b']}5) Отчети и каса{C['x']}")
        for op in ("status", "cash", "x_report", "duplicate"):
            check(self.show(op, await self.send(op, pid)), op)

        print(f"\n{C['b']}6) Несъществуващ апарат{C['x']}")
        r = await self.send("status", "xx999999")
        self.show("status xx999999", r)
        check(r["error"]["code"] == "AGENT_PRINTER_NOT_FOUND", "AGENT_PRINTER_NOT_FOUND")

        print(f"\n{'ВСИЧКИ ТЕСТОВЕ МИНАХА' if not fails else f'{fails} ТЕСТА СЕ ПРОВАЛИХА'}")
        return fails


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default="devtoken")
    ap.add_argument("--auto", action="store_true", help="автоматичен тест и изход")
    a = ap.parse_args()
    sim = PosSimulator(a.token)
    async with serve(sim.handler, a.host, a.port):
        print(f"POS симулатор слуша на ws://{a.host}:{a.port}/ws/agent (token={a.token})")
        if a.auto:
            return await sim.auto()
        await sim.interactive()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
