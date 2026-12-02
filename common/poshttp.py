"""HTTP връзка с POS (за POS без WebSocket сървър, напр. Laravel на споделен хостинг).

Изглежда като websockets връзка: send(текст) и `async for msg in link`, така че агентът ползва
една и съща логика и за двата вида връзка.

  агент → POS                                   POS → агент
  hello       → POST /api/agent/hello           (tablesVersion)
  get_tables  → GET  /api/agent/tables          → {"type":"tables",...}
  event       → POST /api/agent/events          → {"type":"event_ack",...} за всяко
  result      → POST /api/agent/commands/{id}/result
  (на ~2 сек) → GET  /api/agent/commands        → {"type":"command",...}; нова версия на масите → tables

Автентикация: Authorization: Bearer <токен> + X-Agent-Id.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

import httpx

log = logging.getLogger("pos-http")


class PosLinkClosed(Exception):
    """Връзката с POS е прекъсната → агентът се свързва наново."""


class PosAuthError(Exception):
    """POS отказа токена (401/403) → агентът спира, докато не се смени настройката."""

    def __init__(self, status: int, text: str):
        super().__init__(f"HTTP {status}: {text}")
        self.status = status


class HttpPosLink:
    def __init__(self, base_url: str, token: str, agent_id: str, poll_seconds: float = 2.0, max_failures: int = 3):
        self.base_url = base_url.rstrip("/")
        self.poll_seconds = poll_seconds
        self.max_failures = max_failures
        self.http = httpx.AsyncClient(base_url=self.base_url, timeout=15.0, headers={
            "Authorization": f"Bearer {token}", "X-Agent-Id": agent_id, "Accept": "application/json"})
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.tables_version: Optional[str] = None
        self.closed = False
        self._poller: Optional[asyncio.Task] = None

    # ------------------------------------------------------------- HTTP
    async def _request(self, method: str, path: str, body: Any = None) -> dict:
        try:
            r = await self.http.request(method, "/api/agent" + path, json=body)
        except httpx.HTTPError as e:
            raise PosLinkClosed(f"{type(e).__name__}: {e}") from e
        if r.status_code in (401, 403):
            raise PosAuthError(r.status_code, _message(r))
        if r.status_code == 503 and "POS_AGENT_TOKEN" in r.text:
            raise PosAuthError(r.status_code, _message(r))
        if r.status_code >= 500 or r.status_code == 429:
            raise PosLinkClosed(f"HTTP {r.status_code}: {_message(r)}")
        if r.status_code >= 400:
            log.error("POS отказа %s %s: HTTP %s %s", method, path, r.status_code, _message(r))
            return {"_error": r.status_code, "message": _message(r)}
        try:
            return r.json()
        except ValueError as e:
            raise PosLinkClosed(f"Невалиден отговор от POS: {r.text[:200]}") from e

    # ------------------------------------------------------------- websockets-подобен интерфейс
    async def send(self, text: str) -> None:
        if self.closed:
            raise PosLinkClosed("closed")
        msg = json.loads(text)
        kind = msg.get("type")
        if kind == "hello":
            res = await self._request("POST", "/hello", {k: v for k, v in msg.items() if k != "type"})
            if res.get("_error"):
                raise PosLinkClosed(f"POS отказа hello: {res.get('message')}")
            self.poll_seconds = float(res.get("pollSeconds", self.poll_seconds))
            self.tables_version = res.get("tablesVersion")
            if self._poller is None:
                self._poller = asyncio.ensure_future(self._poll())
        elif kind == "get_tables":
            await self._fetch_tables()
        elif kind == "event":
            res = await self._request("POST", "/events", {"events": [msg]})
            for ack in res.get("acks", []):
                await self.incoming.put({"type": "event_ack", **ack})
            if res.get("_error"):                       # валидационна грешка за цялата заявка
                await self.incoming.put({"type": "event_ack", "id": msg.get("id"), "ok": False,
                                         "error": res.get("message")})
            await self._check_tables(res.get("tablesVersion"))
        elif kind == "result":
            cid = msg.get("id")
            body = {k: msg.get(k) for k in ("ok", "data", "error", "warnings", "duplicate") if k in msg}
            if isinstance(body.get("data"), list):          # list_printers → POS очаква обект
                body["data"] = {"items": body["data"]}
            await self._request("POST", f"/commands/{cid}/result", body)
        # "ack" и всичко друго: няма нужда по HTTP

    def __aiter__(self):
        return self

    async def __anext__(self) -> dict:
        msg = await self.incoming.get()
        if isinstance(msg, BaseException):
            raise msg
        return json.dumps(msg, ensure_ascii=False)

    async def close(self) -> None:
        self.closed = True
        if self._poller:
            self._poller.cancel()
        await self.http.aclose()

    # ------------------------------------------------------------- вътрешни
    async def _fetch_tables(self) -> None:
        res = await self._request("GET", "/tables")
        if "tables" in res:
            self.tables_version = res.get("version")
            await self.incoming.put({"type": "tables", "tables": res["tables"]})

    async def _check_tables(self, version: Optional[str]) -> None:
        if version and self.tables_version and version != self.tables_version:
            await self._fetch_tables()

    async def _poll(self) -> None:
        failures = 0
        while not self.closed:
            try:
                res = await self._request("GET", "/commands")
                failures = 0
                for cmd in res.get("commands", []):
                    await self.incoming.put(cmd)
                await self._check_tables(res.get("tablesVersion"))
            except PosAuthError as e:
                await self.incoming.put(e)
                return
            except PosLinkClosed as e:
                failures += 1
                log.warning("POS не отговаря (%d/%d): %s", failures, self.max_failures, e)
                if failures >= self.max_failures:
                    await self.incoming.put(e)
                    return
            except asyncio.CancelledError:
                return
            except Exception as e:                          # не спираме проверката заради една грешка
                log.exception("Грешка при проверка за команди")
                failures += 1
            await asyncio.sleep(self.poll_seconds)


def _message(r: httpx.Response) -> str:
    try:
        d = r.json()
        return str(d.get("message") or d)[:300]
    except ValueError:
        return r.text[:300]
