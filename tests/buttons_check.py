"""Проверка: симулиран Raspberry Pi приемник → откриване → натискания → обвързване с маса."""
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.tablebuttons import ButtonMap, ButtonsHub, binding_event, pos_event  # noqa: E402

fails = 0


def check(cond, label):
    global fails
    print(("PASS " if cond else "FAIL ") + label, flush=True)
    fails += 0 if cond else 1


tmp = Path(tempfile.mkdtemp())
m = ButtonMap(tmp / "map.json")
m.set_pos_tables([{"id": "t12", "name": "12", "area": "Зала"}, {"id": "t5", "name": "5", "area": "Тераса"},
                  {"id": "t7", "name": "7", "area": "Зала"}])
check(m.sorted_tables() == ["t7", "t12", "t5"], "маси от POS, подредени по зона и номер")
m.assign("t12", "call", "a100c1")
m.assign("t12", "bill", "A100C2")
check(m.lookup("A100C1") == ("t12", "call"), "lookup (главни/малки букви)")
old = m.assign("t5", "call", "A100C2")
check(old == ("t12", "bill") and "bill" not in m.tables["t12"], "код се мести от една маса на друга")
check(ButtonMap(tmp / "map.json").tables == m.tables, "кешът се записва на диска")
m.set_pos_tables([{"id": "t12", "name": "12А", "area": "Зала", "buttons": {"call": "BBBBB1"}},
                  {"id": "t7", "name": "7", "area": "Зала"}])
check(m.name("t12") == "12А" and m.tables["t12"] == {"call": "BBBBB1"} and "t5" not in m.names,
      "POS е източникът: преименуване, бутони от POS, изтрита маса отпада")
ev = binding_event("assign", "t12", "12А", "bill", "A1", ("t7", "call"))
check(ev["event"] == "button_binding" and ev["previous"] == {"tableId": "t7", "action": "call"}, "събитие за обвързване")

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
        m.assign("t7", "cancel", presses[0]["code"])
        hit = m.lookup(presses[0]["code"])
        ev = pos_event({**presses[0], "tableId": hit[0], "table": m.name(hit[0]), "action": hit[1],
                        "actionLabel": "Отказ"})
        check(ev["event"] == "table_button" and ev["tableId"] == "t7" and ev["table"] == "7"
              and ev["action"] == "cancel", "събитие „натиснат бутон“ към POS")
finally:
    hub.stop()
    rcv.terminate()
sys.exit(fails)
