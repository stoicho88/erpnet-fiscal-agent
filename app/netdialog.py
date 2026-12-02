"""Диалог „Добави мрежов касов апарат“."""
from __future__ import annotations

import ipaddress
import threading
from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QSpinBox, QVBoxLayout)

from app import netscan
from common.erpnet import DRIVERS

DRIVER_LABELS = {
    "bg.dt.x.isl": "Datecs X – FP-700X, DP-25X, DP-150X, WP-500X, FMP-350X…",
    "bg.dt.p.isl": "Datecs P – FP-650, FP-800, FP-2000, FMP-10…",
    "bg.dt.c.isl": "Datecs C – DP-05, DP-25, DP-35, DP-150, WP-50…",
    "bg.dy.isl": "Daisy – Compact, Perfect, eXpert, FX…",
    "bg.ed.isl": "Eltrade – A1, A3, B1, PRP 250F…",
    "bg.in.isl": "Incotex – 133, 181, 300S/SM, 777",
    "bg.is.icp": "ISL – ISL5011S-KL…",
    "bg.zk.zfp": "Tremol (стар) – M20, S21, FP15…",
    "bg.zk.v2.zfp": "Tremol V2 – Z/ZM/ZS/M/S-KL-V2, FP01…",
    "bg.sis.json": "SIS – MF-P1200DN, BULPRINT… (порт 5063)",
}


class _Sig(QObject):
    progress = Signal(str)
    done = Signal(bool, str)


class AddNetworkPrinterDialog(QDialog):
    def __init__(self, parent, erp_url: str, ip: str = "", port: int = 9100, note: str = ""):
        super().__init__(parent)
        self.erp_url = erp_url
        self.result_ok = False
        self.setWindowTitle("Добави мрежов касов апарат")
        self.setMinimumWidth(560)
        v = QVBoxLayout(self)

        f = QFormLayout()
        self.e_ip = QLineEdit(ip)
        self.e_ip.setPlaceholderText("192.168.1.50")
        self.s_port = QSpinBox()
        self.s_port.setRange(1, 65535)
        self.s_port.setValue(port)
        self.c_driver = QComboBox()
        self.c_driver.addItem("Автоматично – пробвай всички драйвери", "")
        for drv in DRIVERS:
            self.c_driver.addItem(DRIVER_LABELS.get(drv, drv), drv)
        self.e_id = QLineEdit()
        self.e_id.setPlaceholderText("по подразбиране net-192-168-1-50")
        f.addRow("IP адрес:", self.e_ip)
        f.addRow("Порт:", self.s_port)
        f.addRow("Марка / драйвер:", self.c_driver)
        f.addRow("ID на апарата:", self.e_id)
        v.addLayout(f)

        self.warn = QLabel()
        self.warn.setWordWrap(True)
        self.warn.setStyleSheet("padding:8px; background:#fffaeb; border:1px solid #fedf89; border-radius:6px;")
        v.addWidget(self.warn)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(140)
        self.log.setVisible(False)
        v.addWidget(self.log)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Добави")
        self.buttons.button(QDialogButtonBox.Cancel).setText("Затвори")
        self.buttons.accepted.connect(self.start)
        self.buttons.rejected.connect(self.reject)
        v.addWidget(self.buttons)

        self.note = note
        self.sig = _Sig()
        self.sig.progress.connect(self.log.appendPlainText)
        self.sig.done.connect(self.finish)
        self.e_ip.textChanged.connect(self._update_id_hint)
        self._update_id_hint()
        self.c_driver.currentIndexChanged.connect(self._update_warning)
        self.s_port.valueChanged.connect(self._update_warning)
        self._update_warning()

    def _update_id_hint(self) -> None:
        ip = self.e_ip.text().strip() or "192.168.1.50"
        self.e_id.setPlaceholderText("по подразбиране " + netscan.printer_id_for(ip, self.s_port.value()))

    def _update_warning(self) -> None:
        port = self.s_port.value()
        if port == 5063 and not self.c_driver.currentData():
            idx = self.c_driver.findData("bg.sis.json")
            self.c_driver.setCurrentIndex(idx)
        parts = []
        if self.note:
            parts.append(f"<b>{self.note}.</b>")
        if not self.c_driver.currentData():
            parts.append("„Автоматично“ пробва драйверите един по един – това отнема до минута. ")
        if port == 9100:
            parts.append("Порт 9100 се ползва и от обикновените мрежови принтери: ако на този адрес има такъв, "
                         "той може да отпечата няколко реда безсмислени символи при пробата.")
        self.warn.setText(" ".join(parts))
        self.warn.setVisible(bool(parts))

    def start(self) -> None:
        try:
            ip = str(ipaddress.ip_address(self.e_ip.text().strip()))
        except ValueError:
            self.log.setVisible(True)
            self.log.appendPlainText("Невалиден IP адрес")
            return
        port = self.s_port.value()
        driver = self.c_driver.currentData() or None
        pid = self.e_id.text().strip().lower() or None
        for w in (self.e_ip, self.s_port, self.c_driver, self.e_id):
            w.setEnabled(False)
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(False)
        self.log.setVisible(True)
        self.log.clear()

        def work():
            try:
                ok, msg, _ = netscan.add_to_erpnet(self.erp_url, ip, port, driver, pid, self.sig.progress.emit)
            except Exception as e:
                ok, msg = False, f"Грешка: {e}"
            self.sig.done.emit(ok, msg)

        threading.Thread(target=work, daemon=True).start()

    def finish(self, ok: bool, msg: str) -> None:
        self.log.appendPlainText(("✓ " if ok else "✗ ") + msg)
        self.result_ok = ok
        self.message = msg
        if ok:
            self.buttons.button(QDialogButtonBox.Cancel).setText("Готово")
        else:
            for w in (self.e_ip, self.s_port, self.c_driver, self.e_id):
                w.setEnabled(True)
            self.buttons.button(QDialogButtonBox.Ok).setEnabled(True)
