"""
Обща логика: Pydantic модели, генератор на УНП и билдър на JSON за ErpNet.FP.
Използва се от main.py (POS бекенд) и от simulators/pos_simulator.py.
"""
from __future__ import annotations

import json
import re
import threading
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

TWO = Decimal("0.01")
THREE = Decimal("0.001")

# УНП по Наредба Н-18: 8 знака (ИН на ФУ: 2 латински букви + 6 цифри)
# - 4 знака (код на оператор: латински букви/цифри) - 7 цифри (пореден номер)
UNP_RE = re.compile(r"^[A-Z]{2}\d{6}-[A-Z0-9]{4}-\d{7}$")
DEVICE_SN_RE = re.compile(r"^[A-Z]{2}\d{6}$")
OPERATOR_CODE_RE = re.compile(r"^[A-Z0-9]{4}$")


def money(v: Decimal) -> Decimal:
    return v.quantize(TWO, rounding=ROUND_HALF_UP)


class PaymentMethod(str, Enum):
    """Всички видове плащане от ErpNet.FP (Core/Payment.cs). Кои от тях работят
    зависи от драйвера – виж common/erpnet.py → DRIVERS[...].payment_types."""
    cash = "cash"
    card = "card"
    check = "check"
    coupons = "coupons"
    ext_coupons = "ext-coupons"
    packaging = "packaging"
    internal_usage = "internal-usage"
    damage = "damage"
    bank = "bank"
    reserved1 = "reserved1"   # при SIS = НЗОК
    reserved2 = "reserved2"


class CartItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)  # агентът съкращава по лимита на апарата
    quantity: Decimal = Field(..., gt=0, le=Decimal("99999"))
    unit_price: Decimal = Field(..., ge=0, le=Decimal("9999999"))
    # Данъчни групи: 1=А (0%), 2=Б (20%), 3=В (горива), 4=Г (9%) ...
    vat_group: int = Field(2, ge=1, le=8)
    discount_percent: Optional[Decimal] = Field(None, gt=0, le=100)

    @field_validator("name")
    @classmethod
    def clean_name(cls, v: str) -> str:
        v = " ".join(v.split())          # без нови редове / табулации
        if not v:
            raise ValueError("Празно име на артикул")
        return v

    @field_validator("quantity")
    @classmethod
    def q3(cls, v: Decimal) -> Decimal:
        if v != v.quantize(THREE):
            raise ValueError("Количеството може да има най-много 3 знака след десетичната точка")
        return v

    @field_validator("unit_price")
    @classmethod
    def p2(cls, v: Decimal) -> Decimal:
        if v != v.quantize(TWO):
            raise ValueError("Цената може да има най-много 2 знака след десетичната точка")
        return v

    @property
    def line_total(self) -> Decimal:
        total = money(self.quantity * self.unit_price)
        if self.discount_percent:
            total = money(total - money(total * self.discount_percent / 100))
        return total


class SaleRequest(BaseModel):
    items: list[CartItem] = Field(..., min_length=1, max_length=200)
    payment_method: PaymentMethod = PaymentMethod.cash
    # При плащане в брой: дадена сума (касата сама изчислява ресто)
    cash_given: Optional[Decimal] = Field(None, gt=0)
    # Ако POS-ът вече има УНП (напр. при повторен опит) – подава го и не се генерира нов
    unp: Optional[str] = None
    operator_code: str = Field("0001")
    device_serial: str = Field("DT000000", description="ИН на фискалното устройство, 2 букви + 6 цифри")
    operator: Optional[str] = None            # номер на оператор в касата
    operator_password: Optional[str] = None
    footer: Optional[str] = Field(None, max_length=40)

    @field_validator("unp")
    @classmethod
    def check_unp(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            v = v.strip().upper()
            if not UNP_RE.match(v):
                raise ValueError("Невалиден УНП, очакван формат XXXXXXXX-YYYY-ZZZZZZZ (напр. DT279013-0001-0000001)")
        return v

    @field_validator("device_serial")
    @classmethod
    def check_sn(cls, v: str) -> str:
        v = v.strip().upper()
        if not DEVICE_SN_RE.match(v):
            raise ValueError("ИН на ФУ трябва да е 2 латински букви + 6 цифри (напр. DT279013)")
        return v

    @field_validator("operator_code")
    @classmethod
    def check_op(cls, v: str) -> str:
        v = v.strip().upper()
        if not OPERATOR_CODE_RE.match(v):
            raise ValueError("Кодът на оператор трябва да е точно 4 латински букви/цифри")
        return v

    @property
    def total(self) -> Decimal:
        return money(sum((i.line_total for i in self.items), Decimal("0")))

    @model_validator(mode="after")
    def check_payment(self) -> "SaleRequest":
        if self.total <= 0:
            raise ValueError("Сумата на бона трябва да е по-голяма от 0")
        if self.cash_given is not None:
            if self.payment_method != PaymentMethod.cash:
                raise ValueError("cash_given се използва само при плащане в брой")
            if money(self.cash_given) < self.total:
                raise ValueError(f"Дадената сума {self.cash_given} е по-малка от дължимата {self.total}")
        return self


class UnpGenerator:
    """Пореден номер на продажба, пазен във файл (отделен брояч за всяко ФУ + оператор)."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def next(self, device_serial: str, operator_code: str) -> str:
        key = f"{device_serial}-{operator_code}"
        with self._lock:
            data = {}
            if self.path.exists():
                data = json.loads(self.path.read_text("utf-8") or "{}")
            seq = int(data.get(key, 0)) + 1
            if seq > 9_999_999:
                raise RuntimeError("Изчерпан брояч на УНП за това ФУ/оператор")
            data[key] = seq
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), "utf-8")
            tmp.replace(self.path)        # атомарен запис
        return f"{key}-{seq:07d}"


def build_erpnet_receipt(sale: SaleRequest, unp: str) -> dict:
    """Връща тялото за POST /printers/{id}/receipt на ErpNet.FP."""
    items: list[dict] = []
    for it in sale.items:
        row = {
            "text": it.name,
            "quantity": float(it.quantity),
            "unitPrice": float(it.unit_price),
            "taxGroup": it.vat_group,
        }
        if it.discount_percent:
            row["priceModifierValue"] = float(it.discount_percent)
            row["priceModifierType"] = "discount-percent"
        items.append(row)

    if sale.footer:
        items.append({"type": "footer-comment", "text": sale.footer})

    amount = sale.total
    if sale.payment_method == PaymentMethod.cash and sale.cash_given:
        amount = money(sale.cash_given)   # касата отпечатва рестото

    receipt: dict = {
        "uniqueSaleNumber": unp,
        "items": items,
        "payments": [{"amount": float(amount), "paymentType": sale.payment_method.value}],
    }
    if sale.operator:
        receipt["operator"] = sale.operator
    if sale.operator_password:
        receipt["operatorPassword"] = sale.operator_password
    return receipt
