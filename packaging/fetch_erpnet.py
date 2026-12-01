"""Изтегля ErpNet.FP.Setup.msi (версията от packaging/erpnet.env) в vendor/ и проверява SHA256."""
import hashlib
import sys
import urllib.request

for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
env = dict(l.split("=", 1) for l in (ROOT / "packaging" / "erpnet.env").read_text("utf-8").splitlines()
           if l and not l.startswith("#"))
ver, sha = env["ERPNET_VERSION"].strip(), env["ERPNET_SHA256"].strip().lower()
dest = ROOT / "vendor" / "ErpNet.FP.Setup.msi"
dest.parent.mkdir(exist_ok=True)

if not dest.exists() or hashlib.sha256(dest.read_bytes()).hexdigest() != sha:
    url = f"https://github.com/erpnet/ErpNet.FP/releases/download/v{ver}/ErpNet.FP.Setup.msi"
    print("Изтегляне", url, file=sys.stderr)
    urllib.request.urlretrieve(url, dest)
got = hashlib.sha256(dest.read_bytes()).hexdigest()
if got != sha:
    dest.unlink()
    sys.exit(f"SHA256 не съвпада за ErpNet.FP {ver}: {got} != {sha}")
print(ver)
