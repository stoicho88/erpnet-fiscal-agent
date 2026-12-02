"""
Симулатор на ErpNet.FP (същото REST API, порт 8001) с по един виртуален касов апарат
за ВСЕКИ драйвер от ErpNet.FP: Datecs C/P/X, Daisy, Eltrade, Incotex, ISL, Tremol, Tremol V2, SIS.

Стартиране:
    python simulators/erpnet_fp_mock.py            # http://localhost:8001
Симулиране на проблеми:
    curl -X POST localhost:8001/_sim/dt000003/fault -H 'content-type: application/json' -d '{"code":"E301"}'
    curl -X POST localhost:8001/_sim/dt000003/fault -d '{"code":null}' -H 'content-type: application/json'  # махни
    curl -X POST localhost:8001/_sim/dt000003/offline -d '{"offline":true}' -H 'content-type: application/json'
    curl localhost:8001/_sim/dt000003/journal       # отпечатаните бонове
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn
from fastapi import Body, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from common.erpnet import DRIVERS, ERROR_CODES, TAX_GROUPS

app = FastAPI(title="ErpNet.FP MOCK")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

DELAY = float(os.getenv("MOCK_DELAY", "0.6"))     # сек – имитира време за печат
TWO = Decimal("0.01")

# Примерен модел за всеки драйвер (може да се смени в каталога)
SAMPLE_MODEL = {
    "bg.dt.c.isl": "DP-25", "bg.dt.p.isl": "FP-2000", "bg.dt.x.isl": "FP-700X",
    "bg.dy.isl": "Compact M", "bg.ed.isl": "A1 KL", "bg.in.isl": "300SM KL-Q",
    "bg.is.icp": "ISL5011S-KL", "bg.zk.zfp": "M20", "bg.zk.v2.zfp": "FP01-KL-V2",
    "bg.sis.json": "MF-P1200DN",
}
# Daisy/Incotex четат лимитите от апарата – тук подаваме типичните стойности
RUNTIME_LIMITS = {"bg.dy.isl": (36, 42), "bg.in.isl": (36, 42)}


class VirtualPrinter:
    def __init__(self, n: int, driver: str, pid: Optional[str] = None, uri: Optional[str] = None):
        spec = DRIVERS[driver]
        prefix = spec.serial_prefixes[0] if spec.serial_prefixes else "SI"
        self.serial = f"{prefix}{n:06d}"
        self.id = pid or self.serial.lower()
        self.spec = spec
        model = SAMPLE_MODEL[driver]
        item_max, comment_max = RUNTIME_LIMITS.get(driver, (spec.item_text_max, spec.comment_text_max))
        if model in spec.model_columns:
            comment_max = spec.model_columns[model] - 2
        transport = spec.transports[0]
        self.info: dict[str, Any] = {
            "uri": uri or f"{driver}.{transport}://{'192.168.1.%d:4999' % (50 + n) if transport != 'com' else 'COM%d' % n}",
            "serialNumber": self.serial,
            "fiscalMemorySerialNumber": f"0{n:07d}",
            "manufacturer": spec.manufacturer,
            "model": model,
            "firmwareVersion": "MOCK 1.0",
            "itemTextMaxLength": item_max,
            "commentTextMaxLength": comment_max,
            "operatorPasswordMaxLength": spec.operator_password_max,
            "taxIdentificationNumber": "123456789",
            "supportedPaymentTypes": list(spec.payment_types),
            "supportsSubTotalAmountModifiers": spec.supports_subtotal_modifiers,
            "subTotalAmountModifiersRequireTaxGroup": driver == "bg.sis.json",
            "supportsInvoice": spec.supports_invoice,
            "supportsCreditNote": spec.supports_invoice,
            "supportsPeriodReport": True,
            "supportPaymentTerminal": spec.supports_payment_terminal,
            "usePaymentTerminal": False,
        }
        self.fault: Optional[str] = None
        self.offline = False
        self.receipt_no = 0
        self.cash = Decimal("0")
        self.journal: list[dict] = []
        self.lock = asyncio.Lock()


PRINTERS: dict[str, VirtualPrinter] = {}
AUTO_COUNT = int(os.getenv("MOCK_AUTO_PRINTERS", str(len(DRIVERS))))   # 0 = без COM апарати
for i, drv in enumerate(list(DRIVERS)[:AUTO_COUNT], 1):
    p = VirtualPrinter(i, drv)
    PRINTERS[p.id] = p
AUTO_IDS = set(PRINTERS)

# Мрежови „апарати“: адрес → драйвер ("office" = обикновен принтер на 9100 + IPP 631)
NET_DEVICES: dict[str, str] = dict(
    x.split("=", 1) for x in os.getenv(
        "MOCK_NET", "127.0.0.5:9100=bg.dt.x.isl,127.0.0.6:9100=bg.zk.v2.zfp,"
                    "127.0.0.7:5063=bg.sis.json,127.0.0.9:9100=office").split(",") if "=" in x)
CONFIGURED: dict[str, dict] = {}          # ръчно добавени: id → {"uri": ...}
OFFICE_GARBAGE: list[str] = []            # „отпечатани боклуци“ на офис принтера при грешна проба
_net_counter = [100]


async def _start_net_listeners():
    async def handler(r, w):
        try:
            await asyncio.wait_for(r.read(64), 0.5)
        except Exception:
            pass
        w.close()
    for addr, drv in NET_DEVICES.items():
        host, port = addr.rsplit(":", 1)
        ports = [int(port)] + ([631] if drv == "office" else [])
        for prt in ports:
            try:
                await asyncio.start_server(handler, host, prt)
            except OSError as e:
                print(f"[mock] не мога да слушам на {host}:{prt}: {e}")


@app.on_event("startup")
async def _startup():
    await _start_net_listeners()


def msg(t: str, code: Optional[str] = None, text: str = "") -> dict:
    m = {"type": t, "text": text or ERROR_CODES.get(code or "", "")}
    if code:
        m["code"] = code
    return m


def fail(code: str, text: str = "") -> dict:
    return {"ok": False, "messages": [msg("error", code, text)]}


def get_printer(pid: str) -> VirtualPrinter:
    p = PRINTERS.get(pid.lower())
    if not p:
        raise HTTPException(404)
    return p


async def run(p: VirtualPrinter, fn) -> dict:
    """Общ wrapper: сериализира достъпа, симулира изключен апарат и хардуерни грешки."""
    if p.offline:
        await asyncio.sleep(3)
        return fail("E101")
    async with p.lock:
        await asyncio.sleep(DELAY)
        if p.fault:
            return fail(p.fault)
        res = fn()
        res.setdefault("ok", True)
        res.setdefault("messages", [])
        return res


def compute_total(items: list[dict], info: dict) -> tuple[Decimal, Optional[dict]]:
    total = Decimal("0")
    for n, it in enumerate(items, 1):
        kind = it.get("type", "sale")
        text = it.get("text", "")
        limit = info["commentTextMaxLength"] if kind in ("comment", "footer-comment") else info["itemTextMaxLength"]
        if len(text) > limit:
            return total, fail("E403", f"Item {n}: text longer than {limit} chars")
        if kind != "sale":
            if kind in ("discount-amount", "surcharge-amount"):
                if not info["supportsSubTotalAmountModifiers"]:
                    return total, fail("E412")
                a = Decimal(str(it.get("amount", 0)))
                total += -a if kind == "discount-amount" else a
            continue
        if it.get("taxGroup") not in TAX_GROUPS:
            return total, fail("E411", f"Item {n}")
        q = Decimal(str(it.get("quantity", 1) or 1))
        price = Decimal(str(it.get("unitPrice", 0)))
        line = (q * price).quantize(TWO, ROUND_HALF_UP)
        mv = Decimal(str(it.get("priceModifierValue", 0) or 0))
        mt = it.get("priceModifierType", "none")
        if mt == "discount-percent":
            line -= (line * mv / 100).quantize(TWO, ROUND_HALF_UP)
        elif mt == "surcharge-percent":
            line += (line * mv / 100).quantize(TWO, ROUND_HALF_UP)
        elif mt == "discount-amount":
            line -= mv
        elif mt == "surcharge-amount":
            line += mv
        total += line
    return total.quantize(TWO), None


def render(p: VirtualPrinter, doc: dict, total: Decimal, title: str) -> None:
    w = 42
    lines = ["=" * w, f"{p.info['manufacturer']} {p.info['model']} ({p.serial})".center(w),
             title.center(w), f"УНП: {doc.get('uniqueSaleNumber', '-')}", "-" * w]
    for it in doc.get("items", []):
        if it.get("type", "sale") == "sale":
            q, pr = it.get("quantity", 1), it.get("unitPrice", 0)
            lines.append(it["text"][:w])
            lines.append(f"  {q} x {pr:.2f}".ljust(w - 12) + f"{q * pr:>10.2f} {TAX_GROUPS[it['taxGroup']][0]}")
        else:
            lines.append(f"# {it.get('text', '')}"[:w])
    lines.append("-" * w)
    lines.append(f"ОБЩО".ljust(w - 12) + f"{total:>12.2f}")
    for pay in doc.get("payments", []):
        lines.append(f"{pay.get('paymentType', 'cash')}".ljust(w - 12) + f"{Decimal(str(pay['amount'])):>12.2f}")
    paid = sum(Decimal(str(x["amount"])) for x in doc.get("payments", [])) if doc.get("payments") else total
    if paid > total:
        lines.append("РЕСТО".ljust(w - 12) + f"{paid - total:>12.2f}")
    lines += [f"№ {p.receipt_no:07d}   {datetime.now():%d.%m.%Y %H:%M:%S}", "ФИСКАЛЕН БОН".center(w), "=" * w]
    print("\n".join(lines), flush=True)


def print_document(p: VirtualPrinter, doc: dict, title: str) -> dict:
    items = doc.get("items") or []
    if not any(i.get("type", "sale") == "sale" for i in items):
        return fail("E410")
    total, err = compute_total(items, p.info)
    if err:
        return err
    payments = doc.get("payments") or []
    paid = Decimal("0")
    for pay in payments:
        if pay.get("paymentType", "cash") not in p.info["supportedPaymentTypes"]:
            return fail("E406", f"Payment type {pay.get('paymentType')} not supported")
        paid += Decimal(str(pay.get("amount", 0)))
    if payments and paid < total:
        return fail("E406", f"Paid {paid} < total {total}")
    pwd = doc.get("operatorPassword", "")
    if pwd and len(pwd) > p.info["operatorPasswordMaxLength"] > 0:
        return fail("E408")
    p.receipt_no += 1
    if any(x.get("paymentType", "cash") == "cash" for x in payments) or not payments:
        p.cash += total
    render(p, doc, total, title)
    rec = {"receiptNumber": f"{p.receipt_no:07d}", "receiptDateTime": datetime.now().isoformat(timespec="seconds"),
           "receiptAmount": float(total), "fiscalMemorySerialNumber": p.info["fiscalMemorySerialNumber"]}
    p.journal.append({**rec, "uniqueSaleNumber": doc.get("uniqueSaleNumber"), "title": title})
    return rec


# ---------------------------- ErpNet.FP API ---------------------------------
@app.get("/printers")
def list_printers():
    return {pid: p.info for pid, p in PRINTERS.items()}


@app.get("/printers/{pid}")
def printer_info(pid: str):
    return get_printer(pid).info


@app.get("/printers/{pid}/status")
async def status(pid: str):
    p = get_printer(pid)
    return await run(p, lambda: {"deviceDateTime": datetime.now().isoformat(timespec="seconds")})


@app.get("/printers/{pid}/cash")
async def cash(pid: str):
    p = get_printer(pid)
    return await run(p, lambda: {"amount": float(p.cash)})


@app.post("/printers/{pid}/receipt")
async def receipt(pid: str, doc: dict = Body(...)):
    p = get_printer(pid)
    return await run(p, lambda: print_document(p, doc, "КАСОВ БОН"))


@app.post("/printers/{pid}/reversalreceipt")
async def reversal(pid: str, doc: dict = Body(...)):
    p = get_printer(pid)
    return await run(p, lambda: print_document(p, doc, f"СТОРНО ({doc.get('reason', 'operator-error')})"))


@app.post("/printers/{pid}/invoice")
async def invoice(pid: str, doc: dict = Body(...)):
    p = get_printer(pid)
    if not p.info["supportsInvoice"]:
        return fail("E413")
    return await run(p, lambda: print_document(p, doc, "ФАКТУРА"))


@app.post("/printers/{pid}/creditnote")
async def credit_note(pid: str, doc: dict = Body(...)):
    p = get_printer(pid)
    if not p.info["supportsCreditNote"]:
        return fail("E413")
    return await run(p, lambda: print_document(p, doc, "КРЕДИТНО ИЗВЕСТИЕ"))


def _transfer(p: VirtualPrinter, amount: float, sign: int) -> dict:
    if sign < 0 and Decimal(str(amount)) > p.cash:
        return fail("E403", "Not enough cash in drawer")
    p.cash += sign * Decimal(str(amount))
    print(f"[{p.serial}] {'СЛУЖЕБНО ВЪВЕДЕНИ' if sign > 0 else 'СЛУЖЕБНО ИЗВЕДЕНИ'} {amount:.2f}", flush=True)
    return {}


@app.post("/printers/{pid}/deposit")
async def deposit(pid: str, body: dict = Body(...)):
    p = get_printer(pid)
    return await run(p, lambda: _transfer(p, body["amount"], +1))


@app.post("/printers/{pid}/withdraw")
async def withdraw(pid: str, body: dict = Body(...)):
    p = get_printer(pid)
    return await run(p, lambda: _transfer(p, body["amount"], -1))


def _report(p: VirtualPrinter, kind: str) -> dict:
    total = sum(j["receiptAmount"] for j in p.journal)
    print(f"[{p.serial}] {kind}-ОТЧЕТ: {len(p.journal)} бона, оборот {total:.2f}", flush=True)
    if kind == "Z":
        p.journal.clear()
    return {}


@app.post("/printers/{pid}/xreport")
async def xreport(pid: str):
    p = get_printer(pid)
    return await run(p, lambda: _report(p, "X"))


@app.post("/printers/{pid}/zreport")
async def zreport(pid: str):
    p = get_printer(pid)
    return await run(p, lambda: _report(p, "Z"))


@app.post("/printers/{pid}/periodreport")
async def periodreport(pid: str, body: dict = Body(default={})):
    p = get_printer(pid)
    return await run(p, lambda: (print(f"[{p.serial}] ПЕРИОДИЧЕН ОТЧЕТ {body}", flush=True), {})[1])


@app.post("/printers/{pid}/duplicate")
async def duplicate(pid: str):
    p = get_printer(pid)
    if not p.journal:
        return fail("E405", "No receipt to duplicate")
    return await run(p, lambda: (print(f"[{p.serial}] ДУБЛИКАТ на бон {p.journal[-1]['receiptNumber']}", flush=True), {})[1])


@app.post("/printers/{pid}/datetime")
async def set_datetime(pid: str, body: dict = Body(default={})):
    p = get_printer(pid)
    return await run(p, lambda: {})


@app.post("/printers/{pid}/reset")
async def reset(pid: str):
    p = get_printer(pid)
    return await run(p, lambda: {})


# --------------------------- /service (конфигурация) ---------------------------
@app.get("/service/printers")
def service_printers():
    return CONFIGURED


@app.post("/service/printers/configure")
def service_configure(body: dict = Body(...)):
    pid, uri = (body.get("id") or body.get("Id") or ""), (body.get("uri") or body.get("Uri") or "")
    if not pid or not uri:
        raise HTTPException(423)
    if pid in CONFIGURED:                      # ErpNet.FP: Dictionary.Add → изключение
        raise HTTPException(500, "An item with the same key has already been added")
    CONFIGURED[pid] = {"uri": uri}
    return {}


@app.post("/service/printers/delete")
def service_delete(body: dict = Body(...)):
    pid = body.get("id") or body.get("Id") or ""
    if CONFIGURED.pop(pid, None) is None:
        raise HTTPException(423)
    return {}


@app.get("/service/detect")
async def service_detect():
    await asyncio.sleep(0.3)
    for pid in [k for k in PRINTERS if k not in AUTO_IDS]:
        PRINTERS.pop(pid)
    for pid, cfg in CONFIGURED.items():
        uri = cfg["uri"]
        scheme, rest = uri.split("://", 1)
        driver = scheme.rsplit(".", 1)[0]
        dev = NET_DEVICES.get(rest)
        if dev == "office":
            OFFICE_GARBAGE.append(driver)
            print(f"[mock] ОФИС ПРИНТЕР {rest} отпечата боклук от проба с {driver}", flush=True)
            continue
        if dev == driver and driver in DRIVERS:
            _net_counter[0] += 1
            PRINTERS[pid] = VirtualPrinter(_net_counter[0], driver, pid=pid, uri=uri)
            print(f"[mock] мрежов апарат {pid} = {uri} OK", flush=True)
    return {}


@app.get("/_sim/office_garbage")
def sim_garbage():
    return OFFICE_GARBAGE


# --------------------------- управление на симулатора -----------------------
@app.post("/_sim/{pid}/fault")
def sim_fault(pid: str, body: dict = Body(...)):
    p = get_printer(pid)
    p.fault = body.get("code")
    return {"printer": p.id, "fault": p.fault}


@app.post("/_sim/{pid}/offline")
def sim_offline(pid: str, body: dict = Body(...)):
    p = get_printer(pid)
    p.offline = bool(body.get("offline"))
    return {"printer": p.id, "offline": p.offline}


@app.get("/_sim/{pid}/journal")
def sim_journal(pid: str):
    return get_printer(pid).journal


if __name__ == "__main__":
    print("Виртуални касови апарати:")
    for p in PRINTERS.values():
        print(f"  {p.id:10} {p.info['manufacturer']:15} {p.info['model']:14} {p.info['uri']}")
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("MOCK_PORT", "8001")), log_level="warning")
