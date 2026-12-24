#!/usr/bin/env python
"""Jalankan pipeline AI STGM langsung lewat Python (tanpa web/dashboard).

Script ini memakai mesin yang sama dengan dashboard (`app/ai_engine.py`):
YOLOv8 + ByteTrack + ROI + counting line + auto day/night. Tidak perlu
menjalankan uvicorn / membuka browser.

Contoh pemakaian (dari folder STGM):

  python scripts/run_ai.py                       # live GT Manyaran, auto day/night, window
  python scripts/run_ai.py --headless            # tanpa window, hanya log
  python scripts/run_ai.py --model day           # paksa model siang
  python scripts/run_ai.py --model night         # paksa model malam
  python scripts/run_ai.py --camera stikubank    # kamera lain (cari label)
  python scripts/run_ai.py --source 0            # webcam laptop
  python scripts/run_ai.py --source video.mp4 --no-roi --no-line
  python scripts/run_ai.py --headless --duration 60 --record out.mp4
  python scripts/run_ai.py --list-models
  python scripts/run_ai.py --list-cameras manyaran

Tekan q / ESC di window untuk berhenti, atau Ctrl+C di terminal.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import cv2
import numpy as np
import requests

import app.ai_engine as ai_engine
from app.ai_engine import AIEngine
from app.overlay import COLORS, annotate

DATA_FILE = os.path.join(BASE_DIR, "data", "cameras.json")
ROI_FILE = os.path.join(BASE_DIR, "data", "roi.json")
LINE_FILE = os.path.join(BASE_DIR, "data", "countline.json")
MODEL_DIR = os.path.join(BASE_DIR, "models")
DEFAULT_GID = 1113  # KM 421 + 800 - A/B (GT. Manyaran)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "application/vnd.apple.mpegurl, application/x-mpegURL, */*",
    "Referer": "https://binamarga.pu.go.id/",
    "Origin": "https://binamarga.pu.go.id",
    "Connection": "keep-alive",
}

# ---------------------------------------------------------------------------
# util JSON
# ---------------------------------------------------------------------------
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def build_registry(data):
    """Sama seperti server: gid berurutan untuk semua kamera di cameras.json."""
    reg = {}
    gid = 0
    for r in (data or {}).get("ruas", []):
        for idx, c in enumerate(r.get("cameras", []) or []):
            reg[gid] = {
                "ruas": r.get("name", ""),
                "idx": idx,
                "label": c.get("label", ""),
                "stream": c.get("stream", ""),
            }
            gid += 1
    return reg


class CameraResolver:
    """Resolve gid -> stream dan ikuti rotasi UUID (cameras.json berubah)."""

    def __init__(self, gid, query=None):
        self.gid = int(gid)
        self.query = (query or "").strip().lower() or None
        self.meta = {}
        self._reg = {}
        self._mtime = -1.0
        self.refresh(force=True)
        if self.query:
            self.gid = self._find(self.query)
            self.meta = self._reg.get(self.gid, {})

    def _find(self, q):
        for gid, cam in self._reg.items():
            hay = f"{cam.get('ruas', '')} {cam.get('label', '')}".lower()
            if q in hay:
                return gid
        raise SystemExit(f"[!] Kamera tidak ditemukan untuk pencarian: {self.query!r}")

    def refresh(self, force=False):
        try:
            mt = os.path.getmtime(DATA_FILE)
        except OSError:
            mt = 0.0
        if not force and mt == self._mtime and self._reg:
            return
        self._reg = build_registry(load_json(DATA_FILE, {"ruas": []}))
        self._mtime = mt
        self.meta = self._reg.get(self.gid, {})

    def stream(self, gid=None):
        self.refresh()
        return (self._reg.get(gid if gid is not None else self.gid) or {}).get("stream", "")


# ---------------------------------------------------------------------------
# fetch HLS (jmlive butuh Referer + cookie PHPSESSID)
# ---------------------------------------------------------------------------
def make_fetch():
    lock = threading.Lock()
    state = {"sess": None, "at": 0.0}

    def _headers(url):
        h = dict(HEADERS)
        if "jmlive.jasamarga.com" in url:
            h["Referer"] = "https://binamarga.pu.go.id/"
        return h

    def _session():
        with lock:
            now = time.time()
            if state["sess"] is not None and (now - state["at"]) < 60.0:
                return state["sess"]
            s = requests.Session()
            s.headers.update(HEADERS)
            try:
                s.get("https://binamarga.pu.go.id/contents/cctv_tol/?id_ruas=semarang-abc",
                      timeout=8)
            except Exception:
                pass
            state["sess"] = s
            state["at"] = now
            return s

    def fetch(url, stream=False):
        if "jmlive.jasamarga.com" in url:
            last = None
            for _ in range(2):
                sess = _session()
                try:
                    resp = sess.get(url, headers=_headers(url), stream=stream, timeout=(4, 6))
                except requests.RequestException as e:
                    last, resp = e, None
                if resp is not None and resp.status_code == 200 and (stream or len(resp.content) > 0):
                    return resp
                last = resp
                with lock:
                    state["sess"] = None  # paksa refresh cookie
                time.sleep(1.0)
            if isinstance(last, Exception):
                raise RuntimeError(f"Upstream unreachable {url} ({last})")
            code = getattr(last, "status_code", "?")
            raise RuntimeError(f"Upstream returned {code} for {url}")

        resp = requests.get(url, headers=_headers(url), stream=stream, timeout=20)
        if resp.status_code != 200:
            raise RuntimeError(f"Upstream returned {resp.status_code} for {url}")
        return resp

    return fetch


# ---------------------------------------------------------------------------
# model discovery (mirror app/server.py)
# ---------------------------------------------------------------------------
def model_label(rel):
    rel = rel.replace("\\", "/")
    parts = rel.split("/")
    if parts[-1].lower() in ("best.pt", "last.pt") and len(parts) >= 3 and parts[-2] == "weights":
        return f"{parts[-3]} ({parts[-1][:-3]})"
    return parts[-1]


def discover_models():
    out, seen = [], set()
    if not os.path.isdir(MODEL_DIR):
        return out
    for name in sorted(os.listdir(MODEL_DIR)):
        p = os.path.join(MODEL_DIR, name)
        if os.path.isfile(p) and name.lower().endswith(".pt"):
            seen.add(os.path.normcase(p))
            out.append({"id": name, "label": model_label(name), "path": p})
    for name in sorted(os.listdir(MODEL_DIR)):
        sub = os.path.join(MODEL_DIR, name)
        wdir = os.path.join(sub, "weights")
        if not os.path.isdir(wdir):
            continue
        for w in ("best.pt", "last.pt"):
            p = os.path.join(wdir, w)
            if not os.path.isfile(p) or os.path.normcase(p) in seen:
                continue
            seen.add(os.path.normcase(p))
            rel = os.path.relpath(p, MODEL_DIR).replace("\\", "/")
            out.append({"id": rel, "label": model_label(rel), "path": p})
    return out


def pick_day_night(models):
    def find(want):
        for m in models:
            if want in m["id"].lower().replace("/", " ") and m["id"].lower().endswith("/weights/best.pt"):
                return m
        return None

    day = find("day") or next((m for m in models if "train-45" in m["id"].lower()), None)
    night = find("night") or next((m for m in models if m is not day), None)
    return day, night


def resolve_model(arg, day, night, models):
    key = (arg or "").strip()
    low = key.lower()
    if low in ("auto", "otomatis"):
        return "auto", None
    if low in ("day", "siang"):
        if not day:
            raise SystemExit("[!] Model siang (train-45 day) tidak ditemukan di models/")
        return "single", day
    if low in ("night", "malam"):
        if not night:
            raise SystemExit("[!] Model malam (train-45 night) tidak ditemukan di models/")
        return "single", night
    if low.endswith(".pt"):
        p = key if os.path.isabs(key) else os.path.join(MODEL_DIR, key.replace("/", os.sep))
        if os.path.isfile(p):
            return "single", {"id": key, "label": model_label(key), "path": p}
    for m in models:
        if low in m["id"].lower() or low in m["label"].lower():
            return "single", m
    raise SystemExit(
        "[!] Model tidak dikenal: %r\n    Pilihan: auto | day | night | id/path .pt\n"
        "    Lihat daftar: python scripts/run_ai.py --list-models" % arg
    )


# ---------------------------------------------------------------------------
# viewer: window OpenCV atau MJPEG ke browser (untuk OpenCV build headless)
# ---------------------------------------------------------------------------
def gui_available():
    """Cek apakah build cv2 punya highgui (imshow) yang berfungsi."""
    try:
        cv2.namedWindow("__stgm_probe__", cv2.WINDOW_NORMAL)
        cv2.destroyWindow("__stgm_probe__")
        return True
    except Exception:
        try:
            cv2.destroyAllWindows()
        except Exception:
            pass
        return False


def safe_destroy_windows():
    try:
        cv2.destroyAllWindows()
    except Exception:
        pass


class MJPEGServer:
    """Stream frame overlay sebagai MJPEG, bisa ditonton di browser.

    Dipakai kalau OpenCV tidak punya GUI (opencv-python-headless). Browser
    hanya perlu membuka http://127.0.0.1:<port>/ dan tidak butuh dashboard.
    """

    def __init__(self, host="127.0.0.1", port=8081, quality=80):
        self.host = host
        self.port = int(port)
        self.quality = int(quality)
        self._jpeg = None
        self._seq = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path in ("/", "/index.html"):
                    body = (
                        "<!doctype html><html><head><meta charset='utf-8'>"
                        "<title>STGM AI - Direct Python</title>"
                        "<style>body{background:#0b1220;color:#cbd5e1;font-family:system-ui;"
                        "margin:0;padding:16px}img{max-width:100%;height:auto;border-radius:8px}"
                        "code{color:#7dd3fc}</style></head><body>"
                        "<h3>STGM AI - Direct Python</h3>"
                        "<p>Overlay live (YOLO + ByteTrack). Tutup tab ini untuk berhenti menonton.</p>"
                        f"<img src='/stream.mjpg?ts={int(time.time())}'>"
                        "</body></html>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if path in ("/stream.mjpg", "/video"):
                    self.send_response(200)
                    self.send_header("Age", "0")
                    self.send_header("Cache-Control", "no-cache, private")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.end_headers()
                    last = -1
                    try:
                        while not outer._stop.is_set():
                            with outer._cond:
                                if outer._seq == last:
                                    outer._cond.wait(timeout=1.0)
                                seq, jpg = outer._seq, outer._jpeg
                            if jpg is None or seq == last:
                                continue
                            last = seq
                            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n")
                            self.wfile.write(b"Content-Length: " + str(len(jpg)).encode() + b"\r\n\r\n")
                            self.wfile.write(jpg)
                            self.wfile.write(b"\r\n")
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        kwargs={"poll_interval": 0.2},
                                        name="mjpeg-server", daemon=True)

    @property
    def url(self):
        return f"http://{self.host}:{self.port}/"

    def start(self):
        self._thread.start()
        return self.url

    def update(self, img):
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), self.quality])
        if not ok:
            return
        with self._cond:
            self._jpeg = buf.tobytes()
            self._seq += 1
            self._cond.notify_all()

    def stop(self):
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# feeder untuk file video / webcam (engine tetap memakai ByteTrack + ROI)
# ---------------------------------------------------------------------------
def start_feeder(engine, source, stop_event):
    def run():
        cap_src = int(source) if str(source).isdigit() else source
        cap = cv2.VideoCapture(cap_src)
        if not cap.isOpened():
            print(f"[!] Gagal membuka source: {source}", flush=True)
            engine._last_upstream_error = f"gagal buka source {source}"
            return
        is_file = isinstance(cap_src, str) and os.path.isfile(str(cap_src))
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        if not (0 < fps <= 120):
            fps = 25.0
        dt = 1.0 / fps
        nxt = time.time()
        print(f"[i] Source lokal: {source} ({fps:.1f} fps)", flush=True)
        try:
            while not stop_event.is_set():
                ok, frame = cap.read()
                if not ok:
                    if is_file:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        continue
                    time.sleep(0.5)
                    continue
                engine.push_frame(frame)
                engine._last_upstream_error = None
                nxt += dt
                wait = nxt - time.time()
                if wait > 0:
                    time.sleep(wait)
                elif wait < -1.0:
                    nxt = time.time()
        finally:
            cap.release()

    t = threading.Thread(target=run, name="source-feeder", daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------------------
# render overlay + HUD (implementasi di app/overlay.py, dipakai juga dashboard)
# ---------------------------------------------------------------------------


def format_stats(snap):
    mode = snap.get("mode") or "single"
    if mode == "auto":
        model = f"auto:{snap.get('auto_regime')}:{snap.get('auto_model_label')}"
    else:
        model = os.path.basename(str(snap.get("model_rel") or snap.get("model_path") or "?"))
    classes = snap.get("classes") or {}
    cls_txt = " ".join(f"{k}={v}" for k, v in classes.items()) or "-"
    return (
        f"fps={snap.get('fps')} proc={snap.get('proc_fps')} "
        f"total={snap.get('total', 0)} aktif={snap.get('active', 0)} "
        f"gate={snap.get('gate_count', 0)}/{snap.get('gate_big_count', 0)} "
        f"q={snap.get('queue')} drop={snap.get('buf_drops')} "
        f"| {cls_txt} | {model} | {snap.get('model_device') or snap.get('device')}"
    )


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Jalankan AI STGM (YOLO + ByteTrack) langsung dari Python tanpa web.")
    p.add_argument("--gid", type=int, default=DEFAULT_GID, help="id kamera global (default 1113)")
    p.add_argument("--camera", default=None, help="cari kamera dari potongan label/ruas")
    p.add_argument("--source", default=None,
                   help="override: URL .m3u8 / file video / index webcam (mis. 0)")
    p.add_argument("--model", default="auto",
                   help="auto (default) | day | night | id/path .pt")
    p.add_argument("--dps", type=float, default=13.0, help="target frame diproses per detik")
    p.add_argument("--conf", type=float, default=None, help="override confidence (default 0.14)")
    p.add_argument("--imgsz", type=int, default=None, help="override ukuran inferensi (default 640)")
    p.add_argument("--frames-per-seg", type=int, default=None,
                   help="frame diproses per segmen HLS (default 32)")
    p.add_argument("--no-roi", action="store_true", help="matikan filter ROI")
    p.add_argument("--no-line", action="store_true", help="matikan counting line")
    p.add_argument("--headless", action="store_true", help="tanpa window OpenCV")
    p.add_argument("--low-latency", action="store_true",
                   help="delay minimum (buang backlog segmen; tampilan bisa terasa patah-patah)")
    p.add_argument("--buffer", type=int, default=112,
                   help="cadangan frame mode halus (default 112 ~ 7 dtk)")
    p.add_argument("--mjpeg", action="store_true",
                   help="stream overlay ke browser (http://127.0.0.1:8081)")
    p.add_argument("--mjpeg-port", type=int, default=8081, help="port MJPEG (default 8081)")
    p.add_argument("--scale", type=float, default=1.5, help="skala window (default 1.5)")
    p.add_argument("--record", default=None, help="simpan video overlay ke file .mp4")
    p.add_argument("--duration", type=float, default=0.0, help="berhenti otomatis setelah N detik")
    p.add_argument("--print-every", type=float, default=2.0, help="interval log statistik (detik)")
    p.add_argument("--list-models", action="store_true", help="tampilkan model lalu keluar")
    p.add_argument("--list-cameras", default=None, help="cari kamera lalu keluar")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    models = discover_models()
    day, night = pick_day_night(models)

    if args.list_models:
        print("Model di models/:")
        for m in models:
            print(f"  - {m['id']}  ({m['label']})")
        if not models:
            print("  (kosong)")
        return 0

    if args.list_cameras is not None:
        reg = build_registry(load_json(DATA_FILE, {"ruas": []}))
        q = args.list_cameras.strip().lower()
        hits = [(gid, c) for gid, c in reg.items()
                if q in f"{c.get('ruas', '')} {c.get('label', '')}".lower()]
        if not hits:
            print(f"Tidak ada kamera yang cocok dengan {args.list_cameras!r}")
            return 1
        print(f"{len(hits)} kamera cocok:")
        for gid, c in hits[:40]:
            print(f"  gid={gid:4d}  {c['ruas']}  |  {c['label']}")
        if len(hits) > 40:
            print(f"  ... dan {len(hits) - 40} lainnya")
        return 0

    if args.conf is not None:
        ai_engine._CONF = max(0.01, float(args.conf))
    if args.imgsz is not None:
        ai_engine._IMGSZ = int(args.imgsz)
    if args.frames_per_seg is not None:
        ai_engine._FRAMES_PER_SEG = max(1, int(args.frames_per_seg))

    # ---- sumber video ----
    source = args.source
    feeder_mode = False
    if source:
        is_url = source.startswith("http://") or source.startswith("https://")
        if not is_url:
            feeder_mode = True
        resolver = None
        if is_url:
            class _Fixed:
                def __init__(self, url):
                    self.url = url
                    self.meta = {"ruas": "-", "label": "custom source", "stream": url}

                def stream(self, gid=None):
                    return self.url

            resolver = _Fixed(source)
        print(f"[i] Source override: {source} ({'feeder' if feeder_mode else 'HLS'})", flush=True)
    else:
        resolver = CameraResolver(args.gid, args.camera)

    if resolver is not None:
        cam = resolver.meta or {}
        print(f"[i] Kamera gid={resolver.gid}: {cam.get('ruas', '?')} | {cam.get('label', '?')}", flush=True)
        print(f"[i] Stream: {resolver.stream()}", flush=True)

    # ---- model ----
    kind, chosen = resolve_model(args.model, day, night, models)
    if kind == "auto":
        if not day or not night:
            raise SystemExit("[!] Mode auto butuh model day & night di models/")
        initial = day["path"]
        print(f"[i] Model: AUTO day/night -> {day['id']} + {night['id']}", flush=True)
    else:
        initial = chosen["path"]
        print(f"[i] Model: {chosen['id']} ({chosen['label']})", flush=True)

    fetch = make_fetch()
    if not args.low_latency:
        # cadangan ~7 dtk (3 segmen) supaya halus walau upstream sesekali lambat
        ai_engine._FRAME_QUEUE = max(32, int(args.buffer or 112))
    if feeder_mode:
        engine = AIEngine(model_path=initial, fetch_fn=fetch,
                          stream_url_fn=lambda gid: "", gid=args.gid, target_dps=args.dps)
    else:
        engine = AIEngine(model_path=initial, fetch_fn=fetch,
                          stream_url_fn=resolver.stream, gid=resolver.gid, target_dps=args.dps)
    engine.continuous = False  # mode segmen: paling stabil untuk jmlive
    engine.buffer_ahead = (not args.low_latency) and not feeder_mode
    print(f"[i] Buffer: {'ahead (tampilan halus)' if engine.buffer_ahead else 'low-latency'}", flush=True)

    # ---- ROI & counting line dari dashboard ----
    roi = (load_json(ROI_FILE, {}) or {}).get(str(engine.gid), {})
    engine.set_roi(roi.get("points", []), bool(roi.get("enabled", False)) and not args.no_roi)
    line = (load_json(LINE_FILE, {}) or {}).get(str(engine.gid), {})
    engine.set_line(line.get("points", []), bool(line.get("enabled", False)) and not args.no_line,
                    bool(line.get("flip", False)))
    print(f"[i] ROI={'on' if engine._roi_enabled else 'off'} "
          f"line={'on' if engine._line_enabled else 'off'}", flush=True)

    # ---- aktifkan model / mode auto sebelum start ----
    if kind == "auto":
        engine.configure_auto(day["path"], night["path"],
                             day_label=day["label"], night_label=night["label"],
                             day_id=day["id"], night_id=night["id"])
        res = engine.enable_auto()
        if not res.get("ok"):
            raise SystemExit(f"[!] Gagal mengaktifkan auto: {res.get('error')}")
        print(f"[i] Auto aktif: regime={engine.auto_regime} ({engine.auto_reason})", flush=True)
    else:
        res = engine.reload_model(initial)
        if not res.get("ok"):
            raise SystemExit(f"[!] Gagal memuat model: {res.get('error')}")

    print(f"[i] Device: {engine.device} | torch: ", end="", flush=True)
    try:
        import torch
        print(f"{torch.__version__} cu{getattr(torch.version, 'cuda', None)} | "
              f"CUDA={torch.cuda.is_available()} | "
              f"{torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU'}", flush=True)
    except Exception as e:
        print(f"({e})", flush=True)

    # Peringatan: web server + script ini = 2 proses torch (RAM/VRAM dobel).
    try:
        import requests as _rq
        _rq.get("http://127.0.0.1:8000/api/ai/status", timeout=1.0)
        print("[!] Web server (port 8000) masih jalan. Menjalankan keduanya butuh RAM/VRAM "
              "ekstra; jika muncul error alokasi memori, matikan web server dulu.", flush=True)
    except Exception:
        pass

    # ---- start engine + feeder ----
    stop_feeder = threading.Event()
    feeder = None
    engine.start()
    if feeder_mode:
        feeder = start_feeder(engine, source, stop_feeder)

    view = not args.headless
    if view and not gui_available():
        print("[!] OpenCV ini build headless (imshow tidak tersedia).", flush=True)
        view = False
        if not args.mjpeg:
            args.mjpeg = True
            print(f"[i] Fallback: stream overlay ke browser di "
                  f"http://127.0.0.1:{args.mjpeg_port}/", flush=True)
        print("[i] Alternatif lain: --record out.mp4 (simpan video) atau --headless.", flush=True)
    if view:
        print("[i] Window aktif - tekan q atau ESC untuk berhenti.", flush=True)

    mjpeg = None
    if args.mjpeg:
        try:
            mjpeg = MJPEGServer(port=args.mjpeg_port)
            url = mjpeg.start()
            print(f"[i] Buka di browser: {url}  (Ctrl+C untuk berhenti)", flush=True)
        except OSError as e:
            mjpeg = None
            print(f"[!] Gagal membuka MJPEG port {args.mjpeg_port}: {e}", flush=True)

    need_img = view or bool(args.record) or mjpeg is not None
    print("[i] Menunggu frame pertama...", flush=True)

    writer = None
    t0 = time.time()
    last_print = 0.0
    last_snap = {}
    last_frame_obj = None
    cached_img = None
    frames_shown = 0
    try:
        while True:
            now = time.time()
            if args.duration and (now - t0) >= args.duration:
                break

            snap = engine.status() or {}
            last_snap = snap
            frame = engine._frame

            # hanya render/encode saat ada frame baru (hemat CPU, tidak dobel)
            if frame is not None and frame is not last_frame_obj:
                last_frame_obj = frame
                if need_img:
                    cached_img = annotate(frame, snap, scale=args.scale if view else 1.0)
                    frames_shown += 1
                    if mjpeg is not None:
                        mjpeg.update(cached_img)
                    if args.record:
                        if writer is None:
                            h, w = cached_img.shape[:2]
                            fps_out = max(5.0, min(30.0, float(args.dps or 13.0)))
                            writer = cv2.VideoWriter(args.record,
                                                     cv2.VideoWriter_fourcc(*"mp4v"),
                                                     fps_out, (w, h))
                            print(f"[i] Merekam overlay ke {args.record} ({fps_out:.0f} fps)", flush=True)
                        writer.write(cached_img)

            img = cached_img
            if view and img is not None:
                try:
                    cv2.imshow("STGM AI - Direct Python", img)
                    key = cv2.waitKey(1) & 0xFF
                    if key in (27, ord("q"), ord("Q")):
                        break
                except cv2.error as e:
                    print(f"[!] Window OpenCV tidak tersedia ({e}); lanjut tanpa window.", flush=True)
                    view = False
                    safe_destroy_windows()

            if (now - last_print) >= max(0.5, args.print_every):
                last_print = now
                if snap.get("online"):
                    print(f"[{time.strftime('%H:%M:%S')}] {format_stats(snap)}", flush=True)
                else:
                    print(f"[{time.strftime('%H:%M:%S')}] menunggu model/stream... "
                          f"err={snap.get('error')} upstream={snap.get('upstream')}", flush=True)

            time.sleep(0.02 if (view or mjpeg is not None) else 0.1)
    except KeyboardInterrupt:
        print("\n[i] Dihentikan oleh pengguna.", flush=True)
    finally:
        stop_feeder.set()
        if feeder is not None:
            feeder.join(timeout=3)
        engine.stop()
        if writer is not None:
            writer.release()
        if mjpeg is not None:
            mjpeg.stop()
        safe_destroy_windows()

    snap = last_snap or {}
    print("[i] Ringkasan akhir: " + format_stats(snap), flush=True)
    if snap.get("error"):
        print(f"[!] Error terakhir: {snap['error']}", flush=True)
    if snap.get("upstream"):
        print(f"[!] Upstream terakhir: {snap['upstream']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
