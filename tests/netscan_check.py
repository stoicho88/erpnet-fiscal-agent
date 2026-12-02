"""Проверка на мрежовото търсене/добавяне срещу simulators/erpnet_fp_mock.py (порт 8001)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx  # noqa: E402

from app import netscan as ns  # noqa: E402

URL = "http://localhost:8001"
fails = 0


def check(cond, label):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += 0 if cond else 1


found = ns.scan(ns.parse_targets("127.0.0.0/24"))
addrs = {f.address: f for f in found}
check({"127.0.0.5:9100", "127.0.0.6:9100", "127.0.0.7:5063", "127.0.0.9:9100"} <= set(addrs), "намерени 4 адреса")
check(addrs["127.0.0.9:9100"].looks_like_office_printer, "офис принтер разпознат")
ok, msg, _ = ns.add_to_erpnet(URL, "127.0.0.6", 9100)
check(ok and "Tremol" in msg, "автоматичен драйвер → Tremol V2: " + msg)
ok, msg, _ = ns.add_to_erpnet(URL, "127.0.0.7", 5063)
check(ok and "SIS" in msg, "SIS по порт 5063")
ok, _, _ = ns.add_to_erpnet(URL, "127.0.0.44", 9100, driver="bg.dt.x.isl")
check(not ok and "net-127-0-0-44" not in httpx.get(URL + "/service/printers").json(), "несъществуващ адрес не остава записан")
ns.mark_configured(found, httpx.get(URL + "/service/printers").json(), httpx.get(URL + "/printers").json())
check(addrs["127.0.0.6:9100"].configured_as == "net-127-0-0-6" and not addrs["127.0.0.5:9100"].configured_as,
      "добавени/недобавени се различават")
ok, _ = ns.remove_from_erpnet(URL, "net-127-0-0-6")
check(ok and "net-127-0-0-6" not in httpx.get(URL + "/printers").json(), "премахване")
sys.exit(fails)
