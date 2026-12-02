"""Проверка на HTTP връзката агент ⇄ POS (протоколът на Laravel POS: /api/agent/*) с фалшив POS в паметта.
Изисква simulators/erpnet_fp_mock.py на :8001."""
import asyncio
import sys
import threading
import time
import uuid
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402
from fastapi import FastAPI, Header, HTTPException, Request  # noqa: E402

from agent.fiscal_agent import FiscalAgent  # noqa: E402

TOKEN = "t0ken"
app = FastAPI()
state = {"agents": {}, "tables": [{"id": "7", "name": "Маса 7", "area": "Зала", "buttons": {}}],
         "commands": [], "results": {}, "events": [], "version": 1}


def auth(authorization: str, agent: str):
    if authorization != f"Bearer {TOKEN}":
        raise HTTPException(401, "Грешен токен")
    return agent


@app.post("/api/agent/hello")
async def hello(req: Request, authorization: str = Header(""), x_agent_id: str = Header("")):
    state["agents"][auth(authorization, x_agent_id)] = await req.json()
    return {"ok": True, "pollSeconds": 0.3, "tablesVersion": str(state["version"])}


@app.get("/api/agent/tables")
def tables(authorization: str = Header(""), x_agent_id: str = Header("")):
    auth(authorization, x_agent_id)
    return {"tables": state["tables"], "version": str(state["version"])}


@app.get("/api/agent/commands")
def commands(authorization: str = Header(""), x_agent_id: str = Header("")):
    auth(authorization, x_agent_id)
    out, state["commands"] = state["commands"], []
    return {"commands": out, "tablesVersion": str(state["version"])}


@app.post("/api/agent/commands/{cid}/result")
async def result(cid: str, req: Request, authorization: str = Header(""), x_agent_id: str = Header("")):
    auth(authorization, x_agent_id)
    state["results"][cid] = await req.json()
    return {"ok": True}


@app.post("/api/agent/events")
async def events(req: Request, authorization: str = Header(""), x_agent_id: str = Header("")):
    auth(authorization, x_agent_id)
    acks = []
    for ev in (await req.json())["events"]:
        state["events"].append(ev)
        if ev.get("event") == "button_binding":
            t = next((t for t in state["tables"] if t["id"] == ev["tableId"]), None)
            if t is None:
                acks.append({"id": ev.get("id"), "ok": False, "error": "няма маса"})
                continue
            t["buttons"][ev["action"]] = ev["buttonId"]
            state["version"] += 1
        acks.append({"id": ev.get("id"), "ok": True, "error": None})
    return {"acks": acks, "tablesVersion": str(state["version"])}


fails = 0


def check(cond, label):
    global fails
    print(("PASS " if cond else "FAIL ") + label, flush=True)
    fails += 0 if cond else 1


def wait(pred, t=15):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8095, log_level="warning"))
threading.Thread(target=server.run, daemon=True).start()
time.sleep(1)

ev = []
tmp = Path(tempfile.mkdtemp())
agent = FiscalAgent("http://127.0.0.1:8095", TOKEN, "ci-kasa", "http://localhost:8001", None, tmp / "j.json",
                    on_event=lambda k, p: ev.append((k, p)))
threading.Thread(target=lambda: asyncio.run(agent.run()), daemon=True).start()

check(wait(lambda: any(k == "connected" for k, _ in ev)), "свързване по HTTP")
check(wait(lambda: "ci-kasa" in state["agents"] and state["agents"]["ci-kasa"]["printers"]), "hello с апаратите")
check(wait(lambda: any(k == "pos_tables" for k, _ in ev)), "масите от POS")

agent.send_event_threadsafe({"type": "event", "event": "button_binding", "op": "assign", "tableId": "7",
                             "action": "bill", "buttonId": "ABC123"}, durable=True)
check(wait(lambda: any(k == "event_ack" and p["ok"] for k, p in ev)) and not agent.durable, "обвързване + event_ack")
check(wait(lambda: any(k == "pos_tables" and p["tables"][0]["buttons"].get("bill") == "ABC123" for k, p in ev)),
      "нова версия на масите → агентът ги изтегля")

printer = next(iter(state["agents"]["ci-kasa"]["printers"]))["id"]
cid = str(uuid.uuid4())
state["commands"].append({"type": "command", "id": cid, "op": "print_receipt", "printerId": printer, "data": {
    "uniqueSaleNumber": "DT000001-0001-0000042",
    "items": [{"text": "Кафе", "quantity": 2, "unitPrice": 2.5, "taxGroup": 2}],
    "payments": [{"amount": 5, "paymentType": "cash"}]}})
check(wait(lambda: cid in state["results"]), "команда за бон → резултат")
check(state["results"].get(cid, {}).get("ok") is True and state["results"][cid]["data"].get("receiptNumber"),
      f"бонът е отпечатан: {state['results'].get(cid, {}).get('data', {}).get('receiptNumber')}")

agent.send_event_threadsafe({"type": "event", "event": "table_button", "tableId": "7", "action": "call", "buttonId": "ABC124"})
check(wait(lambda: any(e.get("event") == "table_button" for e in state["events"])), "натиснат бутон → POS")
sys.exit(fails)
