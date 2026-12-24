"""Watchdog kamera STGM: auto-detect UUID stream berotasi & restart server.

Upstream jmlive.jasamarga.com sering mengganti UUID kamera -> stream mati
("menghubungkan terus", 502, body kosong). Script ini memantau kesehatan
kamera utama via proxy lokal tiap beberapa detik. Jika gagal terus:
-        scrape halaman Binamarga,
-        ambil UUID terbaru untuk label kamera,
-        update data/cameras.json,
-        restart uvicorn otomatis.

Usage:
  python scripts/watchdog_uuid.py           # jalankan loop (foreground)
  python scripts/watchdog_uuid.py --once    # cek 1x (debug), tidak restart
  python scripts/watchdog_uuid.py --force   # force rotate sekali (debug)
  python scripts/watchdog_uuid.py --stop    # hentikan watchdog bg (pid file)
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_FILE = os.path.join(ROOT, "data", "cameras.json")
ACTIVE_FILE = os.path.join(ROOT, "data", "active_camera.json")
LOG = os.path.join(ROOT, "data", "watchdog.log")
PID_FILE = os.path.join(ROOT, "data", "watchdog.pid")
DASH = "http://127.0.0.1:8000"
GID = 1113
MAIN_GID = 1113  # satu-satunya kamera yang UUID jmlive-nya bisa diputar ulang
LABEL = "KM 421 + 800 - A/B (GT. Manyaran)"
RUAS_PAGE = "https://binamarga.pu.go.id/contents/cctv_tol/?id_ruas=semarang-abc"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "application/vnd.apple.mpegurl, application/x-mpegURL, */*",
    "Referer": "https://binamarga.pu.go.id/",
    "Origin": "https://binamarga.pu.go.id",
    "Connection": "keep-alive",
}

CHECK_INTERVAL = 12.0   # detik antar cek kesehatan
MAX_FAILS = 3           # jumlah cek gagal beruntun sebelum rotasi
ROTATE_MIN_GAP = 120.0  # detik minimal antara dua restart otomatis

_CURRENT_NEW_LAST = None  # (uuid, ts) uuid terakhir yang ditulis watchdog
_LAST_ROTATED_AT = 0.0
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line)


def _pick_python():
    venv = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
    if os.path.exists(venv):
        try:
            # benar-benar uji interpreter + modul inti server; .venv rusak
            # (mis. menunjuk Python yang tak ada) mengembalikan returncode != 0
            r = subprocess.run(
                [venv, "-c", "import fastapi, uvicorn, cv2"],
                capture_output=True, timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0:
                return venv
        except Exception:
            pass
    return shutil.which("python") or sys.executable


def _current_uuid():
    """UUID yang sedang terpasang di cameras.json untuk LABEL."""
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    for r in data.get("ruas", []):
        for c in r.get("cameras", []):
            if c.get("label") == LABEL:
                m = _UUID_RE.search(c.get("stream", ""))
                return m.group(0) if m else None
    return None


def _update_cameras(new_uuid):
    """Ganti UUID stream untuk LABEL di cameras.json. Return bool."""
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log(f"GAGAL baca {DATA_FILE}: {e}")
        return False
    hit = 0
    for r in data.get("ruas", []):
        for c in r.get("cameras", []):
            if c.get("label") == LABEL:
                old = c.get("stream", "")
                new = re.sub(r"(hls/\d+/)[0-9a-f-]+(/index\.m3u8)", rf"\g<1>{new_uuid}\g<2>", old)
                if new == old:
                    log("POLA stream tidak dikenali, coba ganti UUID manual")
                    new = ("https://jmlive.jasamarga.com/hls/13/"
                           f"{new_uuid}/index.m3u8")
                c["stream"] = new
                hit += 1
    if not hit:
        log(f"LABEL '{LABEL}' tidak ditemukan di cameras.json")
        return False
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)
    log(f"cameras.json diupdate -> {new_uuid}")
    return True


def _active_gid():
    """gid kamera yang sedang dipilih di dashboard (default Manyaran)."""
    try:
        with open(ACTIVE_FILE, "r", encoding="utf-8") as f:
            gid = int((json.load(f) or {}).get("gid"))
        return gid
    except Exception:
        return MAIN_GID


def _probe_local():
    """Apakah proxy lokal bisa mendapat playlist yang sehat (>= 30 byte)."""
    try:
        r = requests.get(f"{DASH}/proxy/hls/{_active_gid()}.m3u8", timeout=15)
        return r.status_code == 200 and len(r.content) >= 30
    except Exception:
        return False


def _nearest_uuid():
    """Scrape halaman Binamarga, cari UUID terdekat dengan LABEL."""
    try:
        s = requests.Session()
        s.headers.update(HEADERS)
        s.get(RUAS_PAGE, timeout=25)  # set cookie PHPSESSID
        html = s.get(RUAS_PAGE, timeout=30).text
    except Exception as e:
        log(f"Scrape gagal: {e}")
        return None
    lab = html.find(LABEL)
    if lab < 0:
        # cari potongan label yang lebih pendek
        lab = html.find("GT. Manyaran")
    if lab < 0:
        log("Label tidak ditemukan di halaman Binamarga")
        return None
    hits = [(m.start(), m.group(0)) for m in _UUID_RE.finditer(html)]
    if not hits:
        return None
    uid = min(hits, key=lambda t: abs(t[0] - lab))[1]
    log(f"UUID terdekat label: {uid}")
    return uid


def _probe_upstream(uuid):
    """Bisakah playlist jmlive dengan uuid ini diputar (4x retry)."""
    url = f"https://jmlive.jasamarga.com/hls/13/{uuid}/index.m3u8"
    last = None
    for i in range(4):
        try:
            s = requests.Session()
            s.headers.update(HEADERS)
            s.get(RUAS_PAGE, timeout=25)
            r = s.get(url, timeout=20)
            if r.status_code == 200 and len(r.content) >= 30:
                return True
            last = f"status={r.status_code} bytes={len(r.content)}"
        except requests.RequestException as e:
            last = str(e)
        time.sleep(1.2)
    log(f"UUID {uuid} tidak hidup: {last}")
    return False


def _kill_uvicorn():
    ps = subprocess.run(
        [
            "powershell", "-NoProfile", "-Command",
            "(Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='python3.11.exe'\").Where({$_.CommandLine -match 'uvicorn' -and $_.CommandLine -match 'app.server'}) | Select-Object -ExpandProperty ProcessId",
        ],
        capture_output=True, text=True, timeout=40,
    )
    ids = [int(x) for x in ps.stdout.split() if x.strip().isdigit()]
    for pid in ids:
        if pid == os.getpid():
            continue
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, timeout=20)
            log(f"uvicorn {pid} dihentikan")
        except Exception as e:
            log(f"gagal stop {pid}: {e}")


def _wait_port_free(timeout=20.0, port=8000):
    """Tunggu port benar-benar bebas sebelum server baru dijalankan."""
    end = time.time() + timeout
    while time.time() < end:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.settimeout(0.5)
            busy = s.connect_ex(("127.0.0.1", port)) == 0
        except Exception:
            busy = False
        finally:
            s.close()
        if not busy:
            return True
        time.sleep(0.4)
    return False


def _restart_server():
    py = _pick_python()
    log(f"restart server (python={py})")
    _kill_uvicorn()
    if not _wait_port_free():
        log("port 8000 masih dipakai, restart dibatalkan")
        return
    flags = subprocess.CREATE_NO_WINDOW
    if hasattr(subprocess, "DETACHED_PROCESS"):
        flags |= subprocess.DETACHED_PROCESS
    logf = open(os.path.join(ROOT, "server.log"), "a", encoding="utf-8")
    proc = subprocess.Popen(
        [py, "-m", "uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", "8000"],
        cwd=ROOT, stdout=logf, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, creationflags=flags, start_new_session=True,
    )
    try:
        with open(os.path.join(ROOT, "data", "server.pid"), "w") as f:
            f.write(str(proc.pid))
    except Exception:
        pass
    log(f"server baru PID {proc.pid}")


def rotate_once(force=False):
    """Koreksi UUID bila diperlukan. Return True jika berubah."""
    global _LAST_ROTATED_AT
    active = _active_gid()
    if active != MAIN_GID and not force:
        log(f"kamera aktif gid={active} (bukan Manyaran) - rotasi UUID dilewati")
        return False
    now = time.time()
    if now - _LAST_ROTATED_AT < ROTATE_MIN_GAP and not force:
        log("rotasi minimal gap belum lewat, lewati")
        return False
    cur = _current_uuid()
    log(f"UUID saat ini di config: {cur}")
    new = _nearest_uuid()
    if not new:
        log("tidak dapat UUID baru, coba lagi nanti")
        return False
    if new == cur:
        log("UUID sama - upstream untuk sementara bermasalah, tidak restart")
        return False
    ok = _probe_upstream(new)
    if not ok and not force:
        log("UUID baru belum hidup, tunggu siklus berikutnya")
        return False
    if _update_cameras(new):
        _LAST_ROTATED_AT = time.time()
        _restart_server()
        log("rotasi UUID selesai")
        return True
    return False


def _other_watchdogs():
    """PID watchdog lain yang masih hidup (selain proses ini).

    Dua watchdog sekaligus bisa saling memicu restart server. Kalau sudah ada
    satu, proses baru ini berhenti saja.
    """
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
        raw = (ps.stdout or "").strip()
        data = json.loads(raw) if raw else []
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    out = []
    for item in data:
        try:
            pid = int(item.get("ProcessId"))
        except (TypeError, ValueError):
            continue
        cmd = str(item.get("CommandLine") or "").lower()
        if pid != os.getpid() and "watchdog_uuid.py" in cmd:
            out.append(pid)
    return out


def run_forever():
    others = _other_watchdogs()
    if others:
        log("watchdog lain sudah berjalan (PID %s) - proses ini berhenti"
            % ", ".join(str(p) for p in others))
        return
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))
    fails = 0
    log(f"watchdog mulai: kamera aktif gid={_active_gid()}, target rotasi UUID gid={MAIN_GID}")
    while True:
        try:
            healthy = _probe_local()
            if healthy:
                if fails:
                    fails = 0
                    log("stream sehat - reset counter")
                time.sleep(CHECK_INTERVAL)
                continue
            fails += 1
            log(f"stream gagal ({fails}/{MAX_FAILS})")
            if fails >= MAX_FAILS:
                fails = 0
                rotate_once()
        except Exception as e:
            log(f"error loop: {e}")
        time.sleep(CHECK_INTERVAL)


def _stop():
    if not os.path.exists(PID_FILE):
        log("tidak ada pid file watchdog")
        return
    with open(PID_FILE) as f:
        pid = int(f.read().strip() or 0)
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        log(f"watchdog {pid} dihentikan")
    try:
        os.remove(PID_FILE)
    except OSError:
        pass


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--stop" in args:
        _stop()
    elif "--once" in args:
        print("cek 1x:", "sehat" if _probe_local() else "bermasalah")
    elif "--force" in args:
        rotate_once(force=True)
    else:
        run_forever()