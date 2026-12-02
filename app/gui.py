"""Desktop приложение (PySide6): настройки, списък с открити касови апарати, журнал, tray икона."""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import httpx
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QDesktopServices, QFont, QIcon, QPainter, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QFormLayout, QFrame,
                               QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu,
                               QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QSystemTrayIcon, QTableWidget,
                               QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

from agent.fiscal_agent import FiscalAgent
from app import __version__, autostart, netscan, ports
from app.buttons_tab import ButtonsTab
from app.netdialog import AddNetworkPrinterDialog
from app.tablebuttons import ButtonMap
from app.config import APP_NAME, APP_TITLE, AppConfig, data_dir, log_dir
from common.erpnet import DRIVERS, ERROR_CODES, ErpNetClient, ErpNetError, driver_for, is_ok

log = logging.getLogger("app")

GREEN, RED, AMBER, GREY = "#12b76a", "#f04438", "#f79009", "#98a2b3"
PAYMENT_BG = {"cash": "В брой", "card": "Карта", "check": "Чек", "coupons": "Ваучер", "ext-coupons": "Външ. ваучер",
              "packaging": "Амбалаж", "internal-usage": "Вътр. обсл.", "damage": "Повреди", "bank": "Банка",
              "reserved1": "Резерв 1", "reserved2": "Резерв 2"}


def resource(rel: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return base / rel


# ---------------------------------------------------------------------------
# Мост между нишките (Qt сигналите са thread-safe → обработват се в GUI нишката)
# ---------------------------------------------------------------------------
class Bridge(QObject):
    agent_event = Signal(str, dict)
    log_line = Signal(str, int)
    devices_loaded = Signal(dict, dict, str)        # infos, statuses, error
    ports_loaded = Signal(object, object)           # list[ComPort], list[ProblemDevice]
    scan_progress = Signal(int, int)
    scan_done = Signal(object, str)                 # list[Found], грешка
    remove_done = Signal(bool, str)
    op_done = Signal(str, bool, str)                # заглавие, ok, текст


class QtLogHandler(logging.Handler):
    def __init__(self, bridge: Bridge):
        super().__init__()
        self.bridge = bridge
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.bridge.log_line.emit(self.format(record), record.levelno)
        except RuntimeError:          # прозорецът вече е затворен
            pass


class AgentRunner:
    """Пуска FiscalAgent в отделна нишка със собствен asyncio loop."""

    def __init__(self, bridge: Bridge):
        self.bridge = bridge
        self.thread: Optional[threading.Thread] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.task: Optional[asyncio.Task] = None
        self.agent: Optional[FiscalAgent] = None

    def send_event(self, event: dict, durable: bool = False) -> bool:
        """Праща събитие към POS. True = агентът е свързан (изпратено веднага).
        durable: ако агентът е спрян – записваме във файла с чакащи, агентът го праща при старт."""
        agent = self.agent
        if self.running and agent:
            agent.send_event_threadsafe(event, durable=durable)
            return agent.ws is not None
        if durable:
            import json as _json
            import uuid as _uuid
            path = data_dir() / "pending_pos_events.json"
            pending = _json.loads(path.read_text("utf-8")) if path.exists() else {}
            ev = {**event, "queuedAt": __import__("time").time()}
            ev.setdefault("id", str(_uuid.uuid4()))
            pending[ev["id"]] = ev
            path.write_text(_json.dumps(pending, ensure_ascii=False, indent=1), "utf-8")
        return False

    def request_tables(self) -> None:
        if self.running and self.agent:
            self.agent.request_tables_threadsafe()

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self, cfg: AppConfig) -> None:
        if self.running:
            return

        def target():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            agent = FiscalAgent(cfg.pos_url, cfg.token, cfg.agent_id, cfg.erpnet_url,
                                cfg.default_printer or None, data_dir() / "agent_journal.json",
                                on_event=lambda k, p: self.bridge.agent_event.emit(k, p))
            self.agent = agent

            async def main():
                self.task = asyncio.current_task()
                try:
                    await agent.run()
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("Агентът спря с грешка")
                finally:
                    await agent.erp.close()
            try:
                self.loop.run_until_complete(main())
                # довършваме висящите задачи (websocket keepalive и т.н.) преди затваряне
                pending = [t for t in asyncio.all_tasks(self.loop) if not t.done()]
                for t in pending:
                    t.cancel()
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                self.loop.close()
                self.bridge.agent_event.emit("stopped", {})

        self.thread = threading.Thread(target=target, name="fiscal-agent", daemon=True)
        self.thread.start()

    def stop(self, wait: float = 5.0) -> None:
        if self.running and self.loop and self.task:
            self.loop.call_soon_threadsafe(self.task.cancel)
            self.thread.join(wait)


def erpnet_service_hint() -> str:
    """На Windows проверява Windows услугата на ErpNet.FP (ErpNetFPServer)."""
    if sys.platform != "win32":
        return ""
    import subprocess
    try:
        out = subprocess.run(["sc", "query", "ErpNetFPServer"], capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        return ""
    if "1060" in out:           # ERROR_SERVICE_DOES_NOT_EXIST
        return " – ErpNet.FP не е инсталиран"
    if "STOPPED" in out:
        return " – услугата ErpNetFPServer е спряна (services.msc → Start)"
    return ""


# ---------------------------------------------------------------------------
# Икони
# ---------------------------------------------------------------------------
def status_icon(base: QIcon, color: str) -> QIcon:
    pm = base.pixmap(64, 64)
    if pm.isNull():
        pm = QPixmap(64, 64)
        pm.fill(QColor("#1849a9"))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(color))
    p.setPen(QColor("white"))
    p.drawEllipse(38, 38, 24, 24)
    p.end()
    return QIcon(pm)


class Chip(QLabel):
    def set(self, title: str, text: str, color: str) -> None:
        self.setText(f'<span style="color:{color};font-size:16px">●</span> <b>{title}:</b> {text}')


# ---------------------------------------------------------------------------
# Главен прозорец
# ---------------------------------------------------------------------------
COLUMNS = ["ID", "Производител", "Модел", "Драйвер", "Връзка", "ИН на ФУ", "№ ФП", "Статус"]


class MainWindow(QMainWindow):
    def __init__(self, cfg: AppConfig, start_hidden: bool = False):
        super().__init__()
        self.cfg = cfg
        self.bridge = Bridge()
        self.runner = AgentRunner(self.bridge)
        self.infos: dict[str, dict] = {}
        self.statuses: dict[str, dict] = {}
        self.agent_state = "stopped"
        self.quitting = False
        self.base_icon = QIcon(str(resource("assets/icon.png")))

        self.setWindowTitle(f"{APP_TITLE} {__version__}")
        self.setWindowIcon(self.base_icon)
        self.resize(1080, 640)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 10)
        root.addLayout(self._build_header())
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_devices_tab(), "Касови апарати")
        self.buttons_tab = ButtonsTab(ButtonMap(data_dir() / "table_buttons.json"), cfg.receiver_key,
                                      self.runner.send_event, self.runner.request_tables,
                                      lambda t, x: self.notify(t, x))
        self.tabs.addTab(self.buttons_tab, "Бутони на масите")
        self.ports_tab = self._build_ports_tab()
        self.tabs.addTab(self.ports_tab, "COM портове")
        self.settings_tab = self._build_settings_tab()
        self.tabs.addTab(self.settings_tab, "Настройки")
        self.tabs.addTab(self._build_log_tab(), "Журнал")
        root.addWidget(self.tabs)
        self.setCentralWidget(central)
        self._build_tray()

        self.bridge.agent_event.connect(self.on_agent_event)
        self.bridge.log_line.connect(self.on_log_line)
        self.bridge.devices_loaded.connect(self.on_devices_loaded)
        self.bridge.ports_loaded.connect(self.on_ports_loaded)
        self.com_ports: list = []
        self.problem_devices: list = []
        self.empty_base = ""
        self.configured: dict[str, dict] = {}
        self.net_found: list = []
        self.net_seen: set[str] = set()
        self.scanning = False
        self.scanned_once = False
        self.bridge.scan_progress.connect(lambda d, t: self.net_status.setText(f"Търсене в мрежата… {d}/{t}"))
        self.bridge.scan_done.connect(self.on_scan_done)
        self.bridge.remove_done.connect(self.on_remove_done)
        if cfg.net_autoscan:
            QTimer.singleShot(1500, self.scan_network)
        if cfg.buttons_enabled:
            self.buttons_tab.start()
        self.bridge.op_done.connect(self.on_op_done)
        self._setup_logging()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_devices)
        self._apply_timer()

        self.set_agent_state("stopped")
        self.erp_chip.set("ErpNet.FP", "проверка…", GREY)
        QTimer.singleShot(100, self.refresh_devices)
        if cfg.autostart_agent and not cfg.validate():
            QTimer.singleShot(300, self.start_agent)
        elif cfg.validate():
            self.tabs.setCurrentWidget(self.settings_tab)
            log.warning("Попълнете настройките: %s", "; ".join(cfg.validate()))
        if not start_hidden:
            self.show()

    # ------------------------------------------------------------- UI build
    def _build_header(self) -> QHBoxLayout:
        h = QHBoxLayout()
        self.agent_chip = Chip()
        self.erp_chip = Chip()
        self.btn_agent = QPushButton("Стартирай агента")
        self.btn_agent.clicked.connect(self.toggle_agent)
        self.btn_agent.setMinimumWidth(150)
        h.addWidget(self.agent_chip)
        h.addSpacing(24)
        h.addWidget(self.erp_chip)
        h.addStretch()
        h.addWidget(self.btn_agent)
        return h

    def _build_devices_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        bar = QHBoxLayout()
        b_refresh = QPushButton("⟳  Обнови")
        b_refresh.clicked.connect(self.refresh_devices)
        self.b_status = QPushButton("Проверка на статус")
        self.b_status.clicked.connect(lambda: self.device_op("status"))
        self.b_x = QPushButton("X отчет")
        self.b_x.clicked.connect(lambda: self.device_op("x_report"))
        self.b_default = QPushButton("★  По подразбиране")
        self.b_default.clicked.connect(self.set_default_printer)
        self.b_restart = QPushButton("Рестартирай ErpNet.FP")
        self.b_restart.setToolTip("Рестартира Windows услугата ErpNetFPServer (иска администраторски права)")
        self.b_restart.clicked.connect(self.restart_erpnet_service)
        self.b_restart.setVisible(sys.platform == "win32")
        b_admin = QPushButton("Админ панел ErpNet.FP")
        b_admin.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self.cfg.erpnet_url)))
        self.b_scan = QPushButton("🔍  Търси в мрежата")
        self.b_scan.clicked.connect(self.scan_network)
        b_add = QPushButton("+  Мрежов апарат")
        b_add.clicked.connect(lambda: self.add_network_printer())
        self.b_remove = QPushButton("Премахни")
        self.b_remove.setToolTip("Премахва ръчно добавен (мрежов) апарат от ErpNet.FP")
        self.b_remove.clicked.connect(self.remove_printer)
        for b in (b_refresh, self.b_status, self.b_x, self.b_default, self.b_scan, b_add, self.b_remove):
            bar.addWidget(b)
        bar.addStretch()
        bar.addWidget(self.b_restart)
        bar.addWidget(b_admin)
        v.addLayout(bar)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(len(COLUMNS) - 1, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self.show_details)
        v.addWidget(self.table, 3)

        self.empty = QLabel()
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setStyleSheet("color:#475467; padding:24px;")
        v.addWidget(self.empty)

        self.details = QLabel("Изберете апарат за подробности.")
        self.details.setWordWrap(True)
        self.details.setTextFormat(Qt.RichText)
        self.details.setFrameShape(QFrame.StyledPanel)
        self.details.setStyleSheet("padding:10px; background:#f9fafb;")
        self.details.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.details.setMinimumHeight(118)
        v.addWidget(self.details, 1)

        net_head = QHBoxLayout()
        self.net_title = QLabel("<b>Намерени в мрежата, още не са добавени</b>")
        self.net_status = QLabel("")
        self.net_status.setStyleSheet("color:#667085;")
        net_head.addWidget(self.net_title)
        net_head.addStretch()
        net_head.addWidget(self.net_status)
        v.addLayout(net_head)
        self.net_table = QTableWidget(0, 5)
        self.net_table.setHorizontalHeaderLabels(["Адрес", "Тип", "Име / MAC", "Бележка", ""])
        self._style_table(self.net_table)
        self.net_table.setMaximumHeight(160)
        v.addWidget(self.net_table)
        self._update_buttons()
        return w

    def _build_ports_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        bar = QHBoxLayout()
        b = QPushButton("⟳  Обнови")
        b.clicked.connect(self.refresh_ports)
        bar.addWidget(b)
        if sys.platform == "win32":
            b_dm = QPushButton("Диспечер на устройствата")
            b_dm.clicked.connect(lambda: __import__("subprocess").Popen(["mmc", "devmgmt.msc"]))
            bar.addWidget(b_dm)
        bar.addStretch()
        v.addLayout(bar)

        self.ports_diag = QLabel()
        self.ports_diag.setWordWrap(True)
        self.ports_diag.setVisible(False)
        self.ports_diag.setStyleSheet("padding:8px; background:#fffaeb; border:1px solid #fedf89; border-radius:6px;")
        v.addWidget(self.ports_diag)

        v.addWidget(QLabel("<b>COM портове, които Windows вижда</b>"))
        self.ports_table = QTableWidget(0, 6)
        self.ports_table.setHorizontalHeaderLabels(["Порт", "Описание", "Производител", "VID:PID", "Вероятно", "Касов апарат"])
        self._style_table(self.ports_table)
        v.addWidget(self.ports_table, 3)

        self.problems_title = QLabel("<b>USB устройства без драйвер или с грешка</b>")
        v.addWidget(self.problems_title)
        self.problems_table = QTableWidget(0, 4)
        self.problems_table.setHorizontalHeaderLabels(["Устройство", "Проблем", "Вероятно", "Instance ID"])
        self._style_table(self.problems_table)
        v.addWidget(self.problems_table, 2)
        self.problems_empty = QLabel()
        self.problems_empty.setStyleSheet("color:#475467;")
        v.addWidget(self.problems_empty)
        return w

    @staticmethod
    def _style_table(t: QTableWidget) -> None:
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.verticalHeader().setVisible(False)
        t.setAlternatingRowColors(True)
        hh = t.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeToContents)
        hh.setStretchLastSection(True)

    def _build_settings_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        g1 = QGroupBox("Връзка с POS системата (WebSocket)")
        f1 = QFormLayout(g1)
        self.e_pos = QLineEdit(self.cfg.pos_url)
        self.e_pos.setPlaceholderText("https://pos.example.com  (или wss://…/ws/agent за WebSocket POS)")
        tok_row = QHBoxLayout()
        self.e_token = QLineEdit(self.cfg.token)
        self.e_token.setEchoMode(QLineEdit.Password)
        b_show = QPushButton("Покажи")
        b_show.setCheckable(True)
        b_show.toggled.connect(lambda on: self.e_token.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        tok_row.addWidget(self.e_token)
        tok_row.addWidget(b_show)
        self.e_agent = QLineEdit(self.cfg.agent_id)
        f1.addRow("Адрес на POS:", self.e_pos)
        f1.addRow("Токен:", tok_row)
        f1.addRow("Име на агента:", self.e_agent)

        g2 = QGroupBox("ErpNet.FP")
        f2 = QFormLayout(g2)
        erp_row = QHBoxLayout()
        self.e_erp = QLineEdit(self.cfg.erpnet_url)
        b_test = QPushButton("Тест")
        b_test.clicked.connect(self.test_erpnet)
        erp_row.addWidget(self.e_erp)
        erp_row.addWidget(b_test)
        self.c_printer = QComboBox()
        self.c_printer.setEditable(True)
        self._fill_printer_combo()
        self.s_refresh = QSpinBox()
        self.s_refresh.setRange(0, 3600)
        self.s_refresh.setSuffix(" сек (0 = изкл.)")
        self.s_refresh.setValue(self.cfg.status_refresh_sec)
        dl = QLabel('<a href="https://github.com/erpnet/ErpNet.FP/releases">Изтегли ErpNet.FP</a> '
                    '— безплатен сървър, който говори с касовия апарат')
        dl.setOpenExternalLinks(True)
        f2.addRow("Адрес:", erp_row)
        f2.addRow("Апарат по подразбиране:", self.c_printer)
        f2.addRow("Проверка на апаратите на:", self.s_refresh)
        self.e_ranges = QLineEdit(self.cfg.net_ranges)
        self.e_ranges.setPlaceholderText("автоматично: " + (", ".join(netscan.default_networks()) or "няма мрежа")
                                         + "   (пример: 192.168.1.0/24, 10.0.0.20-60)")
        self.k_scan = QCheckBox("Търси мрежови касови апарати при стартиране")
        self.k_scan.setChecked(self.cfg.net_autoscan)
        f2.addRow("Мрежи за търсене:", self.e_ranges)
        f2.addRow("", self.k_scan)

        g4 = QGroupBox("Бутони на масите (Raspberry Pi приемници)")
        f4 = QFormLayout(g4)
        self.k_buttons = QCheckBox("Търси приемници и препращай натисканията към POS")
        self.k_buttons.setChecked(self.cfg.buttons_enabled)
        self.e_rkey = QLineEdit(self.cfg.receiver_key)
        self.e_rkey.setEchoMode(QLineEdit.Password)
        self.e_rkey.setPlaceholderText("празно, ако на Pi не е зададен RECEIVER_KEY")
        f4.addRow("", self.k_buttons)
        f4.addRow("Ключ на приемниците:", self.e_rkey)
        f2.addRow("", dl)

        g3 = QGroupBox("Стартиране")
        f3 = QVBoxLayout(g3)
        self.k_win = QCheckBox("Стартирай с Windows")
        self.k_win.setChecked(autostart.is_enabled())
        self.k_win.setEnabled(autostart.supported())
        self.k_agent = QCheckBox("Пускай агента автоматично при стартиране на програмата")
        self.k_agent.setChecked(self.cfg.autostart_agent)
        self.k_min = QCheckBox("Стартирай минимизирана (само икона до часовника)")
        self.k_min.setChecked(self.cfg.start_minimized)
        for k in (self.k_win, self.k_agent, self.k_min):
            f3.addWidget(k)

        btns = QHBoxLayout()
        b_save = QPushButton("Запази и рестартирай агента")
        b_save.setDefault(True)
        b_save.setStyleSheet("font-weight:600; padding:6px 14px;")
        b_save.clicked.connect(self.save_settings)
        btns.addStretch()
        btns.addWidget(b_save)

        info = QLabel(f'<span style="color:#667085">Настройки: {AppConfig.path()}<br>'
                      f'Логове: {log_dir()}<br>Версия {__version__}</span>')
        info.setTextInteractionFlags(Qt.TextSelectableByMouse)

        for g in (g1, g2, g4, g3):
            v.addWidget(g)
        v.addLayout(btns)
        v.addStretch()
        v.addWidget(info)
        return w

    def _build_log_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        self.logview = QPlainTextEdit()
        self.logview.setReadOnly(True)
        self.logview.setMaximumBlockCount(3000)
        f = QFont("Consolas" if sys.platform == "win32" else "DejaVu Sans Mono")
        f.setPointSize(9)
        self.logview.setFont(f)
        v.addWidget(self.logview)
        h = QHBoxLayout()
        b_open = QPushButton("Отвори папката с логове")
        b_open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir()))))
        b_clear = QPushButton("Изчисти")
        b_clear.clicked.connect(self.logview.clear)
        h.addWidget(b_open)
        h.addWidget(b_clear)
        h.addStretch()
        v.addLayout(h)
        return w

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.base_icon, self)
        m = QMenu()
        a_show = QAction("Отвори", self)
        a_show.triggered.connect(self.bring_to_front)
        self.a_toggle = QAction("Стартирай агента", self)
        self.a_toggle.triggered.connect(self.toggle_agent)
        a_refresh = QAction("Обнови апаратите", self)
        a_refresh.triggered.connect(self.refresh_devices)
        a_quit = QAction("Изход", self)
        a_quit.triggered.connect(self.quit_app)
        for a in (a_show, self.a_toggle, a_refresh):
            m.addAction(a)
        m.addSeparator()
        m.addAction(a_quit)
        self.tray.setContextMenu(m)
        self.tray.activated.connect(
            lambda r: self.bring_to_front() if r in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def _setup_logging(self) -> None:
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        fh = RotatingFileHandler(log_dir() / "agent.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        root.addHandler(fh)
        root.addHandler(QtLogHandler(self.bridge))
        for noisy in ("httpx", "httpcore", "websockets"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    # ------------------------------------------------------------- агент
    def set_agent_state(self, state: str, extra: str = "") -> None:
        self.agent_state = state
        label, color = {
            "stopped": ("спрян", GREY), "connecting": ("свързване…", AMBER), "connected": ("свързан", GREEN),
            "disconnected": ("няма връзка с POS – нов опит…", RED), "auth_failed": ("отказан достъп (токен?)", RED),
        }.get(state, (state, GREY))
        self.agent_chip.set("POS агент", label + (f" · {extra}" if extra else ""), color)
        running = self.runner.running and state != "stopped"
        self.btn_agent.setText("Спри агента" if running else "Стартирай агента")
        self.a_toggle.setText(self.btn_agent.text())
        self.tray.setIcon(status_icon(self.base_icon, color))
        self.tray.setToolTip(f"{APP_TITLE}\nPOS: {label}")

    def start_agent(self) -> None:
        errs = self.cfg.validate()
        if errs:
            QMessageBox.warning(self, APP_TITLE, "Попълнете настройките:\n\n• " + "\n• ".join(errs))
            self.tabs.setCurrentWidget(self.settings_tab)
            return
        self.runner.start(self.cfg)
        self.set_agent_state("connecting")

    def stop_agent(self) -> None:
        self.runner.stop()
        self.set_agent_state("stopped")

    def toggle_agent(self) -> None:
        self.stop_agent() if self.runner.running else self.start_agent()

    def on_agent_event(self, kind: str, p: dict) -> None:
        if kind == "connecting":
            self.set_agent_state("connecting")
        elif kind == "connected":
            self.set_agent_state("connected", f"{len(p.get('printers', []))} апарата")
        elif kind == "disconnected":
            if self.runner.running:
                self.set_agent_state("disconnected")
        elif kind == "auth_failed":
            self.set_agent_state("auth_failed")
            self.notify("Достъпът е отказан", "POS системата отказа токена. Проверете настройките.", error=True)
        elif kind == "stopped":
            if self.agent_state != "auth_failed":
                self.set_agent_state("stopped")
        elif kind == "pos_tables":
            self.buttons_tab.set_pos_tables(p.get("tables", []))
        elif kind == "event_ack":
            self.buttons_tab.on_event_ack(p.get("id"), p.get("ok", True), p.get("error"))
        elif kind == "result" and not p.get("ok"):
            e = p.get("error") or {}
            code = e.get("code") or ""
            if code.startswith("E") or code in ("AGENT_ERPNET_DOWN", "AGENT_TIMEOUT", "AGENT_UNCERTAIN"):
                self.notify(f"Грешка при {p.get('op')}", f"{code}: {e.get('text')}", error=True)
            if code.startswith("E"):
                QTimer.singleShot(500, self.refresh_devices)
        elif kind == "result" and p.get("op") in ("print_receipt", "invoice"):
            d = p.get("data") or {}
            self.tray.setToolTip(f"{APP_TITLE}\nПоследен бон №{d.get('receiptNumber', '?')} – {d.get('receiptAmount', '')}")

    # ------------------------------------------------------------- апарати
    def refresh_devices(self) -> None:
        url = self.cfg.erpnet_url

        def work():
            infos, statuses, err = {}, {}, ""
            try:
                with httpx.Client(base_url=url, timeout=8) as c:
                    r = c.get("/printers")
                    r.raise_for_status()
                    infos = r.json()

                    def st(pid):
                        try:
                            return pid, c.get(f"/printers/{pid}/status", timeout=35).json()
                        except httpx.HTTPError as e:
                            return pid, {"ok": False, "messages": [{"type": "error", "text": str(e) or "таймаут"}]}
                    with ThreadPoolExecutor(8) as ex:
                        statuses = dict(ex.map(st, infos))
                    try:
                        configured = c.get("/service/printers").json()
                    except Exception:
                        configured = {}
                    statuses["__configured__"] = configured
            except httpx.ConnectError:
                err = f"ErpNet.FP не отговаря на {url}" + erpnet_service_hint()
            except httpx.HTTPStatusError as e:
                err = ("ErpNet.FP още търси апарати…" if e.response.status_code == 405
                       else f"ErpNet.FP върна HTTP {e.response.status_code}")
            except Exception as e:
                err = str(e)
            self.bridge.devices_loaded.emit(infos, statuses, err)

        threading.Thread(target=work, daemon=True).start()

    def on_devices_loaded(self, infos: dict, statuses: dict, err: str) -> None:
        if "__configured__" in statuses:
            statuses = dict(statuses)
            self.configured = statuses.pop("__configured__") or {}
        self.infos, self.statuses = infos, statuses
        selected = self.selected_id()
        self.table.setRowCount(0)
        if err:
            self.erp_chip.set("ErpNet.FP", err, RED)
        else:
            bad = sum(1 for s in statuses.values() if not is_ok(s))
            self.erp_chip.set("ErpNet.FP", f"{len(infos)} апарата" + (f", {bad} с проблем" if bad else ""),
                              AMBER if bad or not infos else GREEN)
        for pid, info in infos.items():
            row = self.table.rowCount()
            self.table.insertRow(row)
            spec = driver_for(info.get("uri", ""))
            uri = info.get("uri", "")
            conn = uri.split("://", 1)[1] if "://" in uri else uri
            text, color = self._status_text(statuses.get(pid))
            star = "★ " if pid == self.cfg.default_printer else ""
            if pid in self.configured:
                star += "🌐 " if "tcp://" in uri or "http://" in uri else ""
            vals = [star + pid, info.get("manufacturer", ""), info.get("model", ""),
                    spec.driver if spec else uri.split("://")[0], conn, info.get("serialNumber", ""),
                    info.get("fiscalMemorySerialNumber", ""), text]
            for col, val in enumerate(vals):
                it = QTableWidgetItem(str(val))
                it.setData(Qt.UserRole, pid)
                if col == len(vals) - 1:
                    it.setForeground(QBrush(QColor(color)))
                    it.setFont(QFont(it.font().family(), weight=QFont.DemiBold))
                self.table.setItem(row, col, it)
            if pid == selected:
                self.table.selectRow(row)
        has = bool(infos)
        self.table.setVisible(has)
        self.empty.setVisible(not has)
        self.empty_base = (
            f"<b>{err}</b><br><br>Проверете дали услугата ErpNet.FP е стартирана и адресът в „Настройки“ е верен."
            if err else
            "<b>Не са открити касови апарати.</b><br><br>Свържете апарата (USB/COM/LAN) и го включете. "
            "ErpNet.FP ги търси автоматично (мрежовите SIS апарати се добавят ръчно в appsettings.json).")
        self.empty.setText(self.empty_base)
        self._render_net_found()
        self._fill_printer_combo()
        self.show_details()
        self.refresh_ports()

    # ------------------------------------------------------------- мрежа
    def scan_network(self) -> None:
        if self.scanning:
            return
        try:
            targets = netscan.parse_targets(self.cfg.net_ranges or " ".join(netscan.default_networks()))
        except ValueError as e:
            self.net_status.setText(f"Невалиден обхват: {e}")
            return
        if not targets:
            self.net_status.setText("Няма локална мрежа за търсене")
            return
        self.scanning = True
        self.b_scan.setEnabled(False)
        self.net_status.setText(f"Търсене в мрежата… (0/{len(targets) * len(netscan.FISCAL_PORTS)})")
        log.info("Търсене на мрежови апарати в %s", self.cfg.net_ranges or ", ".join(netscan.default_networks()))

        def work():
            try:
                found = netscan.scan(targets, progress=lambda d, t: self.bridge.scan_progress.emit(d, t))
                self.bridge.scan_done.emit(found, "")
            except Exception as e:
                self.bridge.scan_done.emit([], str(e))

        threading.Thread(target=work, daemon=True).start()

    def on_scan_done(self, found: list, err: str) -> None:
        self.scanning = False
        self.scanned_once = True
        self.b_scan.setEnabled(True)
        if err:
            self.net_status.setText(f"Грешка при търсене: {err}")
            log.error("Търсене в мрежата: %s", err)
            return
        self.net_found = found
        self._render_net_found()
        new = [f for f in found if not f.configured_as and not f.looks_like_office_printer
               and f.address not in self.net_seen]
        self.net_seen |= {f.address for f in found}
        if new:
            names = ", ".join(f.address for f in new[:3])
            log.info("Нови мрежови адреси с отворен порт на касов апарат: %s", names)
            self.notify("Намерен мрежов касов апарат?",
                        f"{names} – добавете го от „Касови апарати“ → „Намерени в мрежата“.")

    def _render_net_found(self) -> None:
        if not hasattr(self, "net_table"):
            return
        netscan.mark_configured(self.net_found, self.configured, self.infos)
        pending = [f for f in self.net_found if not f.configured_as]
        t = self.net_table
        t.setRowCount(0)
        for f in pending:
            r = t.rowCount()
            t.insertRow(r)
            name = " · ".join(x for x in (f.hostname, f.mac) if x)
            for c, val in enumerate([f.address, f.kind, name, f.note]):
                it = QTableWidgetItem(val)
                if c == 3 and f.looks_like_office_printer:
                    it.setForeground(QBrush(QColor(AMBER)))
                t.setItem(r, c, it)
            b = QPushButton("Добави…")
            b.clicked.connect(lambda _=False, ff=f: self.add_network_printer(ff.ip, ff.port, ff.note))
            t.setCellWidget(r, 4, b)
        added = len(self.net_found) - len(pending)
        t.setVisible(bool(pending))
        if not self.scanning:
            if self.net_found:
                self.net_status.setText(f"В мрежата: {len(self.net_found)} адреса с порт 9100/5063, "
                                        f"{added} вече добавени, {len(pending)} чакат")
            elif self.scanned_once:
                self.net_status.setText("В мрежата няма адреси с порт 9100/5063")

    def add_network_printer(self, ip: str = "", port: int = 9100, note: str = "") -> None:
        dlg = AddNetworkPrinterDialog(self, self.cfg.erpnet_url, ip, port, note)
        dlg.exec()
        if dlg.result_ok:
            log.info(dlg.message)
            self.refresh_devices()

    def remove_printer(self) -> None:
        pid = self.selected_id()
        if not pid or pid not in self.configured:
            return
        if QMessageBox.question(self, APP_TITLE, f"Да се премахне ли {pid} от ErpNet.FP?\n"
                                f"({self.configured[pid].get('uri')})") != QMessageBox.Yes:
            return
        url = self.cfg.erpnet_url

        def work():
            ok, msg = netscan.remove_from_erpnet(url, pid)
            self.bridge.remove_done.emit(ok, msg)

        threading.Thread(target=work, daemon=True).start()

    def on_remove_done(self, ok: bool, msg: str) -> None:
        (log.info if ok else log.error)(msg)
        if not ok:
            QMessageBox.warning(self, APP_TITLE, msg)
        self.refresh_devices()

    def refresh_ports(self) -> None:
        uris = {pid: i.get("uri", "") for pid, i in self.infos.items()}

        def work():
            com = ports.list_com_ports(uris)
            probs = ports.list_problem_devices()
            self.bridge.ports_loaded.emit(com, probs)

        threading.Thread(target=work, daemon=True).start()

    def on_ports_loaded(self, com: list, probs: list) -> None:
        self.com_ports, self.problem_devices = com, probs
        t = self.ports_table
        t.setRowCount(0)
        for cp in com:
            r = t.rowCount()
            t.insertRow(r)
            used = ", ".join(cp.used_by)
            for c, val in enumerate([cp.device, cp.description, cp.manufacturer, cp.vid_pid, cp.hint,
                                     ("✓ " + used) if used else "—"]):
                it = QTableWidgetItem(val)
                if c == 5 and used:
                    it.setForeground(QBrush(QColor(GREEN)))
                t.setItem(r, c, it)
        pt = self.problems_table
        pt.setRowCount(0)
        for d in probs:
            r = pt.rowCount()
            pt.insertRow(r)
            for c, val in enumerate([d.name, d.problem, d.hint, d.instance_id]):
                it = QTableWidgetItem(val)
                if c == 1:
                    it.setForeground(QBrush(QColor(RED)))
                pt.setItem(r, c, it)
        pt.setVisible(bool(probs))
        self.problems_empty.setVisible(not probs)
        self.problems_empty.setText("✓ Няма USB устройства с проблем." if sys.platform == "win32"
                                    else "Проверката за липсващи драйвери работи само под Windows.")
        diag = ports.diagnose(com, probs, len(self.infos))
        self.ports_diag.setText("⚠ " + diag if diag else "")
        self.ports_diag.setVisible(bool(diag))
        self.tabs.setTabText(self.tabs.indexOf(self.ports_tab), "COM портове ⚠" if probs else "COM портове")
        if not self.infos:
            self.empty.setText(self.empty_base + (f"<br><br><span style='color:{AMBER}'>⚠ {diag}</span>" if diag else ""))

    @staticmethod
    def _status_text(st: Optional[dict]) -> tuple[str, str]:
        if st is None:
            return "—", GREY
        msgs = st.get("messages", [])
        errs = [m for m in msgs if m.get("type") == "error"]
        warns = [m for m in msgs if m.get("type") == "warning"]
        if errs or not is_ok(st):
            m = errs[0] if errs else {}
            return "✗ " + ERROR_CODES.get(m.get("code", ""), m.get("text", "грешка")), RED
        if warns:
            m = warns[0]
            return "! " + ERROR_CODES.get(m.get("code", ""), m.get("text", "")), AMBER
        return "✓ Готов", GREEN

    def selected_id(self) -> Optional[str]:
        items = self.table.selectedItems()
        return items[0].data(Qt.UserRole) if items else None

    def _update_buttons(self) -> None:
        on = self.selected_id() is not None
        for b in (self.b_status, self.b_x, self.b_default):
            b.setEnabled(on)
        self.b_remove.setEnabled(on and self.selected_id() in getattr(self, "configured", {}))

    def show_details(self) -> None:
        self._update_buttons()
        pid = self.selected_id()
        if not pid or pid not in self.infos:
            self.details.setText("Изберете апарат за подробности.")
            return
        i = self.infos[pid]
        spec = driver_for(i.get("uri", ""))
        pays = ", ".join(PAYMENT_BG.get(x, x) for x in i.get("supportedPaymentTypes", []))
        st = self.statuses.get(pid, {})
        msgs = "<br>".join(f"{m.get('type')}: {ERROR_CODES.get(m.get('code', ''), m.get('text', ''))}"
                           for m in st.get("messages", []) if m.get("type") != "info")
        feats = [f for f, on in (("фактури/КИ", i.get("supportsInvoice")), ("ПОС терминал", i.get("supportPaymentTerminal")),
                                 ("отстъпки върху междинна сума", i.get("supportsSubTotalAmountModifiers")),
                                 ("периодичен отчет", i.get("supportsPeriodReport"))) if on]
        self.details.setText(
            f"<b>{i.get('manufacturer')} {i.get('model')}</b> &nbsp; <code>{i.get('uri')}</code><br>"
            f"Фърмуер: {i.get('firmwareVersion', '—')} · ЕИК: {i.get('taxIdentificationNumber', '—')} · "
            f"Час на апарата: {st.get('deviceDateTime', '—')}<br>"
            f"Име на артикул ≤ <b>{i.get('itemTextMaxLength')}</b> знака · коментар ≤ <b>{i.get('commentTextMaxLength')}</b> "
            f"· парола оператор ≤ {i.get('operatorPasswordMaxLength')}<br>"
            f"Плащания: {pays}<br>Поддържа: {', '.join(feats) or '—'}"
            + (f"<br><span style='color:#667085'>{spec.notes}</span>" if spec and spec.notes else "")
            + (f"<br><span style='color:{RED}'>{msgs}</span>" if msgs else ""))

    def device_op(self, op: str) -> None:
        pid = self.selected_id()
        if not pid:
            return
        if op == "x_report" and QMessageBox.question(
                self, APP_TITLE, f"Да се отпечата X отчет на {pid}?") != QMessageBox.Yes:
            return
        url = self.cfg.erpnet_url
        title = {"status": "Статус", "x_report": "X отчет"}[op]

        def work():
            async def go():
                c = ErpNetClient(url)
                try:
                    r = await c.call(op, pid)
                    return True, r.get("deviceDateTime", "OK")
                except ErpNetError as e:
                    return False, f"{e.code}: {e.text}"
                finally:
                    await c.close()
            ok, txt = asyncio.run(go())
            self.bridge.op_done.emit(f"{title} – {pid}", ok, txt)

        threading.Thread(target=work, daemon=True).start()

    def on_op_done(self, title: str, ok: bool, text: str) -> None:
        (log.info if ok else log.error)("%s: %s", title, text)
        if not ok:
            QMessageBox.warning(self, title, text)
        self.refresh_devices()

    def restart_erpnet_service(self) -> None:
        """Рестарт на услугата с UAC запитване (ShellExecute runas)."""
        if QMessageBox.question(self, APP_TITLE, "Да се рестартира ли ErpNet.FP?\n"
                                "Печатът ще е недостъпен за няколко секунди.") != QMessageBox.Yes:
            return
        import ctypes
        cmd = "/c net stop ErpNetFPServer & net start ErpNetFPServer"
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", cmd, None, 0)
        if rc <= 32:
            log.error("Рестартът на ErpNet.FP е отказан (код %s)", rc)
            return
        log.info("ErpNet.FP се рестартира…")
        self.erp_chip.set("ErpNet.FP", "рестартиране…", AMBER)
        QTimer.singleShot(8000, self.refresh_devices)

    def set_default_printer(self) -> None:
        pid = self.selected_id()
        if pid:
            self.cfg.default_printer = pid
            self.cfg.save()
            self.c_printer.setCurrentText(pid)
            log.info("Апарат по подразбиране: %s (важи след рестарт на агента)", pid)
            self.on_devices_loaded(self.infos, self.statuses, "")

    def _fill_printer_combo(self) -> None:
        cur = self.c_printer.currentText() or self.cfg.default_printer
        self.c_printer.blockSignals(True)
        self.c_printer.clear()
        self.c_printer.addItem("", "")
        for pid, i in self.infos.items():
            self.c_printer.addItem(f"{pid}", pid)
            self.c_printer.setItemData(self.c_printer.count() - 1,
                                       f"{i.get('manufacturer')} {i.get('model')}", Qt.ToolTipRole)
        self.c_printer.setCurrentText(cur)
        self.c_printer.blockSignals(False)

    # ------------------------------------------------------------- настройки
    def form_config(self) -> AppConfig:
        return AppConfig(
            pos_url=self.e_pos.text().strip(), token=self.e_token.text().strip(),
            agent_id=self.e_agent.text().strip(), erpnet_url=self.e_erp.text().strip().rstrip("/"),
            default_printer=self.c_printer.currentText().strip().lower(),
            autostart_agent=self.k_agent.isChecked(), start_minimized=self.k_min.isChecked(),
            status_refresh_sec=self.s_refresh.value(),
            net_autoscan=self.k_scan.isChecked(), net_ranges=self.e_ranges.text().strip(),
            buttons_enabled=self.k_buttons.isChecked(), receiver_key=self.e_rkey.text().strip())

    def save_settings(self) -> None:
        new = self.form_config()
        errs = new.validate()
        if new.net_ranges:
            try:
                netscan.parse_targets(new.net_ranges)
            except ValueError as e:
                errs.append(f"Мрежи за търсене: {e}")
        if errs:
            QMessageBox.warning(self, APP_TITLE, "• " + "\n• ".join(errs))
            return
        try:
            new.save()
            autostart.set_enabled(self.k_win.isChecked())
        except OSError as e:
            QMessageBox.critical(self, APP_TITLE, f"Настройките не можаха да се запишат:\n{e}")
            return
        old_cfg, self.cfg = self.cfg, new
        log.info("Настройките са запазени")
        if new.buttons_enabled and not old_cfg.buttons_enabled:
            self.buttons_tab.start()
        elif not new.buttons_enabled and old_cfg.buttons_enabled:
            self.buttons_tab.stop()
        if new.receiver_key != old_cfg.receiver_key:
            self.buttons_tab.hub.set_key(new.receiver_key)
        self._apply_timer()
        was_running = self.runner.running
        self.stop_agent()
        if was_running or new.autostart_agent:
            self.start_agent()
        self.refresh_devices()

    def test_erpnet(self) -> None:
        url = self.e_erp.text().strip().rstrip("/")
        try:
            r = httpx.get(f"{url}/printers", timeout=5)
            r.raise_for_status()
            n = len(r.json())
            QMessageBox.information(self, "ErpNet.FP", f"Връзката е успешна.\nОткрити апарати: {n}")
        except Exception as e:
            QMessageBox.warning(self, "ErpNet.FP", f"Няма връзка с {url}\n\n{e}")

    def _apply_timer(self) -> None:
        self.timer.stop()
        if self.cfg.status_refresh_sec > 0:
            self.timer.start(self.cfg.status_refresh_sec * 1000)

    # ------------------------------------------------------------- журнал/tray
    def on_log_line(self, line: str, level: int) -> None:
        color = RED if level >= logging.ERROR else AMBER if level >= logging.WARNING else "#344054"
        safe = line.replace("&", "&amp;").replace("<", "&lt;")
        self.logview.appendHtml(f'<span style="color:{color}">{safe}</span>')

    def notify(self, title: str, text: str, error: bool = False) -> None:
        if self.tray.isVisible():
            self.tray.showMessage(title, text, QSystemTrayIcon.Critical if error else QSystemTrayIcon.Information, 8000)

    def bring_to_front(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, ev) -> None:
        if self.quitting or not self.tray.isVisible():
            self.runner.stop()
            self.buttons_tab.stop()
            ev.accept()
            QApplication.quit()
            return
        ev.ignore()
        self.hide()
        if not getattr(self, "_hint_shown", False):
            self._hint_shown = True
            self.notify(APP_TITLE, "Програмата продължава да работи до часовника. Изход – от менюто на иконата.")

    def quit_app(self) -> None:
        if self.runner.running and QMessageBox.question(
                self, APP_TITLE, "Ако спрете програмата, POS системата няма да може да печата бонове. Изход?") \
                != QMessageBox.Yes:
            return
        self.quitting = True
        self.tray.hide()
        self.close()


# ---------------------------------------------------------------------------
def run(argv: list[str]) -> int:
    QApplication.setApplicationName(APP_NAME)
    app = QApplication(argv)
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")

    # Само едно копие: второто стартиране само показва прозореца на първото
    server_name = f"{APP_NAME}-single-instance"
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if sock.waitForConnected(300):
        if "--minimized" in argv:          # автостарт, а програмата вече работи → тихо излизаме
            return 0
        sock.write(b"show")
        sock.flush()
        sock.waitForBytesWritten(300)
        return 0
    QLocalServer.removeServer(server_name)
    server = QLocalServer()
    server.listen(server_name)

    cfg = AppConfig.load()
    start_hidden = ("--minimized" in argv or cfg.start_minimized) and QSystemTrayIcon.isSystemTrayAvailable()
    win = MainWindow(cfg, start_hidden=start_hidden)
    server.newConnection.connect(lambda: (server.nextPendingConnection(), win.bring_to_front()))
    return app.exec()
