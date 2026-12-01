"""
Каталог на всички фискални устройства, поддържани от ErpNet.FP, + async HTTP клиент.

Данните са извлечени от https://github.com/erpnet/ErpNet.FP
  - ErpNet.FP.Core/Drivers/*/...Driver.cs     → DriverName, префикс на сериен номер, лимити на текст
  - ErpNet.FP.Core/Drivers/*/...Commands.cs   → поддържани видове плащане
  - README.md ("Tested on" + списък модели)   → модели по протокол
  - ErrorCodes.md                             → кодове за грешки / предупреждения

ВАЖНО: на живо агентът винаги ползва DeviceInfo от GET /printers (то е истината за
конкретния апарат). Каталогът е резервен вариант + база за симулатора.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

import httpx


# ---------------------------------------------------------------------------
# Каталог на драйверите
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DriverSpec:
    driver: str                     # протокол в ErpNet.FP (в URI: bg.dt.x.isl.com://COM3)
    manufacturer: str
    serial_prefixes: tuple[str, ...]
    models: tuple[str, ...]
    payment_types: tuple[str, ...]
    item_text_max: int              # 0 = чете се от апарата (Daisy/Incotex)
    comment_text_max: int
    operator_password_max: int
    transports: tuple[str, ...] = ("com", "tcp")
    supports_subtotal_modifiers: bool = True
    supports_invoice: bool = False
    supports_payment_terminal: bool = False
    auto_detect: bool = True
    notes: str = ""
    model_columns: dict = field(default_factory=dict)   # модел → брой колони (за comment лимит)


DRIVERS: dict[str, DriverSpec] = {d.driver: d for d in [
    DriverSpec(
        driver="bg.dt.c.isl", manufacturer="Datecs", serial_prefixes=("DT", "DA"),
        models=("DP-05", "DP-05B", "DP-05C", "DP-15", "DP-25", "DP-35", "DP-150", "WP-50"),
        payment_types=("cash", "coupons", "ext-coupons", "card", "reserved1"),
        item_text_max=22, comment_text_max=36, operator_password_max=8,
        notes="Старо поколение Datecs DP/WP (без X в името).",
    ),
    DriverSpec(
        driver="bg.dt.p.isl", manufacturer="Datecs", serial_prefixes=("DT", "DA"),
        models=("FP-650", "FP-800", "FP-2000", "FMP-10", "SK1-21F", "SK1-31F"),
        payment_types=("cash", "check", "coupons", "ext-coupons", "packaging", "internal-usage",
                       "damage", "card", "bank", "reserved1", "reserved2"),
        item_text_max=34, comment_text_max=46, operator_password_max=8,
        notes="Фискални принтери Datecs FP/FMP/SK.",
    ),
    DriverSpec(
        driver="bg.dt.x.isl", manufacturer="Datecs", serial_prefixes=("DT", "DA"),
        models=("DP-25X", "DP-150X", "WP-25X", "WP-50X", "WP-500X", "FP-700X", "FP-700XR",
                "FP-700XE", "FMP-350X", "FMP-55X"),
        payment_types=("cash", "check", "coupons", "ext-coupons", "card"),
        item_text_max=72, comment_text_max=40, operator_password_max=8,
        supports_payment_terminal=True,
        model_columns={"FP-700X": 48, "FP-700XR": 48, "FP-700XE": 48, "FMP-350X": 48, "FMP-55X": 32},
        notes="Ново поколение Datecs X. comment лимит = колони-2 (42→40, 48→46, 32→30). Поддържа ПОС терминал.",
    ),
    DriverSpec(
        driver="bg.dy.isl", manufacturer="Daisy", serial_prefixes=("DY",),
        models=("Compact S", "Compact S 01", "Compact M", "Compact M 01", "Compact M 02",
                "Perfect S 01", "Perfect M 01", "Perfect SA", "eXpert 01", "eXpert SX", "eXpert SX 01",
                "MICRO C 01", "FX 1200C", "FX 1300", "FX 21 01"),
        payment_types=("cash", "card", "check", "reserved1"),
        item_text_max=0, comment_text_max=0, operator_password_max=6,
        notes="Лимитите на текста се четат от апарата (константи P10/P11).",
    ),
    DriverSpec(
        driver="bg.ed.isl", manufacturer="Eltrade", serial_prefixes=("ED",),
        models=("A1 KL", "A3 KL", "A6 KL", "B1 KL", "B3 KL", "PRP 250F KL",
                "EPSON TM-T810F KL модел 01", "EPSON TM-T81F KL модел 03"),
        payment_types=("cash", "check", "coupons", "ext-coupons", "packaging", "internal-usage",
                       "damage", "card", "bank", "reserved1", "reserved2"),
        item_text_max=30, comment_text_max=46, operator_password_max=8,
    ),
    DriverSpec(
        driver="bg.in.isl", manufacturer="Incotex", serial_prefixes=("IN",),
        models=("133 KL-Q", "181 KL-Q", "777", "300S KL-Q", "300SM KL-Q"),
        payment_types=("cash", "card", "check", "reserved1"),
        item_text_max=0, comment_text_max=0, operator_password_max=6,
        notes="Лимитите на текста се четат от апарата.",
    ),
    DriverSpec(
        driver="bg.is.icp", manufacturer="ISL", serial_prefixes=("IS",),
        models=("ISL5011S-KL", "ISL3811", "ISL3818", "ISL5021", "ISL756"),
        payment_types=("cash", "check", "coupons", "ext-coupons", "packaging", "internal-usage",
                       "damage", "card", "bank", "reserved1", "reserved2"),
        item_text_max=40, comment_text_max=45, operator_password_max=0,
        supports_subtotal_modifiers=False,
        model_columns={"ISL5011": 47, "ISL3818": 47, "ISL5021": 64, "ISL756": 48, "ISL3811": 32},
        notes="Без парола на оператор. Няма отстъпки върху междинна сума.",
    ),
    DriverSpec(
        driver="bg.zk.zfp", manufacturer="Tremol", serial_prefixes=("ZK",),
        models=("A19Plus", "S21", "S25", "M20", "M23", "FP15", "FP24", "SB"),
        payment_types=("cash", "check", "coupons", "ext-coupons", "packaging", "internal-usage",
                       "damage", "card", "bank", "reserved1", "reserved2"),
        item_text_max=32, comment_text_max=30, operator_password_max=6,
    ),
    DriverSpec(
        driver="bg.zk.v2.zfp", manufacturer="Tremol", serial_prefixes=("ZK",),
        models=("Z-KL-V2", "ZM-KL-V2", "ZS-KL-V2", "M-KL-V2", "S-KL-V2", "FP01-KL-V2", "FP03-KL-V2",
                "FP05-KL-V2", "FP07-KL-V2", "FP15-KL-V2", "FP01", "FP21"),
        payment_types=("cash", "card", "check"),
        item_text_max=32, comment_text_max=30, operator_password_max=6,
        notes="Tremol V2 – само брой / карта / чек.",
    ),
    DriverSpec(
        driver="bg.sis.json", manufacturer="SIS Technology", serial_prefixes=(),
        models=("MF-P1200DN", "MF-TH230QR", "MF-TH250QR", "BULPRINT T2QR", "BULPRINT T3QR"),
        payment_types=("cash", "bank", "card", "check", "internal-usage", "coupons",
                       "ext-coupons", "reserved1", "packaging"),
        item_text_max=64, comment_text_max=42, operator_password_max=8,
        transports=("http",), supports_invoice=True, auto_detect=False,
        notes="Мрежов (JSON-RPC/HTTP), конфигурира се ръчно. Единствен с фактури/КИ. "
              "В comment цифри само в първите 31 знака. reserved1 = НЗОК.",
    ),
]}

TAX_GROUPS = {1: "А (0%)", 2: "Б (20%)", 3: "В (горива)", 4: "Г (9%)",
              5: "Д", 6: "Е", 7: "Ж", 8: "З"}

ERROR_CODES = {
    "E101": "Устройството не отговаря", "E102": "Слаба батерия",
    "E103": "Датата/часът не са сверени", "E107": "Невалиден отговор от устройството",
    "E108": "Устройството е заето с друга връзка", "E109": "Дублиран Task Id", "E110": "Невалиден Task Id",
    "E199": "Обща грешка на устройството",
    "E201": "Фискалната памет е пълна", "E204": "ФП е заключена само за четене",
    "E206": "КЛЕН / SD картата е пълна", "E207": "Грешна КЛЕН / SD карта",
    "E301": "Няма хартия", "E302": "Отворен капак на принтера", "E303": "Повреда в печатащия механизъм",
    "E304": "Прегряла печатаща глава", "E305": "Спиране на тока по време на печат", "E306": "Грешка в ножа",
    "E401": "Синтактична грешка", "E402": "Невалидна команда", "E403": "Стойност извън граници",
    "E404": "Командата не е позволена в този режим (напр. отворен бон)", "E405": "Недостатъчни условия",
    "E406": "Невалидно плащане", "E407": "Невалиден артикул", "E408": "Грешна парола / отказан достъп",
    "E410": "Празен документ", "E411": "Невалидна данъчна група",
    "E412": "Не се поддържа от устройството", "E413": "Не е реализирано в драйвера",
    "E501": "Неуспешно подаване към НАП", "E502": "Блокировка 24ч – липсва Z отчет",
    "E503": "Блокировка 3 дни без мобилен оператор", "E508": "Няма SIM карта",
    "E509": "Буферите към НАП са пълни",
    "E601": "Таймаут на ПОС терминала", "E603": "Плащането е отказано от клиента", "E604": "Грешен ПИН",
    "W201": "ФП е почти пълна", "W202": "КЛЕН почти пълна", "W301": "Хартията свършва",
}

# WebSocket команда → (HTTP метод, път в ErpNet.FP, има ли тяло)
OPERATIONS: dict[str, tuple[str, str, bool]] = {
    "status":           ("GET",  "/printers/{id}/status", False),
    "cash":             ("GET",  "/printers/{id}/cash", False),
    "print_receipt":    ("POST", "/printers/{id}/receipt", True),
    "reversal_receipt": ("POST", "/printers/{id}/reversalreceipt", True),
    "invoice":          ("POST", "/printers/{id}/invoice", True),
    "credit_note":      ("POST", "/printers/{id}/creditnote", True),
    "deposit":          ("POST", "/printers/{id}/deposit", True),
    "withdraw":         ("POST", "/printers/{id}/withdraw", True),
    "x_report":         ("POST", "/printers/{id}/xreport", False),
    "z_report":         ("POST", "/printers/{id}/zreport", False),
    "period_report":    ("POST", "/printers/{id}/periodreport", True),
    "duplicate":        ("POST", "/printers/{id}/duplicate", False),
    "set_datetime":     ("POST", "/printers/{id}/datetime", True),
    "reset":            ("POST", "/printers/{id}/reset", False),
}
DOCUMENT_OPS = {"print_receipt", "reversal_receipt", "invoice", "credit_note"}


def driver_for(uri: str) -> Optional[DriverSpec]:
    """'bg.dt.x.isl.com://COM3' → DriverSpec на bg.dt.x.isl"""
    scheme = uri.split("://", 1)[0]
    for name in sorted(DRIVERS, key=len, reverse=True):
        if scheme.startswith(name + ".") or scheme == name:
            return DRIVERS[name]
    return None


def describe_messages(messages: list[dict]) -> list[str]:
    out = []
    for m in messages or []:
        code = m.get("code")
        txt = m.get("text", "")
        if code and code in ERROR_CODES:
            txt = f"{ERROR_CODES[code]} ({txt})" if txt and txt != ERROR_CODES[code] else ERROR_CODES[code]
        out.append(f"[{m.get('type', '?')}{' ' + code if code else ''}] {txt}")
    return out


def is_ok(resp: dict) -> bool:
    ok = resp.get("ok", True)
    return ok is True or str(ok).lower() == "true"


# ---------------------------------------------------------------------------
# Адаптиране на документ към конкретен апарат
# ---------------------------------------------------------------------------
class AdaptError(ValueError):
    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code, self.text = code, text


def adapt_document(doc: dict, info: dict) -> tuple[dict, list[str]]:
    """Подрязва текстовете до лимитите на апарата и проверява плащанията.
    info = DeviceInfo от GET /printers/{id} (camelCase полета)."""
    warnings: list[str] = []
    doc = {**doc, "items": [dict(i) for i in doc.get("items", [])]}
    spec = driver_for(info.get("uri", ""))

    item_max = int(info.get("itemTextMaxLength") or (spec.item_text_max if spec else 0) or 0)
    comment_max = int(info.get("commentTextMaxLength") or (spec.comment_text_max if spec else 0) or 0)

    for n, it in enumerate(doc["items"], 1):
        kind = it.get("type", "sale")
        limit = comment_max if kind in ("comment", "footer-comment") else item_max
        text = it.get("text", "")
        if limit and len(text) > limit:
            it["text"] = text[:limit]
            warnings.append(f"Ред {n}: текстът е съкратен до {limit} знака ('{it['text']}')")
        if kind == "sale" and it.get("taxGroup") not in TAX_GROUPS:
            raise AdaptError("E411", f"Ред {n}: невалидна данъчна група {it.get('taxGroup')}")

    supported = info.get("supportedPaymentTypes") or (list(spec.payment_types) if spec else [])
    for p in doc.get("payments", []) or []:
        pt = p.get("paymentType", "cash")
        if supported and pt not in supported:
            raise AdaptError("E406", f"Видът плащане '{pt}' не се поддържа от "
                                     f"{info.get('manufacturer', '')} {info.get('model', '')}. "
                                     f"Позволени: {', '.join(supported)}")

    pwd = doc.get("operatorPassword")
    pmax = int(info.get("operatorPasswordMaxLength") or 0)
    if pwd and pmax and len(pwd) > pmax:
        raise AdaptError("E408", f"Паролата на оператора е по-дълга от {pmax} знака")
    if pwd and spec and spec.operator_password_max == 0:
        doc.pop("operatorPassword", None)
        warnings.append("Апаратът не ползва парола на оператор – премахната")

    has_modifier = any(i.get("type") in ("surcharge-amount", "discount-amount") for i in doc["items"])
    if has_modifier and info.get("supportsSubTotalAmountModifiers") is False:
        raise AdaptError("E412", "Апаратът не поддържа отстъпка/надбавка върху междинна сума")
    return doc, warnings


# ---------------------------------------------------------------------------
# HTTP клиент към ErpNet.FP
# ---------------------------------------------------------------------------
class ErpNetError(Exception):
    def __init__(self, code: str, text: str, details: Any = None):
        super().__init__(f"{code}: {text}")
        self.code, self.text, self.details = code, text, details

    def to_dict(self) -> dict:
        return {"code": self.code, "text": self.text, "details": self.details}


class ErpNetClient:
    def __init__(self, base_url: str = "http://localhost:8001", timeout: float = 35.0):
        # ErpNet.FP по подразбиране чака до 29 сек за отговор от апарата → 35 сек таймаут
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(base_url=self.base_url, timeout=timeout)

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        try:
            r = await self._http.request(method, path, json=body)
        except httpx.ConnectError as e:
            raise ErpNetError("AGENT_ERPNET_DOWN",
                              f"ErpNet.FP не е стартиран или не слуша на {self.base_url}", str(e))
        except httpx.TimeoutException as e:
            raise ErpNetError("AGENT_TIMEOUT",
                              "ErpNet.FP не отговори навреме – апаратът може да е изключен или зает. "
                              "НЕ повтаряйте бона, преди да проверите статуса/дубликата!", str(e))
        if r.status_code == 404:
            raise ErpNetError("AGENT_PRINTER_NOT_FOUND", f"Няма принтер/път {path} в ErpNet.FP")
        if r.status_code == 405:
            raise ErpNetError("AGENT_ERPNET_NOT_READY", "ErpNet.FP още търси принтери (auto-detect) – опитайте след малко")
        if r.status_code >= 400:
            raise ErpNetError(f"HTTP_{r.status_code}", r.text[:500])
        try:
            return r.json()
        except ValueError:
            raise ErpNetError("AGENT_BAD_RESPONSE", "Невалиден JSON от ErpNet.FP", r.text[:500])

    async def printers(self) -> dict[str, dict]:
        return await self._request("GET", "/printers")

    async def printer_info(self, printer_id: str) -> dict:
        return await self._request("GET", f"/printers/{printer_id}")

    async def call(self, op: str, printer_id: str, body: Optional[dict] = None) -> dict:
        if op not in OPERATIONS:
            raise ErpNetError("AGENT_UNKNOWN_OP", f"Непозната операция '{op}'")
        method, path, has_body = OPERATIONS[op]
        resp = await self._request(method, path.format(id=printer_id), body if has_body else None)
        if not is_ok(resp):
            errors = [m for m in resp.get("messages", []) if m.get("type") == "error"]
            first = errors[0] if errors else {}
            code = first.get("code", "E999")
            raise ErpNetError(code, ERROR_CODES.get(code, first.get("text", "Грешка от касовия апарат")),
                              describe_messages(resp.get("messages", [])))
        return resp
