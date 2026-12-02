"""
POS бекенд (FastAPI).

  POST /api/prepare-receipt         → валидира количката, генерира УНП, връща JSON за ErpNet.FP
  WS   /ws/agent?token=..&agent_id=.. → тук се връзват фискалните агенти (agent/fiscal_agent.py)
  GET  /api/agents                  → свързани агенти и техните касови апарати
  POST /api/agents/command          → произволна команда към агент (z_report, status, ...)
  POST /api/agents/print-receipt    → prepare-receipt + печат през агента в една заявка
  GET  /                            → тестова страница (static/index.html)
  GET  /tables                      → визуални маси: светват при натиснат бутон (static/tables.html)
  WS   /ws/ui                       → събития към ERP екраните (table_button, table_ack)
  GET  /api/tables                  → активни повиквания
  POST /api/tables/{table_id}/ack   → сервитьорът е видял повикването
  GET  /api/pos/tables              → масите в „базата“ на POS (с обвързаните бутони)
  PUT  /api/pos/tables              → нов списък с маси → разпраща се към агентите

Стартиране:  uvicorn backend.main:app --reload --port 8000   (от папката pos-fiscal)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend.fiscal_core import SaleRequest, UnpGenerator, build_erpnet_receipt

ROOT = Path(__file__).resolve().parents[1]
AGENT_TOKEN = os.getenv("AGENT_TOKEN", "devtoken")
COMMAND_TIMEOUT = float(os.getenv("AGENT_COMMAND_TIMEOUT", "45"))   # ErpNet.FP чака до 29 сек
ALLOWED_ORIGINS = os.getenv(
    "CORS_ORIGINS",
    "http://localhost:8000,http://127.0.0.1:8000,http://localhost:5500,http://127.0.0.1:5500,null",
).split(",")

log = logging.getLogger("pos")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")

app = FastAPI(title="POS → ErpNet.FP")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,          # "null" = index.html отворен директно от диска (file://)
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
unp_gen = UnpGenerator(ROOT / "unp_counter.json")


# ---------------------------------------------------------------------------
# 1) Подготовка на бон
# ---------------------------------------------------------------------------
def prepare(sale: SaleRequest) -> dict:
    unp = sale.unp or unp_gen.next(sale.device_serial, sale.operator_code)
    return {"unp": unp, "total": str(sale.total), "receipt": build_erpnet_receipt(sale, unp)}


@app.post("/api/prepare-receipt")
def prepare_receipt(sale: SaleRequest):
    return prepare(sale)


# ---------------------------------------------------------------------------
# 2) WebSocket hub за фискалните агенти
# ---------------------------------------------------------------------------
class AgentConn:
    def __init__(self, ws: WebSocket, agent_id: str):
        self.ws = ws
        self.agent_id = agent_id
        self.hello: dict = {}
        self.pending: dict[str, asyncio.Future] = {}
        self.send_lock = asyncio.Lock()

    async def command(self, op: str, printer_id: Optional[str], data: Optional[dict],
                      force: bool = False) -> dict:
        cid = str(uuid.uuid4())
        fut = asyncio.get_running_loop().create_future()
        self.pending[cid] = fut
        msg = {"type": "command", "id": cid, "op": op, "printerId": printer_id, "data": data or {}}
        if force:
            msg["force"] = True
        try:
            async with self.send_lock:
                await self.ws.send_text(json.dumps(msg, ensure_ascii=False, default=str))
            return await asyncio.wait_for(fut, COMMAND_TIMEOUT)
        except asyncio.TimeoutError:
            raise HTTPException(504, {"code": "POS_AGENT_TIMEOUT",
                                      "text": "Агентът не върна резултат навреме. Бонът може да е отпечатан – "
                                              "повторете със същия УНП (агентът пази от двоен печат)."})
        finally:
            self.pending.pop(cid, None)


class AgentHub:
    def __init__(self):
        self.agents: dict[str, AgentConn] = {}

    def get(self, agent_id: Optional[str]) -> AgentConn:
        if agent_id:
            if agent_id not in self.agents:
                raise HTTPException(404, {"code": "POS_AGENT_OFFLINE", "text": f"Агент '{agent_id}' не е свързан"})
            return self.agents[agent_id]
        if len(self.agents) == 1:
            return next(iter(self.agents.values()))
        if not self.agents:
            raise HTTPException(503, {"code": "POS_NO_AGENTS", "text": "Няма свързан фискален агент"})
        raise HTTPException(400, {"code": "POS_AGENT_REQUIRED", "text": f"Подайте agent_id: {list(self.agents)}"})


hub = AgentHub()


# ---------------------------------------------------------------------------
# 3) Бутони на масите → ERP екрани
# ---------------------------------------------------------------------------
class PosDB:
    """Демо „база“ на POS: маси + обвързани бутони (в истинския POS това е таблица в БД)."""

    def __init__(self, path: Path):
        self.path = path
        if path.exists():
            self.tables = json.loads(path.read_text("utf-8"))
        else:
            self.tables = [{"id": f"t{i}", "name": str(i), "area": "Зала", "buttons": {}} for i in range(1, 9)] + \
                          [{"id": f"tr{i}", "name": f"Т{i}", "area": "Тераса", "buttons": {}} for i in range(1, 5)]
            self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps(self.tables, ensure_ascii=False, indent=2), "utf-8")

    def get(self, tid: str) -> Optional[dict]:
        return next((t for t in self.tables if t["id"] == tid), None)

    def bind(self, ev: dict) -> tuple[bool, str]:
        t = self.get(str(ev.get("tableId")))
        action, code = ev.get("action"), (ev.get("buttonId") or "").upper()
        if not t:
            return False, f"няма маса с id {ev.get('tableId')}"
        if action not in ("call", "bill", "cancel"):
            return False, f"непознато действие {action}"
        if ev.get("op") == "assign":
            for other in self.tables:                  # един бутон – едно място
                for a, c in list(other["buttons"].items()):
                    if c == code:
                        other["buttons"].pop(a)
            t["buttons"][action] = code
        elif ev.get("op") == "unassign":
            if t["buttons"].get(action) == code or not code:
                t["buttons"].pop(action, None)
        else:
            return False, f"непозната операция {ev.get('op')}"
        self.save()
        return True, ""


pos_db = PosDB(ROOT / "pos_db.json")


class TableBoard:
    """Активни повиквания по id на маса + WebSocket клиенти (екрани на сервитьорите)."""

    def __init__(self):
        self.state: dict[str, dict] = {}
        self.ui: set[WebSocket] = set()

    async def broadcast(self, msg: dict) -> None:
        data = json.dumps(msg, ensure_ascii=False)
        for ws in list(self.ui):
            try:
                await ws.send_text(data)
            except Exception:
                self.ui.discard(ws)

    async def button(self, agent_id: str, ev: dict) -> None:
        tid, action = str(ev.get("tableId") or ev.get("table")), ev.get("action")
        if action == "cancel":
            self.state.pop(tid, None)
        else:
            self.state[tid] = {"tableId": tid, "table": ev.get("table"), "action": action,
                               "actionLabel": ev.get("actionLabel"), "buttonId": ev.get("buttonId"),
                               "ts": ev.get("ts"), "agentId": agent_id}
        log.info("Маса %s: %s (бутон %s, агент %s)", ev.get("table"), ev.get("actionLabel"), ev.get("buttonId"), agent_id)
        await self.broadcast({**{k: v for k, v in ev.items() if k not in ("type", "event")},
                              "tableId": tid, "type": "table_button", "agentId": agent_id})

    async def ack(self, tid: str) -> None:
        self.state.pop(tid, None)
        await self.broadcast({"type": "table_ack", "tableId": tid})


board = TableBoard()


async def push_tables() -> None:
    """Промяна в масите/бутоните → към всички агенти и екрани."""
    msg = json.dumps({"type": "tables", "tables": pos_db.tables}, ensure_ascii=False)
    for a in list(hub.agents.values()):
        try:
            async with a.send_lock:
                await a.ws.send_text(msg)
        except Exception:
            pass
    await board.broadcast({"type": "tables", "tables": pos_db.tables})


async def on_binding(conn: "AgentConn", ev: dict) -> None:
    ok, err = pos_db.bind(ev)
    log.info("Обвързване от %s: %s маса %s / %s = %s → %s", conn.agent_id, ev.get("op"), ev.get("table"),
             ev.get("action"), ev.get("buttonId"), "OK" if ok else err)
    async with conn.send_lock:
        await conn.ws.send_text(json.dumps({"type": "event_ack", "id": ev.get("id"), "ok": ok,
                                            "error": err or None}, ensure_ascii=False))
    if ok:
        await push_tables()


@app.websocket("/ws/ui")
async def ws_ui(ws: WebSocket):
    await ws.accept()
    board.ui.add(ws)
    try:
        await ws.send_text(json.dumps({"type": "snapshot", "tables": pos_db.tables,
                                       "active": list(board.state.values())}, ensure_ascii=False))
        while True:
            await ws.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        board.ui.discard(ws)


@app.get("/api/tables")
def tables_state():
    return list(board.state.values())


@app.post("/api/tables/{table_id}/ack")
async def table_ack(table_id: str):
    await board.ack(table_id)
    return {"ok": True}


@app.get("/api/pos/tables")
def pos_tables():
    return pos_db.tables


class PosTable(BaseModel):
    id: str
    name: str
    area: str = ""


@app.put("/api/pos/tables")
async def pos_tables_replace(tables: list[PosTable]):
    old = {t["id"]: t.get("buttons", {}) for t in pos_db.tables}
    pos_db.tables = [{**t.model_dump(), "buttons": old.get(t.id, {})} for t in tables]
    pos_db.save()
    await push_tables()
    return pos_db.tables


@app.get("/tables")
def tables_page():
    return FileResponse(ROOT / "static" / "tables.html")


@app.websocket("/ws/agent")
async def ws_agent(ws: WebSocket, token: str = Query(""), agent_id: str = Query(...)):
    if not secrets.compare_digest(token, AGENT_TOKEN):
        await ws.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await ws.accept()
    old = hub.agents.get(agent_id)
    if old:                                     # същият агент се преконектва – затваряме старата връзка
        await old.ws.close(code=4000)
    conn = AgentConn(ws, agent_id)
    hub.agents[agent_id] = conn
    log.info("Агент '%s' се свърза", agent_id)
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            t = msg.get("type")
            if t == "hello":
                conn.hello = msg
                log.info("Агент '%s': ErpNet.FP=%s, апарати=%s", agent_id, msg.get("erpnetOk"),
                         [f"{p['id']} {p['manufacturer']} {p['model']}" for p in msg.get("printers", [])])
            elif t == "event" and msg.get("event") == "table_button":
                await board.button(agent_id, msg)
            elif t == "event" and msg.get("event") == "button_binding":
                await on_binding(conn, msg)
            elif t == "get_tables":
                async with conn.send_lock:
                    await ws.send_text(json.dumps({"type": "tables", "tables": pos_db.tables}, ensure_ascii=False))
            elif t == "result":
                fut = conn.pending.get(msg.get("id"))
                if fut and not fut.done():
                    fut.set_result(msg)
            # "ack" – само за лог/диагностика
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if hub.agents.get(agent_id) is conn:
            hub.agents.pop(agent_id)
        for fut in conn.pending.values():
            if not fut.done():
                fut.set_exception(HTTPException(502, {"code": "POS_AGENT_DISCONNECTED",
                                                      "text": "Агентът прекъсна по време на командата"}))
        log.info("Агент '%s' прекъсна", agent_id)


@app.get("/api/agents")
def list_agents():
    return [{"agentId": a.agent_id, "host": a.hello.get("host"), "erpnetOk": a.hello.get("erpnetOk"),
             "erpnetError": a.hello.get("erpnetError"), "printers": a.hello.get("printers", [])}
            for a in hub.agents.values()]


class AgentCommand(BaseModel):
    agent_id: Optional[str] = None
    printer_id: Optional[str] = None
    op: str
    data: dict[str, Any] = Field(default_factory=dict)
    force: bool = False


def unwrap(res: dict) -> dict:
    if not res.get("ok"):
        err = res.get("error", {})
        code = err.get("code", "")
        http = 503 if code.startswith("AGENT_ERPNET") else 409 if code == "AGENT_UNCERTAIN" else 422
        raise HTTPException(http, err)
    return res


@app.post("/api/agents/command")
async def agent_command(cmd: AgentCommand):
    res = await hub.get(cmd.agent_id).command(cmd.op, cmd.printer_id, cmd.data, cmd.force)
    return unwrap(res)


class PrintViaAgent(SaleRequest):
    agent_id: Optional[str] = None
    printer_id: Optional[str] = None
    force: bool = False


@app.post("/api/agents/print-receipt")
async def print_via_agent(req: PrintViaAgent):
    agent = hub.get(req.agent_id)
    prepared = prepare(req)
    res = await agent.command("print_receipt", req.printer_id, prepared["receipt"], req.force)
    out = unwrap(res)
    return {**prepared, "printerId": out.get("printerId"), "duplicate": out.get("duplicate", False),
            "warnings": out.get("warnings", []), "fiscal": out.get("data")}


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")
