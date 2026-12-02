"""Проверка: симулиран Raspberry Pi приемник → откриване → натискания → обвързване с маса."""
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.tablebuttons import ButtonMap, ButtonsHub, pos_event  # noqa: E402

fails = 0


def check(cond, label):
    global fails
    print(("PASS " if cond else "FAIL ") + label, flush=True)
    fails += 0 if cond else 1


tmp = Path(tempfile.mkdtemp())
m = ButtonMap(tmp / "map.json")
m.assign("12", "call", "a100c1")
m.assign("12", "bill", "A100C2")
check(m.lookup("A100C1") == ("12", "call"), "lookup (главни/малки букви)")
old = m.assign("5", "call", "A100C2")
check(old == ("12", "bill") and "bill" not in m.tables["12"], "код се мести от една маса на друга")
check(ButtonMap(tmp / "map.json").tables == m.tables, "записва се на диска")
m.rename_table("5", "Тераса 5")
check("Тераса 5" in m.tables and "5" not in m.tables, "преименуване")

rcv = subprocess.Popen([sys.executable, str(ROOT / "raspberry" / "table_receiver.py"), "--source", "sim",
                        "--sim-every", "0.8", "--name", "CI-Pi"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
presses, receivers = [], []
hub = ButtonsHub(m, receivers.append, presses.append)
try:
    time.sleep(1.5)
    hub.start()
    deadline = time.time() + 20
    while time.time() < deadline and len(presses) < 3:
        time.sleep(0.3)
    last = receivers[-1] if receivers else []
    check(any(r["name"] == "CI-Pi" for r in last), "приемникът е открит автоматично (UDP)")
    check(any(r["connected"] for r in last), "WebSocket връзка към приемника")
    check(len(presses) >= 3, f"получени натискания: {len(presses)}")
    codes = [p["code"] for p in presses]
    check(all(len(c) == 6 and int(c, 16) >= 0 for c in codes), "кодове във формат HEX6")
    # обвързваме първия получен код и проверяваме събитието към POS
    if presses:
        m.assign("7", "cancel", presses[0]["code"])
        hit = m.lookup(presses[0]["code"])
        ev = pos_event({**presses[0], "table": hit[0], "action": hit[1], "actionLabel": "Отказ"})
        check(ev["type"] == "event" and ev["event"] == "table_button" and ev["table"] == "7"
              and ev["action"] == "cancel", "събитие към POS")
finally:
    hub.stop()
    rcv.terminate()
sys.exit(fails)
