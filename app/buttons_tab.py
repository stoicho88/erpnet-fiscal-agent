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

import uuid

from app.tablebuttons import ACTION_ORDER, ACTIONS, ButtonMap, ButtonsHub, binding_event, pos_event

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


class TableDialog(QDialog):
    """Избор на маса от списъка на POS (и по желание действие)."""

    def __init__(self, parent, title: str, bmap: ButtonMap, code: Optional[str] = None,
                 tid: str = "", action: Optional[str] = "call"):
        super().__init__(parent)
        self.setWindowTitle(title)
        f = QFormLayout(self)
        self.c_table = QComboBox()
        for t in bmap.sorted_tables():
            area = bmap.areas.get(t, "")
            free = 3 - len(bmap.tables.get(t, {}))
            label = (f"{area} · " if area else "") + bmap.name(t) + ("" if free == 0 else f"   ({free} без бутон)")
            self.c_table.addItem(label, t)
        if tid:
            self.c_table.setCurrentIndex(max(0, self.c_table.findData(tid)))
        elif self.c_table.count():                       # първата маса без пълен комплект бутони
            for i in range(self.c_table.count()):
                if len(bmap.tables.get(self.c_table.itemData(i), {})) < 3:
                    self.c_table.setCurrentIndex(i)
                    break
        self.c_action = QComboBox()
        for a in ACTION_ORDER:
            self.c_action.addItem(ACTIONS[a], a)
        if code:
            f.addRow("Бутон:", QLabel(f"<b>{code}</b>"))
        f.addRow("Маса (от POS):", self.c_table)
        if action:
            self.c_action.setCurrentIndex(ACTION_ORDER.index(action))
            f.addRow("Действие:", self.c_action)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)


class ButtonsTab(QWidget):
    """send_to_pos(event, durable) – праща към POS през агента; request_tables() – иска масите от POS."""

    def __init__(self, button_map: ButtonMap, key: str, send_to_pos: Callable[..., bool],
                 request_tables: Callable[[], None], notify: Callable[[str, str], None]):
        super().__init__()
        self.map = button_map
        self.send_to_pos = send_to_pos
        self.request_tables = request_tables
        self.notify = notify
        self.sync: dict[tuple[str, str], tuple[str, str]] = {}   # (маса, действие) → (pending/error, event id/текст)
        self.pending_ids: dict[str, tuple[str, str]] = {}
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
        self.b_wiz = QPushButton("+  Обвържи маса")
        self.b_wiz.setToolTip("Избирате маса от POS и натискате трите ѝ бутона един след друг")
        self.b_wiz.clicked.connect(self.wizard)
        b_sync = QPushButton("⟳  Масите от POS")
        b_sync.clicked.connect(self.request_tables)
        self.b_learn = QPushButton("Научи избрания бутон")
        self.b_learn.clicked.connect(self.learn_selected)
        self.b_clear = QPushButton("Изчисти")
        self.b_clear.clicked.connect(self.clear_selected)
        for b in (self.b_wiz, self.b_learn, self.b_clear, b_sync):
            tb.addWidget(b)
        tb.addStretch()
        lv.addLayout(tb)
        self.tables_note = QLabel()
        self.tables_note.setWordWrap(True)
        self.tables_note.setStyleSheet("color:#475467;")
        lv.addWidget(self.tables_note)
        self.tbl = QTableWidget(0, 7)
        self.tbl.setHorizontalHeaderLabels(["Маса", "Зона", "Сервитьор", "Сметка", "Отказ", "POS", "Последно"])
        _style(self.tbl)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.tbl.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tbl.cellDoubleClicked.connect(lambda r, c: self.learn_selected() if 2 <= c <= 4 else None)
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
        if evt["tableId"]:
            self.last_by_table[evt["tableId"]] = (evt["action"], time.time())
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

    def _need_tables(self) -> bool:
        if self.map.names:
            return True
        QMessageBox.information(self, "Маси", "Още няма маси от POS. Агентът трябва да е свързан с POS "
                                              "системата – масите се зареждат автоматично.")
        return False

    def assign_code(self, code: str) -> None:
        if not self._need_tables():
            return
        dlg = TableDialog(self, f"Обвържи бутон {code}", self.map, code)
        if dlg.exec() == QDialog.Accepted and dlg.c_table.currentData():
            self._assign(dlg.c_table.currentData(), dlg.c_action.currentData(), code)

    def _assign(self, tid: str, action: str, code: str) -> None:
        old = self.map.assign(tid, action, code)
        name = self.map.name(tid)
        if old:
            log.warning("Бутон %s е преместен от маса %s / %s към маса %s / %s",
                        code, self.map.name(old[0]), ACTIONS[old[1]], name, ACTIONS[action])
            self.sync.pop(old, None)
        else:
            log.info("Бутон %s → маса %s / %s", code, name, ACTIONS[action])
        self._send_binding(binding_event("assign", tid, name, action, code.upper(), old), (tid, action))

    def _send_binding(self, ev: dict, key: tuple[str, str]) -> None:
        ev["id"] = str(uuid.uuid4())
        self.pending_ids[ev["id"]] = key
        self.sync[key] = ("pending", ev["id"])
        if not self.send_to_pos(ev, durable=True):
            log.warning("Агентът не е свързан с POS – обвързването ще се изпрати при свързване")
        self.render_tables()

    # извиква се от главния прозорец при събития от агента
    def set_pos_tables(self, tables: list) -> None:
        self.map.set_pos_tables(tables)
        log.info("Маси от POS: %d", len(self.map.names))
        self.render_tables()

    def on_event_ack(self, ev_id: str, ok: bool, error: Optional[str]) -> None:
        key = self.pending_ids.pop(ev_id, None)
        if not key:
            return
        if ok:
            self.sync.pop(key, None)
        else:
            self.sync[key] = ("error", error or "отказано")
            log.error("POS отказа обвързването за маса %s / %s: %s", self.map.name(key[0]), ACTIONS[key[1]], error)
        self.render_tables()

    # ------------------------------------------------------------------ маси
    def render_tables(self) -> None:
        sel = self._selected()
        t = self.tbl
        t.setRowCount(0)
        for tid in self.map.sorted_tables():
            row = t.rowCount()
            t.insertRow(row)
            acts = self.map.tables.get(tid, {})
            last = self.last_by_table.get(tid)
            last_txt = f"{ACTIONS[last[0]]} {datetime.fromtimestamp(last[1]):%H:%M:%S}" if last else ""
            states = [self.sync.get((tid, a)) for a in ACTION_ORDER]
            if any(s and s[0] == "error" for s in states):
                pos_txt, pos_color = "✗ " + next(s[1] for s in states if s and s[0] == "error"), RED
            elif any(states):
                pos_txt, pos_color = "⏳ чака POS", AMBER
            else:
                pos_txt, pos_color = ("✓" if acts else ""), GREEN
            vals = [self.map.name(tid), self.map.areas.get(tid, "")] + [acts.get(a, "") for a in ACTION_ORDER] \
                + [pos_txt, last_txt]
            for c, val in enumerate(vals):
                it = QTableWidgetItem(val if (val or not 2 <= c <= 4) else "— (двоен клик) —")
                it.setData(Qt.UserRole, tid)
                if 2 <= c <= 4 and not val:
                    it.setForeground(QBrush(QColor(GREY)))
                if c == 5:
                    it.setForeground(QBrush(QColor(pos_color)))
                if c == 6 and last:
                    it.setForeground(QBrush(QColor(ACTION_COLOR[last[0]])))
                t.setItem(row, c, it)
            if sel and sel[0] == tid:
                t.setCurrentCell(row, sel[1])
        n = len(self.map.names)
        self.tables_note.setText(
            "" if n else "Няма маси от POS. Свържете агента с POS системата – масите се зареждат автоматично.")
        self.tables_note.setVisible(not n)
        self.b_wiz.setEnabled(bool(n))

    def _selected(self) -> Optional[tuple[str, int]]:
        it = self.tbl.currentItem()
        return (it.data(Qt.UserRole), self.tbl.currentColumn()) if it else None

    def wizard(self) -> None:
        if not self._need_tables():
            return
        dlg = TableDialog(self, "Обвържи маса", self.map, tid=(self._selected() or ("",))[0], action=None)
        if dlg.exec() == QDialog.Accepted and dlg.c_table.currentData():
            self._learn_start(dlg.c_table.currentData(), list(ACTION_ORDER))

    def learn_selected(self) -> None:
        sel = self._selected()
        if not sel or not 2 <= sel[1] <= 4:
            QMessageBox.information(self, "Научи бутон", "Изберете клетка в колона Сервитьор, Сметка или Отказ.")
            return
        self._learn_start(sel[0], [ACTION_ORDER[sel[1] - 2]])

    def _learn_start(self, table: str, queue: list[str]) -> None:
        self.learn = {"table": table, "queue": queue}
        self._learn_banner()

    def _learn_banner(self) -> None:
        if not self.learn or not self.learn["queue"]:
            self.learn = None
            self.banner.setVisible(False)
            return
        a = self.learn["queue"][0]
        self.banner_text.setText(f"Натиснете бутона „{ACTIONS[a].upper()}“ на маса {self.map.name(self.learn['table'])}…")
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
        if not sel or not 2 <= sel[1] <= 4:
            return
        action = ACTION_ORDER[sel[1] - 2]
        code = self.map.unassign(sel[0], action)
        if code:
            log.info("Изчистен бутон %s от маса %s / %s", code, self.map.name(sel[0]), ACTIONS[action])
            self._send_binding(binding_event("unassign", sel[0], self.map.name(sel[0]), action, code), (sel[0], action))
