"""Jalankan STGM server (uvicorn) + satu watchdog di background.

Aman dijalankan berulang kali: server uvicorn lama dihentikan lebih dulu,
port 8000 ditunggu sampai bebas, lalu server baru diverifikasi benar-benar
hidup. Sebelumnya skrip ini hanya menambah proses baru; kalau port sudah
dipakai, uvicorn baru mati diam-diam dan browser tetap menyajikan kode lama.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(ROOT, "server.log")
PORT = 8000
SERVER_PID = os.path.join(ROOT, "data", "server.pid")
WD_SCRIPT = os.path.join(ROOT, "scripts", "watchdog_uuid.py")
WD_PID = os.path.join(ROOT, "data", "watchdog.pid")
WD_LOG = os.path.join(ROOT, "data", "watchdog_stdout.log")

FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
if hasattr(subprocess, "DETACHED_PROCESS"):
    FLAGS |= getattr(subprocess, "DETACHED_PROCESS")


def _usable(python):
    if not os.path.exists(python):
        return False
    try:
        p = subprocess.run(
            [python, "-c", "import sys"],
            capture_output=True,
            timeout=15,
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


def _python_procs():
    """Daftar (pid, commandline) proses python yang sedang berjalan."""
    script = (
        "Get-CimInstance Win32_Process -Filter "
        "\"Name='python.exe' or Name='python3.11.exe'\" | "
        "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
    )
    try:
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=60,
        )
    except Exception:
        return []
    raw = (ps.stdout or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    out = []
    for item in data:
        try:
            out.append((int(item.get("ProcessId")), str(item.get("CommandLine") or "")))
        except (TypeError, ValueError):
            continue
    return out


def _kill_pid(pid, label):
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, timeout=20)
        print("  - %s PID %s dihentikan" % (label, pid))
        return True
    except Exception as e:
        print("  ! gagal menghentikan %s PID %s: %s" % (label, pid, e))
        return False


def _stop_uvicorn():
    """Hentikan semua uvicorn STGM (versi lama) supaya port 8000 bebas."""
    killed = 0
    for pid, cmd in _python_procs():
        if pid == os.getpid():
            continue
        low = cmd.lower()
        if "uvicorn" in low and "app.server" in low:
            if _kill_pid(pid, "uvicorn"):
                killed += 1
    return killed


def _stop_watchdogs():
    killed = 0
    for pid, cmd in _python_procs():
        if pid == os.getpid():
            continue
        if "watchdog_uuid.py" in cmd.lower():
            if _kill_pid(pid, "watchdog"):
                killed += 1
    return killed


def _port_free():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", PORT)) != 0
    finally:
        s.close()


def _wait_port_free(timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        if _port_free():
            return True
        time.sleep(0.4)
    return _port_free()


def _server_responds(timeout=2.5):
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/api/info" % PORT, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def _tail_log(lines=25):
    try:
        with open(LOG, "r", encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:]).rstrip()
    except Exception:
        return ""


def _write_pid(path, pid):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(pid))
    except Exception:
        pass


def _start(cmd, log_path):
    with open(log_path, "a", encoding="utf-8") as logf:
        return subprocess.Popen(
            cmd,
            cwd=ROOT,
            stdout=logf,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=FLAGS,
            start_new_session=True,
        )


def main():
    python = _pick_python()
    print("STGM launcher")
    print("Python :", python)

    print("[1/4] Menghentikan server lama...")
    n = _stop_uvicorn()
    print("  %d proses uvicorn dihentikan" % n)
    if not _wait_port_free():
        print("GAGAL: port %d masih dipakai proses lain." % PORT)
        print("       Tutup aplikasi tersebut lalu jalankan ulang launcher.")
        return 1
    print("  port %d bebas" % PORT)

    print("[2/4] Menjalankan server (kode terbaru)...")
    proc = _start(
        [python, "-m", "uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", str(PORT)],
        LOG,
    )
    _write_pid(SERVER_PID, proc.pid)

    deadline = time.time() + 90
    ready = False
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        if _server_responds():
            ready = True
            break
        time.sleep(1.0)

    if not ready:
        if proc.poll() is not None:
            print("GAGAL: server berhenti (exit %s)." % proc.poll())
        else:
            print("GAGAL: server tidak merespons dalam 90 detik.")
        tail = _tail_log()
        if tail:
            print("--- 25 baris terakhir server.log ---")
            print(tail)
            print("------------------------------------")
        return 1

    print("  server siap, PID %d" % proc.pid)
    print("  log: %s" % LOG)

    print("[3/4] Merapikan watchdog (harus tepat satu)...")
    wd_killed = _stop_watchdogs()
    if wd_killed:
        print("  %d watchdog lama dihentikan" % wd_killed)
        time.sleep(1.0)
    if not os.path.exists(WD_SCRIPT):
        print("  (skrip watchdog tidak ditemukan, dilewati)")
    else:
        wd = _start([python, "-u", WD_SCRIPT], WD_LOG)
        _write_pid(WD_PID, wd.pid)
        time.sleep(1.0)
        if wd.poll() is None:
            print("  watchdog siap, PID %d" % wd.pid)
        else:
            print("  ! watchdog langsung berhenti, cek %s" % WD_LOG)

    print("[4/4] Selesai. Dashboard: http://127.0.0.1:%d" % PORT)
    print("      (muat ulang browser dengan Ctrl+F5 bila masih tampil versi lama)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
