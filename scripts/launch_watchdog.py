"""Launch watchdog UUID STGM sebagai proses terpisah (detached) di background.

Mirip `launch_server.py`, tapi menjalankan `scripts/watchdog_uuid.py` sehingga
proses tidak ikut mati saat shell pemanggil keluar.
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(ROOT, "data", "watchdog_stdout.log")
SCRIPT = os.path.join(ROOT, "scripts", "watchdog_uuid.py")


def _usable(python):
    if not os.path.exists(python):
        return False
    try:
        p = subprocess.run(
            [python, "-c", "import requests"],
            capture_output=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return p.returncode == 0
    except Exception:
        return False


def _pick_python():
    venv = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
    if _usable(venv):
        return venv
    py = shutil.which("python") or sys.executable
    print("[warn] .venv python tidak berfungsi - memakai python system:", py)
    return py


PYTHON = _pick_python()
cmd = [PYTHON, "-u", SCRIPT]

flags = subprocess.CREATE_NO_WINDOW
if hasattr(subprocess, "DETACHED_PROCESS"):
    flags |= subprocess.DETACHED_PROCESS

with open(LOG, "a", encoding="utf-8") as logf:
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT,
        stdout=logf,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=flags,
        start_new_session=True,
    )
print(f"STGM watchdog started PID {proc.pid}")
print(f"Python : {PYTHON}")
print(f"Log    : {LOG}")
