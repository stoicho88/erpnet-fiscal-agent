"""
Фискален агент: работи на компютъра до касовия апарат, свързва се по WebSocket към
POS системата, приема команди и ги изпълнява през локалния ErpNet.FP.

    POS (облак/сървър)  ⇄  WebSocket  ⇄  fiscal_agent.py  →  HTTP  →  ErpNet.FP :8001  →  касов апарат

Поддържа всички апарати на ErpNet.FP (Datecs, Daisy, Eltrade, Incotex, ISL, Tremol, SIS):
текстовете се съкращават и плащанията се проверяват спрямо DeviceInfo на конкретния апарат.

Стартиране:
    python agent/fiscal_agent.py --pos ws://localhost:8000/ws/agent --token devtoken

Протокол (JSON):
  агент → POS   {"type":"hello","agentId":..,"printers":[..],"erpnetOk":true}
  POS → агент   {"type":"command","id":"<uuid>","op":"print_receipt","printerId":"dt000003","data":{...}}
  агент → POS   {"type":"ack","id":..}                       – командата е приета
  агент → POS   {"type":"result","id":..,"ok":true,"data":{...},"warnings":[..]}
                {"type":"result","id":..,"ok":false,"error":{"code":"E301","text":"Няма хартия","details":[..]}}
  op: ping, list_printers, status, cash, print_receipt, reversal_receipt, invoice, credit_note,
      deposit, withdraw, x_report, z_report, period_report, duplicate, set_datetime, reset
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from common.poshttp import HttpPosLink, PosAuthError, PosLinkClosed
from common.erpnet import (DOCUMENT_OPS, OPERATIONS, AdaptError, ErpNetClient, ErpNetError,
                           adapt_document, driver_for, describe_messages)

log = logging.getLogger("fiscal-agent")


class SaleJournal:
    """Локален дневник по УНП – пази от двойно отпечатване при повторно изпратена команда.
    status: done | uncertain (таймаут – не знаем дали е отпечатан)"""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, dict] = json.loads(path.read_text("utf-8")) if path.exists() else {}

    def get(self, unp: str) -> dict | None:
        return self.data.get(unp)

    def put(self, unp: str, entry: dict) -> None:
        self.data[unp] = {**entry, "ts": time.time()}
        # пазим последните 5000 записа
        if len(self.data) > 5000:
            for k in sorted(self.data, key=lambda k: self.data[k]["ts"])[:1000]:
                self.data.pop(k)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self.path)


class FiscalAgent:
    def __init__(self, pos_url: str, token: str, agent_id: str, erpnet_url: str,
                 default_printer: str | None, journal_path: Path,
                 on_event: Optional[Callable[[str, dict], Any]] = None):
        """on_event(kind, payload) – за GUI. kind: connecting, connected, disconnected,
        auth_failed, command, result. Извиква се от asyncio нишката на агента."""
        self.on_event = on_event
        self.pos_url = pos_url
        self.token = token
        self.agent_id = agent_id
        self.default_printer = default_printer
        self.erp = ErpNetClient(erpnet_url)
        self.journal = SaleJournal(journal_path)
        self.locks: dict[str, asyncio.Lock] = {}
        self.printers: dict[str, dict] = {}
        self.ws: ClientConnection | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.pending_events: list[dict] = []          # събития, докато няма връзка с POS
        self.event_ttl = 60.0                         # по-стари не се пращат (повикване отпреди минути е безсмислено)
        # „трайни“ събития (обвързване на бутон) – не изтичат, пазят се на диска до event_ack от POS
        self.durable_path = journal_path.with_name("pending_pos_events.json")
        self.durable: dict[str, dict] = (json.loads(self.durable_path.read_text("utf-8"))
                                         if self.durable_path.exists() else {})

    def emit(self, kind: str, **payload) -> None:
        if self.on_event:
            try:
                self.on_event(kind, payload)
            except Exception:                        # GUI грешка не трябва да спира агента
                log.exception("on_event")

    # ------------------------------------------------------------------ ErpNet
    async def refresh_printers(self) -> tuple[bool, str]:
        try:
            self.printers = await self.erp.printers()
            return True, ""
        except ErpNetError as e:
            self.printers = {}
            return False, e.text

    def printers_summary(self) -> list[dict]:
        out = []
        for pid, info in self.printers.items():
            spec = driver_for(info.get("uri", ""))
            out.append({
                "id": pid, "manufacturer": info.get("manufacturer"), "model": info.get("model"),
                "driver": spec.driver if spec else None, "serialNumber": info.get("serialNumber"),
                "paymentTypes": info.get("supportedPaymentTypes"),
                "itemTextMaxLength": info.get("itemTextMaxLength"),
                "supportsInvoice": info.get("supportsInvoice", False),
            })
        return out

    async def resolve_printer(self, requested: str | None) -> str:
        if not self.printers:
            ok, err = await self.refresh_printers()
            if not ok:
                raise ErpNetError("AGENT_ERPNET_DOWN", err)
        pid = (requested or self.default_printer or "").lower()
        if pid:
            if pid not in self.printers:
                await self.refresh_printers()        # може да е включен току-що
            if pid not in self.printers:
                raise ErpNetError("AGENT_PRINTER_NOT_FOUND",
                                  f"Принтер '{pid}' не е намерен. Налични: {', '.join(self.printers) or 'няма'}")
            return pid
        if len(self.printers) == 1:
            return next(iter(self.printers))
        if not self.printers:
            raise ErpNetError("AGENT_NO_PRINTERS", "ErpNet.FP не вижда нито един касов апарат")
        raise ErpNetError("AGENT_PRINTER_REQUIRED",
                          f"Има {len(self.printers)} апарата – подайте printerId: {', '.join(self.printers)}")

    # --------------------------------------------------------------- събития към POS
    def _save_durable(self) -> None:
        tmp = self.durable_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.durable, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self.durable_path)

    def send_event_threadsafe(self, event: dict, durable: bool = False) -> None:
        """Вика се от друга нишка (GUI / бутоните на масите).
        durable=True: събитието има "id", пази се до {"type":"event_ack","id":...} от POS."""
        event = {**event, "agentId": self.agent_id, "queuedAt": time.time()}
        if durable:
            event.setdefault("id", str(uuid.uuid4()))
            self.durable[event["id"]] = event
            self._save_durable()
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._send_event(event)))
        else:
            self.pending_events.append(event)

    async def _send_event(self, event: dict) -> None:
        if self.ws is None:
            if event.get("id") in self.durable:       # ще се изпрати от _flush_events при свързване
                return
            self.pending_events.append(event)
            self.pending_events = self.pending_events[-200:]
            return
        try:
            await self.ws.send(json.dumps({k: v for k, v in event.items() if k != "queuedAt"},
                                          ensure_ascii=False, default=str))
        except (ConnectionClosed, PosLinkClosed):
            if event.get("id") not in self.durable:
                self.pending_events.append(event)

    def request_tables_threadsafe(self) -> None:
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._request_tables()))

    async def _request_tables(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.send(json.dumps({"type": "get_tables", "agentId": self.agent_id}))
            except (ConnectionClosed, PosLinkClosed):
                pass

    async def _flush_events(self) -> None:
        # първо трайните (обвързвания), в реда, в който са направени – после POS връща актуалните маси
        for ev in sorted(self.durable.values(), key=lambda e: e.get("queuedAt", 0)):
            if self.ws is None:
                return
            try:
                await self.ws.send(json.dumps({k: v for k, v in ev.items() if k != "queuedAt"},
                                              ensure_ascii=False, default=str))
            except (ConnectionClosed, PosLinkClosed):
                return
        now = time.time()
        queued, self.pending_events = self.pending_events, []
        fresh = [e for e in queued if now - e.get("queuedAt", now) <= self.event_ttl]
        if len(fresh) < len(queued):
            log.warning("Пропуснати %d стари събития (по-стари от %d сек)", len(queued) - len(fresh), self.event_ttl)
        for e in fresh:
            await self._send_event(e)

    # --------------------------------------------------------------- commands
    async def execute(self, cmd: dict) -> dict:
        op = cmd.get("op")
        data = cmd.get("data") or {}

        if op == "ping":
            return {"ok": True, "data": {"pong": time.time()}}
        if op == "list_printers":
            ok, err = await self.refresh_printers()
            if not ok:
                raise ErpNetError("AGENT_ERPNET_DOWN", err)
            return {"ok": True, "data": self.printers_summary()}
        if op not in OPERATIONS:
            raise ErpNetError("AGENT_UNKNOWN_OP", f"Непозната операция '{op}'")

        pid = await self.resolve_printer(cmd.get("printerId"))
        warnings: list[str] = []
        unp = data.get("uniqueSaleNumber") if op in ("print_receipt", "invoice") else None

        if unp:
            prev = self.journal.get(unp)
            if prev and prev["status"] == "done":
                log.warning("УНП %s вече е отпечатан – връщам запазения резултат", unp)
                return {"ok": True, "data": prev["result"], "duplicate": True,
                        "warnings": [f"Бонът с УНП {unp} вече е отпечатан – не се печата повторно"]}
            if prev and prev["status"] == "uncertain" and not cmd.get("force"):
                raise ErpNetError("AGENT_UNCERTAIN",
                                  f"Предишният опит за УНП {unp} завърши с таймаут. Проверете касата "
                                  f"(последен бон / дубликат) и изпратете отново с \"force\": true, "
                                  f"само ако бонът НЕ е отпечатан.")

        if op in DOCUMENT_OPS:
            data, warnings = adapt_document(data, self.printers[pid])

        async with self.locks.setdefault(pid, asyncio.Lock()):    # един документ наведнъж на апарат
            try:
                result = await self.erp.call(op, pid, data)
            except ErpNetError as e:
                if unp and e.code == "AGENT_TIMEOUT":
                    self.journal.put(unp, {"status": "uncertain", "printerId": pid})
                raise

        if unp:
            self.journal.put(unp, {"status": "done", "printerId": pid, "result": result})
        info_msgs = describe_messages([m for m in result.get("messages", []) if m.get("type") == "warning"])
        return {"ok": True, "printerId": pid, "data": result, "warnings": warnings + info_msgs}

    async def handle(self, ws: ClientConnection, cmd: dict) -> None:
        cid = cmd.get("id")
        await ws.send(json.dumps({"type": "ack", "id": cid}))
        log.info("→ %s %s (id=%s)", cmd.get("op"), cmd.get("printerId") or "", cid)
        self.emit("command", op=cmd.get("op"), printerId=cmd.get("printerId"), id=cid)
        try:
            res = await self.execute(cmd)
        except (ErpNetError, AdaptError) as e:
            log.error("✗ %s: %s %s", cmd.get("op"), e.code, e.text)
            details = getattr(e, "details", None)
            res = {"ok": False, "error": {"code": e.code, "text": e.text, "details": details}}
        except Exception as e:                       # никога не убиваме агента заради една команда
            log.exception("Неочаквана грешка")
            res = {"ok": False, "error": {"code": "AGENT_INTERNAL", "text": str(e)}}
        else:
            log.info("✓ %s %s", cmd.get("op"), res.get("data", {}).get("receiptNumber", ""))
        self.emit("result", op=cmd.get("op"), id=cid, ok=res.get("ok"), error=res.get("error"),
                  data=res.get("data"))
        try:
            await ws.send(json.dumps({"type": "result", "id": cid, **res}, ensure_ascii=False, default=str))
        except (ConnectionClosed, PosLinkClosed):
            log.error("Връзката падна преди да изпратя резултат за %s – POS ще го получи "
                      "като дубликат при повторна команда със същия УНП", cid)

    # ----------------------------------------------------------- connection
    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        if self.pos_url.startswith(("http://", "https://")):
            await self._run_http()
            return
        qs = urlencode({"token": self.token, "agent_id": self.agent_id})
        url = f"{self.pos_url}{'&' if '?' in self.pos_url else '?'}{qs}"
        log.info("Свързване към %s", self.pos_url)
        self.emit("connecting", url=self.pos_url)
        # connect() като async iterator → автоматично преконектване с exponential backoff
        try:
            async for ws in connect(url, ping_interval=20, ping_timeout=20, max_size=2 ** 20,
                                    open_timeout=10):
                await self._session(ws)
        except InvalidStatus as e:
            # 5xx и мрежови грешки се повтарят автоматично; 4xx стигат дотук
            log.error("POS отказа връзката (HTTP %s) – грешен токен/адрес? Спирам.", e.response.status_code)
            self.emit("auth_failed", status=e.response.status_code)

    async def _run_http(self) -> None:
        """POS без WebSocket (Laravel на споделен хостинг): HTTP + проверка за команди на ~2 сек."""
        log.info("Свързване към %s (HTTP)", self.pos_url)
        backoff = 1.0
        while True:
            self.emit("connecting", url=self.pos_url)
            link = HttpPosLink(self.pos_url, self.token, self.agent_id)
            try:
                await self._session(link)
            except PosAuthError as e:
                log.error("POS отказа агента (%s) – проверете адреса и токена. Спирам.", e)
                self.emit("auth_failed", status=e.status)
                return
            finally:
                await link.close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    async def _session(self, ws: ClientConnection) -> None:
        self.ws = ws
        try:
            ok, err = await self.refresh_printers()
            await ws.send(json.dumps({
                "type": "hello", "agentId": self.agent_id, "host": socket.gethostname(),
                "erpnetOk": ok, "erpnetError": err or None, "printers": self.printers_summary(),
            }, ensure_ascii=False))
            log.info("Свързан. ErpNet.FP: %s, апарати: %s", "OK" if ok else err,
                     ", ".join(self.printers) or "няма")
            self.emit("connected", erpnetOk=ok, erpnetError=err, printers=self.printers_summary())
            await self._flush_events()
            await self._request_tables()
            tasks: set[asyncio.Task] = set()
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    log.warning("Невалиден JSON от POS: %.200s", raw)
                    continue
                if msg.get("type") == "tables":
                    self.emit("pos_tables", tables=msg.get("tables", []))
                    continue
                if msg.get("type") == "event_ack":
                    ev = self.durable.pop(msg.get("id"), None)
                    if ev is not None:
                        self._save_durable()
                    self.emit("event_ack", id=msg.get("id"), ok=msg.get("ok", True), error=msg.get("error"),
                              event=ev)
                    continue
                if msg.get("type") == "command":
                    t = asyncio.create_task(self.handle(ws, msg))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
        except ConnectionClosed as e:
            log.warning("Връзката с POS е прекъсната (%s) – преконектване…", e.rcvd.code if e.rcvd else "-")
        except PosLinkClosed as e:
            log.warning("Няма връзка с POS (%s) – нов опит…", e)
        finally:
            self.ws = None
            self.emit("disconnected")


def main() -> None:
    ap = argparse.ArgumentParser(description="Фискален WebSocket агент за ErpNet.FP")
    ap.add_argument("--pos", default=os.getenv("POS_WS_URL", "ws://localhost:8000/ws/agent"))
    ap.add_argument("--token", default=os.getenv("AGENT_TOKEN", "devtoken"))
    ap.add_argument("--agent-id", default=os.getenv("AGENT_ID", socket.gethostname()))
    ap.add_argument("--erpnet", default=os.getenv("ERPNET_URL", "http://localhost:8001"))
    ap.add_argument("--printer", default=os.getenv("DEFAULT_PRINTER"), help="printerId по подразбиране")
    ap.add_argument("--journal", default=os.getenv("AGENT_JOURNAL", "agent_journal.json"))
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.INFO if a.verbose else logging.WARNING)

    agent = FiscalAgent(a.pos, a.token, a.agent_id, a.erpnet, a.printer, Path(a.journal))

    async def runner():
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(agent.run())
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, task.cancel)
            except NotImplementedError:          # Windows
                pass
        try:
            await task
        except asyncio.CancelledError:
            log.info("Спиране…")
        finally:
            await agent.erp.close()

    asyncio.run(runner())


if __name__ == "__main__":
    main()
