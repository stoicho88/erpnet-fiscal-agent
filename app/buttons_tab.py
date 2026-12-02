"""Раздел „Бутони на масите“: Raspberry Pi приемници, натискания на живо, обвързване с маси."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Callable, Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QInputDialog, QLabel, QMessageBox, QPushButton,
                               QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from app.tablebuttons import ACTION_ORDER, ACTIONS, ButtonMap, ButtonsHub, pos_event

log = logging.getLogger("buttons")
GREEN, RED, AMBER, BLUE, GREY = "#12b76a", "#f04438", "#f79009", "#1570ef", "#98a2b3"
ACTION_COLOR = {"call": AMBER, "bill": BLUE, "cancel": GREY}
MAX_LIVE = 300


class _Sig(QObject):
    receivers = Signal(object)
    press = Signal(object)


def _style(t: QTableWidget) -> None:
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.verticalHeader().setVisible(False)
    t.setAlternatingRowColors(True)
    hh = t.horizontalHeader()
    hh.setSectionResizeMode(QHeaderView.ResizeToContents)
    hh.setStretchLastSection(True)


class AssignDialog(QDialog):
    def __init__(self, parent, code: str, tables: list[str], table: str = "", action: str = "call"):
        super().__init__(parent)
        self.setWindowTitle(f"Обвържи бутон {code}")
        f = QFormLayout(self)
        self.c_table = QComboBox()
        self.c_table.setEditable(True)
        self.c_table.addItems(tables)
        self.c_table.setCurrentText(table)
        self.c_action = QComboBox()
        for a in ACTION_ORDER:
            self.c_action.addItem(ACTIONS[a], a)
        self.c_action.setCurrentIndex(ACTION_ORDER.index(action))
        f.addRow("Бутон:", QLabel(f"<b>{code}</b>"))
        f.addRow("Маса:", self.c_table)
        f.addRow("Действие:", self.c_action)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)


class ButtonsTab(QWidget):
    """send_to_pos(event) – праща към POS през агента; notify(title, text) – tray известие."""

    def __init__(self, button_map: ButtonMap, key: str, send_to_pos: Callable[[dict], bool],
                 notify: Callable[[str, str], None]):
        super().__init__()
        self.map = button_map
        self.send_to_pos = send_to_pos
        self.notify = notify
        self.sig = _Sig()
        self.sig.receivers.connect(self.on_receivers)
        self.sig.press.connect(self.on_press)
        self.hub = ButtonsHub(button_map, self.sig.receivers.emit, self.sig.press.emit, key)
        self.learn: Optional[dict] = None          # {"table": "12", "queue": ["call","bill","cancel"]}
        self.last_by_table: dict[str, tuple[str, float]] = {}
        self._build()
        self.render_tables()
        self.on_receivers([])

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        v = QVBoxLayout(self)

        g_rcv = QGroupBox("Приемници (Raspberry Pi)")
        gv = QVBoxLayout(g_rcv)
        bar = QHBoxLayout()
        b_find = QPushButton("🔍  Търси приемници")
        b_find.clicked.connect(self.hub.rediscover)
        b_manual = QPushButton("Добави по IP…")
        b_manual.clicked.connect(self.add_manual)
        self.rcv_status = QLabel()
        self.rcv_status.setStyleSheet("color:#667085;")
        bar.addWidget(b_find)
        bar.addWidget(b_manual)
        bar.addStretch()
        bar.addWidget(self.rcv_status)
        gv.addLayout(bar)
        self.rcv_table = QTableWidget(0, 6)
        self.rcv_table.setHorizontalHeaderLabels(["Име", "ID", "Адрес", "Състояние", "Натискания", "Последно"])
        _style(self.rcv_table)
        self.rcv_table.setMaximumHeight(110)
        gv.addWidget(self.rcv_table)
        v.addWidget(g_rcv)

        self.banner = QWidget()
        bl = QHBoxLayout(self.banner)
        bl.setContentsMargins(10, 8, 10, 8)
        self.banner.setObjectName("learnBanner")
        self.banner.setAttribute(Qt.WA_StyledBackground, True)
        self.banner.setStyleSheet("#learnBanner { background:#fffaeb; border:1px solid #fedf89; border-radius:6px; }")
        self.banner_text = QLabel()
        f = self.banner_text.font()
        f.setPointSize(f.pointSize() + 3)
        f.setBold(True)
        self.banner_text.setFont(f)
        b_skip = QPushButton("Пропусни")
        b_skip.clicked.connect(self.learn_skip)
        b_stop = QPushButton("Откажи")
        b_stop.clicked.connect(self.learn_stop)
        bl.addWidget(self.banner_text, 1)
        bl.addWidget(b_skip)
        bl.addWidget(b_stop)
        self.banner.setVisible(False)
        v.addWidget(self.banner)

        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        tb = QHBoxLayout()
        b_wiz = QPushButton("+  Добави маса")
        b_wiz.setToolTip("Въвеждате номер на масата и натискате трите ѝ бутона един след друг")
        b_wiz.clicked.connect(self.wizard)
        self.b_learn = QPushButton("Научи избрания бутон")
        self.b_learn.clicked.connect(self.learn_selected)
        self.b_clear = QPushButton("Изчисти")
        self.b_clear.clicked.connect(self.clear_selected)
        b_ren = QPushButton("Преименувай")
        b_ren.clicked.connect(self.rename_table)
        b_del = QPushButton("Изтрий маса")
        b_del.clicked.connect(self.delete_table)
        for b in (b_wiz, self.b_learn, self.b_clear, b_ren, b_del):
            tb.addWidget(b)
        tb.addStretch()
        lv.addLayout(tb)
        self.tbl = QTableWidget(0, 5)
        self.tbl.setHorizontalHeaderLabels(["Маса", "Сервитьор", "Сметка", "Отказ", "Последно"])
        _style(self.tbl)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.tbl.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tbl.cellDoubleClicked.connect(lambda r, c: self.learn_selected() if 1 <= c <= 3 else None)
        lv.addWidget(self.tbl)
        split.addWidget(left)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rh = QHBoxLayout()
        rh.addWidget(QLabel("<b>Натискания на живо</b>"))
        rh.addStretch()
        b_cl = QPushButton("Изчисти")
        b_cl.clicked.connect(lambda: self.live.setRowCount(0))
        rh.addWidget(b_cl)
        rv.addLayout(rh)
        self.live = QTableWidget(0, 5)
        self.live.setHorizontalHeaderLabels(["Час", "Бутон", "Маса", "Действие", ""])
        _style(self.live)
        rv.addWidget(self.live)
        split.addWidget(right)
        split.setSizes([560, 440])
        v.addWidget(split, 1)

    # ------------------------------------------------------------------ приемници
    def start(self) -> None:
        self.hub.start()

    def stop(self) -> None:
        self.hub.stop()

    def add_manual(self) -> None:
        text, ok = QInputDialog.getText(self, "Приемник по IP", "IP адрес (и порт, ако не е 8770):",
                                        text="192.168.1.")
        if ok and text.strip():
            host, _, port = text.strip().partition(":")
            self.hub.add_manual(host, int(port or 8770))
            log.info("Търся приемник на %s", text.strip())

    def on_receivers(self, receivers: list) -> None:
        t = self.rcv_table
        t.setRowCount(0)
        for r in sorted(receivers, key=lambda x: x["name"]):
            row = t.rowCount()
            t.insertRow(row)
            state, color = ("● свързан", GREEN) if r["connected"] else (f"● няма връзка {r['error'][:60]}", RED)
            last = datetime.fromtimestamp(r["last_press"]).strftime("%H:%M:%S") if r["last_press"] else "—"
            for c, val in enumerate([r["name"], r["id"], f"{r['ip']}:{r['ws_port']}", state, str(r["presses"]), last]):
                it = QTableWidgetItem(val)
                if c == 3:
                    it.setForeground(QBrush(QColor(color)))
                t.setItem(row, c, it)
        on = sum(1 for r in receivers if r["connected"])
        self.rcv_status.setText(f"{on} от {len(receivers)} свързани" if receivers
                                else "Търся приемници в мрежата (UDP 47800)…")

    # ------------------------------------------------------------------ натискания
    def on_press(self, evt: dict) -> None:
        if self.learn:
            self._learn_got(evt["code"])
            return
        self._add_live(evt)
        if evt["table"]:
            self.last_by_table[evt["table"]] = (evt["action"], time.time())
            self.render_tables()
            sent = self.send_to_pos(pos_event(evt))
            log.info("Маса %s → %s (%s)%s", evt["table"], evt["actionLabel"], evt["code"],
                     "" if sent else " – НЕ е изпратено: агентът не е свързан с POS")
        else:
            log.info("Непознат бутон %s от %s", evt["code"], evt["receiverName"])

    def _add_live(self, evt: dict) -> None:
        t = self.live
        t.insertRow(0)
        vals = [datetime.fromtimestamp(evt["ts"]).strftime("%H:%M:%S"), evt["code"],
                evt["table"] or "— непознат —", evt["actionLabel"] or ""]
        for c, val in enumerate(vals):
            it = QTableWidgetItem(val)
            if c == 3 and evt["action"]:
                it.setForeground(QBrush(QColor(ACTION_COLOR[evt["action"]])))
                it.setFont(QFont(it.font().family(), weight=QFont.DemiBold))
            if c == 2 and not evt["table"]:
                it.setForeground(QBrush(QColor(AMBER)))
            t.setItem(0, c, it)
        if not evt["table"]:
            b = QPushButton("Обвържи…")
            b.clicked.connect(lambda _=False, code=evt["code"]: self.assign_code(code))
            t.setCellWidget(0, 4, b)
        while t.rowCount() > MAX_LIVE:
            t.removeRow(t.rowCount() - 1)

    def assign_code(self, code: str, table: str = "", action: str = "call") -> None:
        dlg = AssignDialog(self, code, self.map.sorted_tables(), table, action)
        if dlg.exec() != QDialog.Accepted:
            return
        table = dlg.c_table.currentText().strip()
        if not table:
            return
        self._assign(table, dlg.c_action.currentData(), code)

    def _assign(self, table: str, action: str, code: str) -> None:
        old = self.map.assign(table, action, code)
        if old:
            log.warning("Бутон %s е преместен от маса %s / %s към маса %s / %s",
                        code, old[0], ACTIONS[old[1]], table, ACTIONS[action])
        else:
            log.info("Бутон %s → маса %s / %s", code, table, ACTIONS[action])
        self.render_tables()

    # ------------------------------------------------------------------ маси
    def render_tables(self) -> None:
        sel = self._selected()
        t = self.tbl
        t.setRowCount(0)
        for table in self.map.sorted_tables():
            row = t.rowCount()
            t.insertRow(row)
            acts = self.map.tables[table]
            last = self.last_by_table.get(table)
            last_txt = f"{ACTIONS[last[0]]} {datetime.fromtimestamp(last[1]):%H:%M:%S}" if last else ""
            vals = [table] + [acts.get(a, "") for a in ACTION_ORDER] + [last_txt]
            for c, val in enumerate(vals):
                it = QTableWidgetItem(val if (val or c in (0, 4)) else "— (двоен клик) —")
                it.setData(Qt.UserRole, table)
                if 1 <= c <= 3 and not val:
                    it.setForeground(QBrush(QColor(GREY)))
                if c == 4 and last:
                    it.setForeground(QBrush(QColor(ACTION_COLOR[last[0]])))
                t.setItem(row, c, it)
            if sel and sel[0] == table:
                t.setCurrentCell(row, sel[1])

    def _selected(self) -> Optional[tuple[str, int]]:
        it = self.tbl.currentItem()
        return (it.data(Qt.UserRole), self.tbl.currentColumn()) if it else None

    def wizard(self) -> None:
        nxt = 1
        while str(nxt) in self.map.tables:
            nxt += 1
        name, ok = QInputDialog.getText(self, "Нова маса", "Номер / име на масата:", text=str(nxt))
        name = name.strip()
        if not ok or not name:
            return
        self.map.add_table(name)
        self.render_tables()
        self._learn_start(name, list(ACTION_ORDER))

    def learn_selected(self) -> None:
        sel = self._selected()
        if not sel or not 1 <= sel[1] <= 3:
            QMessageBox.information(self, "Научи бутон", "Изберете клетка в колона Сервитьор, Сметка или Отказ.")
            return
        self._learn_start(sel[0], [ACTION_ORDER[sel[1] - 1]])

    def _learn_start(self, table: str, queue: list[str]) -> None:
        self.learn = {"table": table, "queue": queue}
        self._learn_banner()

    def _learn_banner(self) -> None:
        if not self.learn or not self.learn["queue"]:
            self.learn = None
            self.banner.setVisible(False)
            return
        a = self.learn["queue"][0]
        self.banner_text.setText(f"Натиснете бутона „{ACTIONS[a].upper()}“ на маса {self.learn['table']}…")
        self.banner.setVisible(True)

    def _learn_got(self, code: str) -> None:
        a = self.learn["queue"].pop(0)
        self._assign(self.learn["table"], a, code)
        self._learn_banner()

    def learn_skip(self) -> None:
        if self.learn:
            self.learn["queue"].pop(0)
            self._learn_banner()

    def learn_stop(self) -> None:
        self.learn = None
        self.banner.setVisible(False)

    def clear_selected(self) -> None:
        sel = self._selected()
        if sel and 1 <= sel[1] <= 3:
            self.map.unassign(sel[0], ACTION_ORDER[sel[1] - 1])
            self.render_tables()

    def rename_table(self) -> None:
        sel = self._selected()
        if not sel:
            return
        new, ok = QInputDialog.getText(self, "Преименувай маса", "Ново име:", text=sel[0])
        if ok and new.strip() and new.strip() != sel[0]:
            try:
                self.map.rename_table(sel[0], new.strip())
            except ValueError as e:
                QMessageBox.warning(self, "Преименувай", str(e))
            self.render_tables()

    def delete_table(self) -> None:
        sel = self._selected()
        if sel and QMessageBox.question(self, "Изтрий маса", f"Да се изтрие ли маса {sel[0]} и бутоните ѝ?") \
                == QMessageBox.Yes:
            self.map.remove_table(sel[0])
            self.render_tables()
