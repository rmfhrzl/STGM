"""Backend FastAPI untuk dashboard Smart Toll Gate Monitoring.

Menyajikan daftar kamera CCTV dan mem-proxy stream HLS (m3u8 + segmen TS)
agar dapat diputar langsung di browser tanpa terkendala CORS.
"""
import asyncio
import glob
import json
import os
import re
import shutil
import socket
import statistics
import threading
import time
import urllib.parse
import uuid

from contextlib import asynccontextmanager

from fastapi import FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from app.ai_engine import AIEngine
from app.esp_gate import EspGate
from app.perf_video import PerfVideoSession

try:
    import cv2
except ImportError:
    cv2 = None

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_FILE = os.path.join(BASE_DIR, "data", "cameras.json")
ROI_FILE = os.path.join(BASE_DIR, "data", "roi.json")
LINE_FILE = os.path.join(BASE_DIR, "data", "countline.json")
MODEL_DIR = os.path.join(BASE_DIR, "models")
AI_CONFIG_FILE = os.path.join(BASE_DIR, "data", "ai_config.json")
ESP_CONFIG_FILE = os.path.join(BASE_DIR, "data", "esp.json")
BARRIER_RULE_FILE = os.path.join(BASE_DIR, "data", "barrier_rule.json")
ACTIVE_CAM_FILE = os.path.join(BASE_DIR, "data", "active_camera.json")
MODEL_FILE = os.path.join(MODEL_DIR, "yolov8s.pt")  # default; bisa diganti via dashboard/API
STATIC_DIR = os.path.join(BASE_DIR, "app", "static")
PERF_VIDEO_DIR = os.path.join(BASE_DIR, "data", "test_videos")
PERF_RESULT_DIR = os.path.join(BASE_DIR, "data", "perf_results")
PERF_SESSION_FILE = os.path.join(BASE_DIR, "data", "perf_sessions.json")
PERF_MAX_UPLOAD = 500 * 1024 * 1024  # 500 MB
PERF_VIDEO_EXTS = {".mp4", ".avi", ".mkv", ".mov", ".webm", ".m4v", ".ts", ".mpg", ".mpeg"}
for _perf_dir in (PERF_VIDEO_DIR, PERF_RESULT_DIR):
    os.makedirs(_perf_dir, exist_ok=True)
AI_GID = 1113  # kamera utama KM 421 + 800 - A/B (GT. Manyaran)
AI_TARGET_DPS = 13.7  # sumber ~13,7 fps (EXTINF 2,3 dtk / 32 frame); pacing ikut sumber


def _compute_build():
    """Stempel versi kode yang benar-benar sedang berjalan.

    Diambil dari mtime terbaru file backend/UI. Ditampilkan di dashboard
    ("Versi Dashboard") supaya mudah memastikan browser memuat kode terbaru.
    """
    newest, newest_path = 0.0, ""
    for base in (os.path.dirname(os.path.abspath(__file__)), STATIC_DIR):
        for dirpath, _dirs, files in os.walk(base):
            if "__pycache__" in dirpath:
                continue
            for name in files:
                if not name.endswith((".py", ".html", ".js", ".css")):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                if mtime > newest:
                    newest, newest_path = mtime, path
    if not newest:
        return {"id": "unknown", "at": 0, "file": ""}
    return {
        "id": time.strftime("%d-%m-%Y %H:%M:%S", time.localtime(newest)),
        "at": int(newest * 1000),
        "file": os.path.relpath(newest_path, BASE_DIR),
    }


APP_BUILD = _compute_build()
APP_STARTED_AT = time.time()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "application/vnd.apple.mpegurl, application/x-mpegURL, */*",
    "Referer": "https://binamarga.pu.go.id/",
    "Origin": "https://binamarga.pu.go.id",
    "Connection": "keep-alive",
}

app = FastAPI(title="Smart Toll Gate Monitoring", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _no_store_ui(request, call_next):
    """HTML & aset dashboard tidak boleh di-cache browser.

    Tanpa ini browser bisa memakai index.html/app.js/style.css lama walau
    server sudah di-restart dengan kode baru.
    """
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static/") or path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# REGISTRY & AI engine dibangun di bagian bawah modul (lihat helper _fetch),
# karena keduanya saling bergantung dengan fungsi yang didefinisikan di sana.


# --------------------------------------------------------------------------
# Global camera registry: assign a stable global id to every camera
# --------------------------------------------------------------------------
def _load_cameras():
    if not os.path.exists(DATA_FILE):
        return {"ruas": []}
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _build_registry():
    """Return dict: {global_id: {"ruas": name, "idx": idx, "label": ..., "stream": ...}}"""
    data = _load_cameras()
    reg = {}
    gid = 0
    for r in data["ruas"]:
        for ci, c in enumerate(r["cameras"]):
            reg[gid] = {
                "ruas": r["name"],
                "idx": ci,
                "label": c.get("label", ""),
                "stream": c["stream"],
            }
            gid += 1
    return reg


REGISTRY = _build_registry()

# Kamera yang bisa dipilih di dashboard (urutan tampil).
CAMERA_CHOICES = (
    "KM 421 + 800 - A/B (GT. Manyaran)",
    "ATP KM 67+200 B",
    "KM 02+000 A",
)


def _camera_choices():
    order = {label: i for i, label in enumerate(CAMERA_CHOICES)}
    items = []
    seen = set()
    for gid, cam in REGISTRY.items():
        label = cam["label"]
        if label in order and label not in seen:
            items.append({"id": gid, "label": label, "ruas": cam["ruas"]})
            seen.add(label)
    items.sort(key=lambda x: order.get(x["label"], 99))
    return items


def _load_active_gid():
    """Kamera terakhir yang dipilih, agar pilihan bertahan setelah restart."""
    try:
        with open(ACTIVE_CAM_FILE, "r", encoding="utf-8") as f:
            gid = int((json.load(f) or {}).get("gid"))
        if gid in REGISTRY:
            return gid
    except Exception:
        pass
    if AI_GID in REGISTRY:
        return AI_GID
    return next(iter(REGISTRY), 0)


def _save_active_gid(gid):
    try:
        tmp = ACTIVE_CAM_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"gid": int(gid)}, f)
        os.replace(tmp, ACTIVE_CAM_FILE)
    except Exception:
        pass


ACTIVE_GID = _load_active_gid()


# --------------------------------------------------------------------------
# Aturan palang otomatis berbasis kuota kendaraan besar
# --------------------------------------------------------------------------
BARRIER_RULE_DEFAULT = {"enabled": True, "window_min": 5.0, "min_big": 30}


def _load_barrier_rule():
    cfg = dict(BARRIER_RULE_DEFAULT)
    try:
        with open(BARRIER_RULE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        if "enabled" in data:
            cfg["enabled"] = bool(data["enabled"])
        if "window_min" in data:
            cfg["window_min"] = float(data["window_min"])
        if "min_big" in data:
            cfg["min_big"] = int(data["min_big"])
    except Exception:
        pass
    # jaga nilai tetap masuk akal walau file diedit manual
    cfg["window_min"] = min(1440.0, max(0.5, cfg["window_min"]))
    cfg["min_big"] = min(100000, max(1, cfg["min_big"]))
    return cfg


def _save_barrier_rule(cfg):
    try:
        tmp = BARRIER_RULE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, BARRIER_RULE_FILE)
    except Exception:
        pass


BARRIER_RULE = _load_barrier_rule()


def _load_roi():
    if not os.path.exists(ROI_FILE):
        return {}
    try:
        with open(ROI_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_roi(d):
    tmp = ROI_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ROI_FILE)


ROI = _load_roi()


def _load_line():
    if not os.path.exists(LINE_FILE):
        return {}
    try:
        with open(LINE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_line(d):
    tmp = LINE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, LINE_FILE)


LINE = _load_line()


# --------------------------------------------------------------------------
# AI model config & discovery (pilih model/dataset dari dashboard)
# --------------------------------------------------------------------------
def _load_ai_config():
    if not os.path.exists(AI_CONFIG_FILE):
        return {}
    try:
        with open(AI_CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_ai_config(d):
    tmp = AI_CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, AI_CONFIG_FILE)


AI_CONFIG = _load_ai_config()


def _model_label(rel):
    """Label ramah untuk model, mis. folder training -> nama folder."""
    rel = rel.replace("\\", "/")
    parts = rel.split("/")
    if parts[-1].lower() in ("best.pt", "last.pt") and len(parts) >= 3 and parts[-2] == "weights":
        return f"{parts[-3]} ({parts[-1][:-3]})"
    return parts[-1]


def _discover_models():
    """Scan models/ untuk .pt (langsung) dan */weights/{best,last}.pt."""
    out = []
    seen = set()
    if not os.path.isdir(MODEL_DIR):
        return out
    # file .pt langsung di models/
    try:
        for name in sorted(os.listdir(MODEL_DIR)):
            if name.lower().endswith(".pt"):
                p = os.path.join(MODEL_DIR, name)
                if os.path.isfile(p):
                    rel = name.replace("\\", "/")
                    seen.add(os.path.normcase(p))
                    out.append({"id": rel, "label": _model_label(rel), "rel": rel, "path": p})
    except Exception:
        pass
    # training run folders: */weights/best.pt, last.pt
    try:
        for name in sorted(os.listdir(MODEL_DIR)):
            sub = os.path.join(MODEL_DIR, name)
            if not os.path.isdir(sub):
                continue
            wdir = os.path.join(sub, "weights")
            if not os.path.isdir(wdir):
                continue
            for w in ("best.pt", "last.pt"):
                p = os.path.join(wdir, w)
                if os.path.isfile(p):
                    key = os.path.normcase(p)
                    if key in seen:
                        continue
                    seen.add(key)
                    rel = os.path.relpath(p, MODEL_DIR).replace("\\", "/")
                    out.append({"id": rel, "label": _model_label(rel), "rel": rel, "path": p})
    except Exception:
        pass
    return out


def _resolve_model_id(model_id):
    """Resolve id (rel path dari MODEL_DIR) -> absolute path aman, atau None."""
    if not model_id or not isinstance(model_id, str):
        return None
    # normalisasi & cegah path traversal
    rel = model_id.replace("/", os.sep).replace("\\", os.sep)
    abs_p = os.path.abspath(os.path.join(MODEL_DIR, rel))
    base = os.path.abspath(MODEL_DIR)
    try:
        common = os.path.commonpath([abs_p, base])
    except Exception:
        return None
    if os.path.normcase(common) != os.path.normcase(base):
        return None
    if not abs_p.lower().endswith(".pt") or not os.path.isfile(abs_p):
        return None
    return abs_p


def _find_ensemble_defaults():
    """Cari model day/night (train-45 ... best.pt) untuk mode ensemble."""
    want = [
        ("train-45 day STGM/weights/best.pt", "train-45 day STGM (best)"),
        ("train-45 night STGM/weights/best.pt", "train-45 night STGM (best)"),
    ]
    found = []
    for rel, label in want:
        p = _resolve_model_id(rel)
        if p:
            found.append({"path": p, "label": label, "id": rel})
    # fallback: dua model "train-45 ... best.pt" apa pun
    if len(found) < 2:
        for m in _discover_models():
            if m["rel"].lower().endswith("/weights/best.pt") and "train-45" in m["rel"].lower():
                if not any(f["id"] == m["id"] for f in found):
                    found.append({"path": m["path"], "label": m["label"], "id": m["id"]})
        found = found[:2]
    return found


def _active_model_meta():
    mode = getattr(AI, "mode", "single")
    if mode == "ensemble":
        label = getattr(AI, "ensemble_label", "") or "Ensemble"
        return {"id": "ensemble:day-night", "label": label, "rel": label,
                "file": " + ".join(getattr(AI, "ensemble_models", []) or ["day", "night"]),
                "mode": "ensemble"}
    if mode == "auto":
        regime = getattr(AI, "auto_regime", "") or "auto"
        mlabel = getattr(AI, "_active_model_label", "") or regime
        label = f"Auto ({regime}): {mlabel}"
        active_path = getattr(AI, "model_path", None) or ""
        try:
            rel = os.path.relpath(active_path, MODEL_DIR).replace("\\", "/") if active_path else ""
        except Exception:
            rel = os.path.basename(active_path) if active_path else ""
        return {"id": "auto:day-night", "label": label, "rel": rel,
                "file": os.path.basename(active_path) if active_path else regime,
                "mode": "auto", "regime": regime}
    active_path = getattr(AI, "model_path", None) or MODEL_FILE
    try:
        rel = os.path.relpath(active_path, MODEL_DIR).replace("\\", "/")
    except Exception:
        rel = os.path.basename(active_path)
    return {"id": rel, "label": _model_label(rel), "rel": rel,
            "file": os.path.basename(active_path), "mode": "single"}


# --------------------------------------------------------------------------
# Pages & static
# --------------------------------------------------------------------------
@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/info")
def get_info():
    """Informasi server & IP LAN untuk akses dari perangkat lain."""
    return {
        "hostname": socket.gethostname(),
        "lan_ip": _get_lan_ip(),
        "port": 8000,
        "build": APP_BUILD,
        "pid": os.getpid(),
        "started_at": round(APP_STARTED_AT, 3),
        "urls": {
            "local": "http://127.0.0.1:8000",
            "lan": f"http://{_get_lan_ip()}:8000",
        },
    }


def _get_lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


@app.get("/api/ruas")
def get_ruas(q: str = None):
    """Daftar seluruh ruas tol beserta jumlah kamera."""
    data = _load_cameras()
    ruas = [{"name": r["name"], "total": len(r["cameras"])}
            for r in data["ruas"] if (not q or q.lower() in r["name"].lower())]
    return {"total_ruas": len(ruas), "ruas": ruas}


@app.get("/api/cameras")
def get_all_cameras():
    """Semua kamera dengan id global untuk seleksi."""
    out = [{"id": gid, "ruas": cam["ruas"], "label": cam["label"], "stream": cam["stream"]}
           for gid, cam in REGISTRY.items()]
    return {"total": len(out), "cameras": out}


@app.get("/api/cameras/choices")
def get_camera_choices():
    """Tiga pilihan CCTV yang tersedia di dashboard + kamera aktif."""
    return {"active": ACTIVE_GID, "choices": _camera_choices()}


@app.get("/api/cameras/{gid}")
def get_camera(gid: int):
    cam = REGISTRY.get(gid)
    if not cam:
        raise HTTPException(404, "Kamera tidak ditemukan")
    return {"id": gid, **cam}


@app.get("/api/camera/active")
def get_active_camera():
    cam = REGISTRY.get(ACTIVE_GID) or {}
    return {
        "id": ACTIVE_GID,
        "label": cam.get("label", ""),
        "ruas": cam.get("ruas", ""),
        "stream": cam.get("stream", ""),
    }


@app.post("/api/camera/active")
def set_active_camera(payload: dict):
    """Pilih kamera yang ditampilkan & dianalisis AI.

    Body: {gid: 15}. Engine AI dialihkan ke kamera tersebut; ROI, garis hitung,
    dan hitungan dimuat ulang sesuai kamera agar tidak tercampur.
    """
    global ACTIVE_GID
    if AI.perf_active():
        raise HTTPException(409, "Uji performa sedang berjalan. Tunggu selesai atau batalkan dulu.")
    try:
        gid = int((payload or {}).get("gid"))
    except (TypeError, ValueError):
        raise HTTPException(400, "gid tidak valid")
    if gid not in REGISTRY:
        raise HTTPException(404, "Kamera tidak ditemukan")
    if gid == ACTIVE_GID:
        return _ai_snapshot()

    AI.set_source(gid)
    r = ROI.get(str(gid)) or {}
    AI.set_roi(r.get("points", []), r.get("enabled", False))
    ln = LINE.get(str(gid)) or {}
    AI.set_line(ln.get("points", []), ln.get("enabled", False), ln.get("flip", False))
    ACTIVE_GID = gid
    _save_active_gid(gid)
    return _ai_snapshot()


# --------------------------------------------------------------------------
# HLS proxy
# --------------------------------------------------------------------------
@app.get("/proxy/hls/{gid}.m3u8")
def proxy_m3u8(gid: int):
    """Proxy m3u8 playlist untuk kamera dengan id global `gid`."""
    cam = REGISTRY.get(gid)
    if not cam:
        raise HTTPException(404, "Kamera tidak ditemukan")
    stream_url = cam["stream"]
    base = stream_url.rsplit("/", 1)[0]

    resp = _fetch(stream_url)
    body = resp.content.decode("utf-8", errors="ignore")

    # Upstream menulis #EXT-X-TARGETDURATION:10 padahal durasi segmen nyata
    # 1,7-2,4 dtk. hls.js memakai angka ini untuk live sync
    # (liveSyncDurationCount x TARGETDURATION), jadi 10 dtk membuat video
    # browser tertinggal ~10 dtk dari live. Koreksi ke durasi nyata.
    try:
        import math
        durs = [float(x) for x in re.findall(r"#EXTINF:([0-9.]+)", body)]
        if durs:
            td = max(1, int(math.ceil(max(durs))))
            body = re.sub(r"#EXT-X-TARGETDURATION:\d+",
                          f"#EXT-X-TARGETDURATION:{td}", body)
    except Exception:
        pass

    def _rewrite(match):
        rel = match.group(1).strip()
        if rel.startswith("http://") or rel.startswith("https://"):
            return rel
        if rel.startswith("/"):
            abs_url = f"{stream_url.rsplit('/',2)[0]}{rel}" if base else rel
        else:
            abs_url = f"{base}/{rel}"
        # route through our proxy: /proxy/hls/{gid}/<segment-relative-path>
        seg = rel.lstrip("/")
        return f"/proxy/hls/{gid}/{seg}"

    body = re.sub(r"([^\s\"']+\.ts[^\s\"']*)", _rewrite, body)

    return Response(
        content=body,
        headers={
            "Content-Type": "application/vnd.apple.mpegurl",
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache",
        },
    )


@app.get("/proxy/hls/{gid}/{rest:path}")
def proxy_segment(gid: int, rest: str):
    """Proxy segmen TS untuk kamera `gid`. `rest` = path segmen relatif."""
    cam = REGISTRY.get(gid)
    if not cam:
        raise HTTPException(404, "Kamera tidak ditemukan")
    base = cam["stream"].rsplit("/", 1)[0]
    seg_url = f"{base}/{rest}"

    resp = _fetch(seg_url, stream=True)
    return StreamingResponse(
        resp.iter_content(chunk_size=65536),
        media_type="video/mp2t",
        headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache"},
    )


@app.get("/video/{gid}.mjpeg")
def video_mjpeg(gid: int):
    """Stream MJPEG live dari CCTV (decode HLS segmen -> frame JPEG).

    Lebih andal untuk ditampilkan di dashboard daripada memutar HLS langsung
    di browser. Fondasi untuk pipeline YOLOv8 / ROI.
    """
    import time as _time

    cam = REGISTRY.get(gid)
    if not cam:
        raise HTTPException(404, "Kamera tidak ditemukan")
    stream_url = cam["stream"]
    base = stream_url.rsplit("/", 1)[0]

    try:
        import cv2
    except ImportError:
        raise HTTPException(500, "OpenCV belum terinstall")

    def _parse_playlist(body: str):
        """Extract list segmen (path relatif/absolut) dari m3u8."""
        segs = []
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("http://") or line.startswith("https://"):
                segs.append(line)
            elif line.startswith("/"):
                segs.append(f"{stream_url.rsplit('/', 2)[0]}{line}")
            else:
                segs.append(f"{base}/{line.lstrip('/')}")
        return segs

    import tempfile

    def gen_frames():
        last_media_seq = set()
        idle = 0
        while True:
            try:
                resp = _fetch(stream_url)
                segs = _parse_playlist(resp.content.decode("utf-8", errors="ignore"))
                if not segs:
                    _time.sleep(2)
                    continue
                # ambil beberapa segmen terakhir (2), proses yang belum diproses
                segs = segs[-4:]
                got_frame = False
                for seg_url in segs:
                    if seg_url in last_media_seq:
                        continue
                    sr = _fetch(seg_url)
                    content = sr.content
                    if not content:
                        continue
                    last_media_seq.add(seg_url)
                    if len(last_media_seq) > 40:
                        last_media_seq.clear()
                    with tempfile.NamedTemporaryFile(suffix=".ts", delete=False) as f:
                        f.write(content)
                        tmp = f.name
                    try:
                        cap = cv2.VideoCapture(tmp)
                        if not cap.isOpened():
                            continue
                        # ambil beberapa frame dari segmen utk smoothness
                        frames = []
                        while len(frames) < 3:
                            ok, frame = cap.read()
                            if not ok:
                                break
                            frames.append(frame)
                        cap.release()
                        for frame in frames:
                            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
                            if ok:
                                yield (
                                    b"--frame\r\n"
                                    b"Content-Type: image/jpeg\r\n"
                                    b"Content-Length: " + str(len(buf.tobytes())).encode() + b"\r\n\r\n"
                                    + buf.tobytes() + b"\r\n"
                                )
                                got_frame = True
                    except Exception:
                        pass
                    finally:
                        try:
                            os.unlink(tmp)
                        except Exception:
                            pass
                if got_frame:
                    idle = 0
                else:
                    idle += 1
                    _time.sleep(max(1, min(idle, 5)))
            except HTTPException:
                _time.sleep(2)
            except Exception:
                _time.sleep(2)

    return StreamingResponse(
        gen_frames(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*"},
    )


@app.get("/video/{gid}.ai.mjpg")
def video_ai_mjpeg(gid: int):
    """Stream MJPEG dari frame yang sudah diproses AI (bbox menyatu).

    Berbeda dengan `/video/{gid}.mjpeg` (decode HLS terpisah), stream ini
    memakai frame + deteksi dari engine YOLO yang sama, jadi video dan kotak
    deteksi selalu sinkron (satu jam). Dipakai dashboard lewat tombol
    "Stream AI".
    """
    if gid != ACTIVE_GID:
        raise HTTPException(404, "Stream AI hanya tersedia untuk kamera yang sedang dipilih")
    if cv2 is None:
        raise HTTPException(503, "OpenCV belum terinstall")
    AI_STREAM.add_client()

    def gen():
        try:
            yield from AI_STREAM.frames()
        finally:
            AI_STREAM.remove_client()

    return StreamingResponse(
        gen(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-cache, no-store",
            "Pragma": "no-cache",
            "Access-Control-Allow-Origin": "*",
        },
    )


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
import requests
import threading
import time as _time

# Session & cookie yang dibutuhkan upstream jmlive.jasamarga.com.
# Cookie PHPSESSID harus diambil dulu dari halaman cctv_tol Binamarga,
# lalu dipakai untuk semua request -> host lain tidak butuh ini.
_JM_LOCK = threading.Lock()
_JM_SESSION = None
_JM_SESSION_AT = 0.0
_JM_COOKIE_TTL = 300.0  # detik sebelum refresh cookie (refresh tidak perlu sering)
_JM_TLS = threading.local()
_JM_GEN = 0


def _jm_session():
    """Session per-thread: hindari rebutan connection pool saat unduh paralel."""
    s = getattr(_JM_TLS, "sess", None)
    gen = _JM_GEN
    if s is None:
        s = requests.Session()
        s.headers.update(HEADERS)
        _JM_TLS.sess = s
        _JM_TLS.gen = -1
    if getattr(_JM_TLS, "gen", -1) != gen:
        g = _JM_SESSION
        if g is not None:
            try:
                s.cookies.update(g.cookies)
            except Exception:
                pass
        _JM_TLS.gen = gen
    return s


def _resolve_headers(url: str):
    """Header tambahan khusus host jmlive (butuh Referer root Binamarga)."""
    h = dict(HEADERS)
    if "jmlive.jasamarga.com" in url:
        h["Referer"] = "https://binamarga.pu.go.id/"
    return h


def _ensure_jmlive_session():
    """Persiapkan session + cookie PHPSESSID untuk host jmlive.

    Pengambilan cookie dilakukan SETELAH lock dilepas: kalau halaman Binamarga
    lambat, request segmen paralel tidak ikut tertahan (dulu ini bisa membuat
    unduhan segmen >6 dtk dan video membeku).
    """
    global _JM_SESSION, _JM_SESSION_AT, _JM_GEN
    now = _time.time()
    s = _JM_SESSION
    if s is not None and (now - _JM_SESSION_AT) < _JM_COOKIE_TTL:
        return s
    with _JM_LOCK:
        now = _time.time()
        if _JM_SESSION is not None and (now - _JM_SESSION_AT) < _JM_COOKIE_TTL:
            return _JM_SESSION
        s = requests.Session()
        s.headers.update(HEADERS)
        _JM_SESSION = s
        _JM_SESSION_AT = now  # tandai dulu agar thread lain tidak ikut refresh
        _JM_GEN += 1
    try:
        s.get("https://binamarga.pu.go.id/contents/cctv_tol/?id_ruas=semarang-abc", timeout=6)
    except Exception:
        pass
    return s


def _fetch(url: str, stream: bool = False):
    if "jmlive.jasamarga.com" in url:
        # Host jmlive. di belakang load-balancer yang sering memberi 502/body
        # kosong. Timeout dibatasi ketat: lebih baik melewati satu segmen yang
        # macet daripada membekukan video beberapa detik/menit.
        is_seg = url.split("?")[0].endswith(".ts")
        timeout = 6 if is_seg else 8
        attempts = 1 if is_seg else 2
        last = None
        for attempt in range(attempts):
            _ensure_jmlive_session()
            sess = _jm_session()
            try:
                resp = sess.get(url, headers=_resolve_headers(url), stream=stream, timeout=timeout)
            except requests.RequestException as e:
                last = e
                resp = None
            ok = (resp is not None and resp.status_code == 200
                  and (stream or len(resp.content) > 0))
            if ok:
                return resp
            last = resp
            # 502/timeout = gangguan load-balancer, bukan cookie kedaluwarsa;
            # jangan buang session (memicu fetch cookie berulang yang memperlambat).
            if resp is not None and resp.status_code in (401, 403):
                with _JM_LOCK:
                    _JM_SESSION = None
            _time.sleep(0.4)
        detail = f"Upstream error for {url}"
        if last is not None:
            if isinstance(last, requests.RequestException):
                detail = f"Upstream unreachable {url} ({last})"
            else:
                detail = f"Upstream returned {last.status_code} for {url}"
        raise HTTPException(502, detail)

    resp = requests.get(url, headers=HEADERS, stream=stream, timeout=20)
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, f"Upstream error {url}")
    return resp


# --------------------------------------------------------------------------
# AI engine (YOLOv8 + tracking) - daemon thread di background
# --------------------------------------------------------------------------
# Pilih model awal: dari ai_config.json (dashboard) atau default yolov8s.pt
_init_model_id = (AI_CONFIG or {}).get("model_id")
_init_model_path = _resolve_model_id(_init_model_id) or MODEL_FILE
AI = AIEngine(
    model_path=_init_model_path,
    fetch_fn=_fetch,
    stream_url_fn=lambda gid: REGISTRY.get(gid, {}).get("stream"),
    gid=ACTIVE_GID,
    target_dps=AI_TARGET_DPS,
    proxy_url_fn=lambda gid: f"http://127.0.0.1:{os.environ.get('STGM_PORT', '8000')}/proxy/hls/{gid}.m3u8",
)
# Tampilan dashboard butuh halus: aktifkan buffer dua segmen + pacing sumber.
# Tanpa ini (low-latency) antrean frame terkuras tiap segmen -> video "ngadat".
AI.buffer_ahead = True

# Palang fisik (ESP32). IP diatur dari dashboard dan disimpan di data/esp.json.
ESP = EspGate(ESP_CONFIG_FILE)

_barrier_mon = {"stop": threading.Event(), "thread": None}


def _barrier_monitor():
    """Kirim perintah ke ESP32 setiap status palang berubah.

    Palang AI 'barrier=True' berarti harus tertutup (kendaraan besar), jadi
    perangkat menerima /close; saat kembali normal menerima /open. Pengiriman
    dilakukan di EspGate (thread sendiri) sehingga loop AI tidak pernah
    menunggu jaringan.
    """
    last = None
    while not _barrier_mon["stop"].is_set():
        try:
            barrier_now = bool(AI.status().get("barrier"))
            if last is not None and barrier_now != last:
                ESP.request("close" if barrier_now else "open")
            last = barrier_now
        except Exception:
            pass
        _barrier_mon["stop"].wait(0.25)


class _AiMjpegStream:
    """Encoder MJPEG dari frame AI (bbox/ROI/garis dibakar ke frame).

    Satu jam, satu decoder: yang tampil di browser persis frame yang diproses
    YOLO, jadi kotak deteksi tidak mungkin meleset dari kendaraan. Encoder
    berhenti sendiri kalau tidak ada penonton (hemat CPU).
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._jpeg = None
        self._seq = 0
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._clients = 0
        self._idle_timer = None

    # --- encoder ---
    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._stop.clear()
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="ai-mjpeg", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        with self._cond:
            self._cond.notify_all()

    def _run(self):
        last = None
        while not self._stop.is_set():
            frame = getattr(AI, "_frame", None)
            if frame is None or frame is last:
                self._stop.wait(0.01)
                continue
            last = frame
            try:
                from app.overlay import annotate
                img = annotate(frame, AI.status())
                ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
                if not ok:
                    continue
                data = buf.tobytes()
            except Exception:
                continue
            with self._cond:
                self._jpeg = data
                self._seq += 1
                self._cond.notify_all()

    # --- penonton ---
    def add_client(self):
        with self._lock:
            self._clients += 1
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        self.start()

    def remove_client(self):
        with self._lock:
            self._clients = max(0, self._clients - 1)
            if self._clients == 0:
                self._idle_timer = threading.Timer(15.0, self._stop_if_idle)
                self._idle_timer.daemon = True
                self._idle_timer.start()

    def _stop_if_idle(self):
        with self._lock:
            if self._clients > 0:
                return
        self.stop()

    @property
    def clients(self):
        with self._lock:
            return self._clients

    def frames(self, max_idle=12.0):
        """Hasilkan MJPEG.

        Berhenti sendiri bila tidak ada frame baru selama `max_idle` detik.
        Tanpa batas ini, browser yang menyambung ulang saat upstream mati akan
        menahan satu thread worker selamanya -> threadpool habis dan semua
        endpoint sync (termasuk halaman) berhenti merespons.
        """
        last = -1
        last_frame_at = _time.time()
        while not self._stop.is_set():
            with self._cond:
                if self._seq == last:
                    self._cond.wait(timeout=1.0)
                seq, jpg = self._seq, self._jpeg
            if jpg is None or seq == last:
                if _time.time() - last_frame_at > max_idle:
                    return
                continue
            last = seq
            last_frame_at = _time.time()
            yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                   + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")


AI_STREAM = _AiMjpegStream()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # terapkan ROI tersimpan untuk kamera utama sebelum engine mulai
    r = ROI.get(str(ACTIVE_GID)) or {}
    AI.set_roi(r.get("points", []), r.get("enabled", False))
    ln = LINE.get(str(ACTIVE_GID)) or {}
    AI.set_line(ln.get("points", []), ln.get("enabled", False), ln.get("flip", False))
    # aturan palang otomatis (kuota kendaraan besar per jendela waktu)
    AI.set_barrier_rule(enabled=BARRIER_RULE["enabled"],
                        window_min=BARRIER_RULE["window_min"],
                        min_big=BARRIER_RULE["min_big"])
    # aturan yang sama dipakai sesi rekaman (jendela memakai waktu video)
    PERF_SESSION.set_barrier_rule(enabled=BARRIER_RULE["enabled"],
                                  window_min=BARRIER_RULE["window_min"],
                                  min_big=BARRIER_RULE["min_big"])
    # Aktifkan AUTO day/night (1 model aktif, ByteTrack dipertahankan) jika day/night ada.
    # Hormati config eksplisit 'single' atau 'ensemble'.
    try:
        cfg = AI_CONFIG or {}
        mode_cfg = cfg.get("mode")
        defs = _find_ensemble_defaults()
        if mode_cfg == "single":
            if os.path.exists(AI.model_path):
                pass
        elif mode_cfg == "ensemble" and len(defs) >= 2:
            ens_items = []
            for mid in (cfg.get("ensemble_ids") or []):
                p = _resolve_model_id(mid)
                if p:
                    ens_items.append({"path": p, "label": _model_label(mid), "id": mid})
            if len(ens_items) < 2:
                ens_items = defs
            AI.reload_ensemble(ens_items, label="Ensemble: " + " + ".join(i["label"] for i in ens_items))
        elif len(defs) >= 2:
            # default/explicit auto -> auto day/night (ByteTrack)
            _configure_auto_engine()
        elif os.path.exists(AI.model_path):
            pass
    except Exception:
        pass
    # start engine (auto/ensemble set online di reload; single perlu model ada)
    if getattr(AI, "online", False) or os.path.exists(getattr(AI, "model_path", "") or ""):
        AI.start()
    # pantau transisi status palang -> perintah ke ESP32
    _barrier_mon["stop"].clear()
    _barrier_mon["thread"] = threading.Thread(
        target=_barrier_monitor, name="barrier-esp", daemon=True)
    _barrier_mon["thread"].start()
    yield
    _barrier_mon["stop"].set()
    AI.stop()
    ESP.stop()


app.router.lifespan_context = lifespan


def _ai_snapshot():
    st = AI.status()
    meta = _active_model_meta()
    st["model_file"] = meta["file"]
    st["model_id"] = meta["id"]
    st["model_label"] = meta["label"]
    st["mode"] = meta.get("mode") or st.get("mode") or "single"
    st["camera"] = {"id": ACTIVE_GID, "label": REGISTRY.get(ACTIVE_GID, {}).get("label", "")}
    st["esp"] = ESP.info()
    st["build"] = APP_BUILD
    return st


@app.get("/api/ai/status")
def get_ai_status():
    """Ringkasan status pipeline AI + statistik real-time terbaru."""
    return _ai_snapshot()


@app.post("/api/ai/reset")
def reset_ai_stats():
    """Reset semua hitungan statistik real-time di dashboard."""
    if AI.perf_active():
        raise HTTPException(409, "Uji performa sedang berjalan. Statistik live tidak diubah.")
    AI.reset_stats()
    return _ai_snapshot()


@app.post("/api/barrier/up")
def barrier_up():
    """Buka palang secara manual (palang naik)."""
    AI.set_barrier_manual(False)
    ESP.request("open")
    return _ai_snapshot()


@app.post("/api/barrier/down")
def barrier_down():
    """Tutup palang secara manual (palang turun)."""
    AI.set_barrier_manual(True)
    ESP.request("close")
    return _ai_snapshot()


@app.post("/api/barrier/mode")
def barrier_mode(payload: dict):
    """Pilih mode palang: {mode: "auto"|"manual"}.

    Mode otomatis: palang mengikuti deteksi kendaraan besar.
    Mode manual: status terakhir dikunci sampai operator menekan Naik/Turun.
    """
    mode = str((payload or {}).get("mode", "")).strip().lower()
    if mode not in ("auto", "manual"):
        raise HTTPException(400, "mode harus 'auto' atau 'manual'")
    try:
        AI.set_barrier_mode(mode)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # saat masuk manual, samakan perangkat dengan status yang sedang ditampilkan
    if mode == "manual":
        snap = AI.status()
        ESP.request("close" if snap.get("barrier") else "open")
    return _ai_snapshot()


@app.get("/api/barrier/rule")
def get_barrier_rule():
    """Aturan palang otomatis: kuota kendaraan besar per jendela waktu."""
    return {"config": dict(BARRIER_RULE), "status": AI.barrier_rule_info()}


@app.post("/api/barrier/rule")
def set_barrier_rule_endpoint(payload: dict):
    """Simpan aturan palang otomatis.

    Body: {enabled: true, window_min: 5, min_big: 30}. Kolom yang tidak
    dikirim dibiarkan seperti semula.
    """
    global BARRIER_RULE
    payload = payload or {}
    try:
        info = AI.set_barrier_rule(
            enabled=payload.get("enabled"),
            window_min=payload.get("window_min"),
            min_big=payload.get("min_big"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    BARRIER_RULE = {
        "enabled": bool(info["enabled"]),
        "window_min": float(info["window_min"]),
        "min_big": int(info["min_big"]),
    }
    _save_barrier_rule(BARRIER_RULE)
    # aturan yang sama langsung berlaku untuk sesi rekaman yang sedang dimuat
    try:
        PERF_SESSION.set_barrier_rule(
            enabled=BARRIER_RULE["enabled"],
            window_min=BARRIER_RULE["window_min"],
            min_big=BARRIER_RULE["min_big"],
        )
    except ValueError:
        pass
    return _ai_snapshot()


@app.get("/api/esp")
def get_esp():
    """Konfigurasi + status koneksi palang ESP32."""
    return ESP.info()


@app.post("/api/esp")
def set_esp(payload: dict):
    """Simpan IP ESP32 dari dashboard. Body: {ip: "...", enabled: true}."""
    payload = payload or {}
    try:
        info = ESP.configure(payload.get("ip", ""), payload.get("enabled", False))
    except ValueError as e:
        raise HTTPException(400, str(e))
    # aktifkan -> langsung samakan posisi palang fisik dengan status dashboard
    if info.get("active"):
        if _perf_playing():
            snap = PERF_SESSION.snapshot()
        else:
            snap = AI.status()
        ESP.request("close" if snap.get("barrier") else "open")
    return ESP.info()


@app.post("/api/esp/test")
def test_esp(payload: dict = None):
    """Uji koneksi ke ESP32 tanpa harus menyimpan IP lebih dulu."""
    ip = (payload or {}).get("ip") if payload else None
    try:
        return ESP.test(ip)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/ai/models")
def get_ai_models():
    """Daftar model/dataset (.pt) yang tersedia di folder models/ + model aktif."""
    models = _discover_models()
    # jangan kirim absolute path ke klien
    pub = [{"id": m["id"], "label": m["label"], "rel": m["rel"]} for m in models]
    active = _active_model_meta()
    ens_defaults = [{"id": m["id"], "label": m["label"]} for m in _find_ensemble_defaults()]
    return {"active": {"id": active["id"], "label": active["label"], "file": active["file"],
                       "mode": active.get("mode", "single")},
            "mode": getattr(AI, "mode", "single"),
            "ensemble_defaults": ens_defaults,
            "models": pub}


def _configure_auto_engine():
    """Konfigurasi AI engine untuk auto day/night (ByteTrack). Return (ok, info)."""
    defs = _find_ensemble_defaults()
    day = next((d for d in defs if "day" in d["id"].lower()), defs[0] if defs else None)
    night = next((d for d in defs if "night" in d["id"].lower()), defs[1] if len(defs) > 1 else None)
    if not day or not night:
        return False, "Model day/night tidak ditemukan"
    AI.configure_auto(day["path"], night["path"], day_label=day["label"], night_label=night["label"],
                      day_id=day["id"], night_id=night["id"])
    res = AI.enable_auto()
    if res.get("ok"):
        AI_CONFIG["mode"] = "auto"
        AI_CONFIG["auto_day_id"] = day["id"]
        AI_CONFIG["auto_night_id"] = night["id"]
        _save_ai_config(AI_CONFIG)
    return bool(res.get("ok")), res


@app.post("/api/ai/model")
def set_ai_model(payload: dict):
    """Ganti model aktif. Body: {id:"..."} (single), {mode:"ensemble"}, atau {mode:"auto"}."""
    if AI.perf_active():
        raise HTTPException(409, "Uji performa sedang berjalan. Model tidak boleh diganti.")
    payload = payload or {}
    mode = payload.get("mode")
    # mode auto day/night (1 model aktif + ByteTrack)
    if mode == "auto" or payload.get("auto") is True:
        ok, res = _configure_auto_engine()
        if not ok:
            err = res if isinstance(res, str) else (res or {}).get("error", "gagal aktifkan auto")
            raise HTTPException(500, err)
        if getattr(AI, "_thread", None) is None:
            try:
                AI.start()
            except Exception:
                pass
        meta = _active_model_meta()
        return {"ok": True, "active": {"id": meta["id"], "label": meta["label"], "file": meta["file"], "mode": "auto"},
                "auto": res}
    # mode ensemble (gabung day+night / ids yang diberikan)
    if mode == "ensemble" or payload.get("ensemble") is True:
        ids = payload.get("ids") or []
        items = []
        for mid in ids:
            p = _resolve_model_id(mid)
            if p:
                items.append({"path": p, "label": _model_label(mid), "id": mid})
        if not items:
            items = _find_ensemble_defaults()
        if not items:
            raise HTTPException(400, "Tidak ditemukan model day/night untuk ensemble")
        result = AI.reload_ensemble(items, label="Ensemble: " + " + ".join(i["label"] for i in items))
        if not result.get("ok"):
            raise HTTPException(500, result.get("error", "gagal memuat ensemble"))
        AI_CONFIG["mode"] = "ensemble"
        AI_CONFIG["ensemble_ids"] = [i.get("id") or os.path.relpath(i["path"], MODEL_DIR).replace("\\", "/") for i in items]
        _save_ai_config(AI_CONFIG)
        if getattr(AI, "_thread", None) is None:
            try:
                AI.start()
            except Exception:
                pass
        meta = _active_model_meta()
        return {"ok": True, "active": {"id": meta["id"], "label": meta["label"], "file": meta["file"], "mode": "ensemble"},
                "ensemble": result}
    # mode single
    model_id = payload.get("id") or payload.get("rel")
    abs_path = _resolve_model_id(model_id)
    if not abs_path:
        raise HTTPException(400, f"Model tidak ditemukan/invalid: {model_id}")
    result = AI.reload_model(abs_path)
    if not result.get("ok"):
        raise HTTPException(500, result.get("error", "gagal memuat model"))
    AI_CONFIG["mode"] = "single"
    AI_CONFIG["model_id"] = os.path.relpath(abs_path, MODEL_DIR).replace("\\", "/")
    _save_ai_config(AI_CONFIG)
    # pastikan thread jalan jika sebelumnya belum start (mis. model awal tidak ada)
    if getattr(AI, "_thread", None) is None and os.path.exists(AI.model_path):
        try:
            AI.start()
        except Exception:
            pass
    meta = _active_model_meta()
    return {"ok": True, "active": {"id": meta["id"], "label": meta["label"], "file": meta["file"], "mode": "single"}}


@app.get("/api/roi/{gid}")
def get_roi(gid: int):
    """Poligon ROI (area jalan) untuk kamera `gid`, koordinat ternormalisasi 0..1."""
    r = ROI.get(str(gid)) or {}
    return {"gid": gid, "points": r.get("points", []), "enabled": bool(r.get("enabled", False))}


@app.post("/api/roi/{gid}")
def set_roi(gid: int, payload: dict):
    """Simpan poligon ROI kamera `gid`. Body: {points: [[x,y],...], enabled: bool}."""
    pts = []
    for p in (payload.get("points") or []):
        try:
            pts.append([max(0.0, min(1.0, float(p[0]))),
                        max(0.0, min(1.0, float(p[1])))])
        except (TypeError, ValueError, IndexError):
            continue
    enabled = bool(payload.get("enabled", True)) and len(pts) >= 3
    ROI[str(gid)] = {"points": pts, "enabled": enabled}
    _save_roi(ROI)
    if gid == ACTIVE_GID:
        AI.set_roi(pts, enabled)
    return {"ok": True, "gid": gid, "points": pts, "enabled": enabled}


@app.get("/api/countline/{gid}")
def get_countline(gid: int):
    """Garis hitung (counting line) kamera `gid`, 2 titik ternormalisasi 0..1."""
    l = LINE.get(str(gid)) or {}
    return {"gid": gid, "points": l.get("points", []), "enabled": bool(l.get("enabled", False)),
            "flip": bool(l.get("flip", False))}


@app.post("/api/countline/{gid}")
def set_countline(gid: int, payload: dict):
    """Simpan garis hitung. Body: {points: [[x1,y1],[x2,y2]], enabled: bool, flip: bool}."""
    pts = []
    for p in (payload.get("points") or [])[:2]:
        try:
            pts.append([max(0.0, min(1.0, float(p[0]))),
                        max(0.0, min(1.0, float(p[1])))])
        except (TypeError, ValueError, IndexError):
            continue
    enabled = bool(payload.get("enabled", True)) and len(pts) == 2
    flip = bool(payload.get("flip", False))
    LINE[str(gid)] = {"points": pts, "enabled": enabled, "flip": flip}
    _save_line(LINE)
    if gid == ACTIVE_GID:
        AI.set_line(pts, enabled, flip)
    return {"ok": True, "gid": gid, "points": pts, "enabled": enabled, "flip": flip}


# --------------------------------------------------------------------------
# Uji performa: unggah video, jalankan pengukuran, simpan hasil + snapshot
# --------------------------------------------------------------------------
_PERF_LOCK = threading.Lock()
_PERF_CANCEL = threading.Event()
_PERF_THREAD = None
_PERF_STATE = {
    "id": None,
    "status": "idle",          # idle | running | done | error | cancelled
    "phase": "Siap",
    "progress": 0.0,
    "processed": 0,
    "planned": 0,
    "frame_index": 0,
    "total_frames": 0,
    "elapsed_s": 0.0,
    "started_at": None,
    "finished_at": None,
    "video": None,
    "settings": None,
    "error": None,
    "series": [],
    "result_id": None,
}

_PERF_DEFAULTS = {
    "max_frames": 300,
    "infer_every": 1,
    "imgsz": 640,
    "conf": 0.14,
    "iou": 0.45,
    "warmup": 3,
    "snapshots": True,
    "preview": True,
}

# Pratinjau deteksi langsung (MJPEG) dari frame video yang sedang diukur.
# Satu slot frame terakhir dipakai bersama oleh semua penonton; worker hanya
# menulis bila ada yang berubah, sehingga biaya render tetap terkendali.
_PERF_LIVE = {
    "seq": 0,
    "jpeg": b"",
    "run_id": None,
    "updated": 0.0,
    "cond": threading.Condition(),
}

_PERF_MEDIA_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".ts": "video/mp2t",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
}


def _perf_safe_id(value):
    value = str(value or "")
    if re.fullmatch(r"[0-9A-Za-z_-]{6,40}", value):
        return value
    return None


def _perf_downsample(values, limit=90):
    """Ringkas deret angka agar grafik tetap ringan (rata-rata per bucket)."""
    vals = [float(v) for v in (values or [])]
    if len(vals) <= limit:
        return [round(v, 2) for v in vals]
    step = len(vals) / float(limit)
    out = []
    for i in range(limit):
        a = int(i * step)
        b = max(a + 1, int((i + 1) * step))
        chunk = vals[a:b]
        out.append(round(sum(chunk) / len(chunk), 2))
    return out


def _perf_state_copy():
    with _PERF_LOCK:
        st = dict(_PERF_STATE)
        st["series"] = list(_PERF_STATE.get("series") or [])
    st["running"] = _PERF_THREAD is not None and _PERF_THREAD.is_alive()
    return st


def _perf_device_info():
    info = {"device": getattr(AI, "device", "cpu"), "gpu_name": None, "cuda": False}
    try:
        import torch
        info["cuda"] = bool(torch.cuda.is_available())
        if info["cuda"]:
            info["gpu_name"] = torch.cuda.get_device_name(0)
    except Exception:
        pass
    return info


def _perf_model_info():
    meta = _active_model_meta()
    return {
        "id": meta.get("id"),
        "label": meta.get("label"),
        "file": meta.get("file"),
        "mode": meta.get("mode", "single"),
        "regime": meta.get("regime"),
    }


def _perf_session_hud():
    """Info model/perangkat yang dibakar ke HUD stream rekaman."""
    meta = _perf_model_info()
    dev = _perf_device_info()
    return {
        "mode": meta.get("mode") or "single",
        "model_rel": meta.get("file") or "",
        "gpu_name": dev.get("gpu_name"),
        "device": dev.get("device"),
        "model_device": dev.get("device"),
    }


def _perf_video_meta_path(vid):
    return os.path.join(PERF_VIDEO_DIR, f"{vid}.json")


def _perf_find_video(vid):
    vid = _perf_safe_id(vid)
    if not vid:
        return None, None
    meta_path = _perf_video_meta_path(vid)
    if not os.path.isfile(meta_path):
        return None, None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except Exception:
        return None, None
    fname = os.path.basename(meta.get("file") or "")
    path = os.path.join(PERF_VIDEO_DIR, fname)
    if not fname or not os.path.isfile(path):
        return None, None
    return path, meta


def _load_perf_cfg():
    """Konfigurasi ROI/garis per video rekaman (disimpan di data/perf_sessions.json)."""
    try:
        with open(PERF_SESSION_FILE, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_perf_cfg(cfg):
    try:
        tmp = PERF_SESSION_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PERF_SESSION_FILE)
    except Exception:
        pass


PERF_CFG = _load_perf_cfg()


def _perf_store_cfg(vid, key, value):
    cfg = dict(PERF_CFG.get(str(vid)) or {})
    cfg[key] = value
    PERF_CFG[str(vid)] = cfg
    _save_perf_cfg(PERF_CFG)


def _perf_video_overlay(vid):
    """ROI/garis efektif untuk video: pakai simpanan video, atau ikuti kamera live."""
    cfg = PERF_CFG.get(str(vid)) or {}
    roi = cfg.get("roi")
    line = cfg.get("line")
    if roi is None:
        r = ROI.get(str(ACTIVE_GID)) or {}
        roi = {"points": r.get("points", []), "enabled": bool(r.get("enabled", False))}
    if line is None:
        l = LINE.get(str(ACTIVE_GID)) or {}
        line = {"points": l.get("points", []), "enabled": bool(l.get("enabled", False)),
                "flip": bool(l.get("flip", False))}
    return roi, line


def _perf_list_videos(limit=20):
    """Daftar video uji yang tersimpan di disk (terbaru dulu)."""
    items = []
    try:
        for meta_path in glob.glob(os.path.join(PERF_VIDEO_DIR, "*.json")):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f) or {}
            except Exception:
                continue
            vid = meta.get("id")
            fname = os.path.basename(meta.get("file") or "")
            if not vid or not fname:
                continue
            if not os.path.isfile(os.path.join(PERF_VIDEO_DIR, fname)):
                continue
            items.append({
                "id": vid,
                "name": meta.get("name") or fname,
                "size": meta.get("size"),
                "uploaded_at": meta.get("uploaded_at"),
                "uploaded_label": meta.get("uploaded_label"),
            })
    except Exception:
        return []
    items.sort(key=lambda it: -(it.get("uploaded_at") or 0))
    return items[:limit]


def _perf_settings(payload):
    payload = payload or {}

    def _num(key, default, lo, hi, cast=float):
        try:
            value = cast(payload.get(key, default))
        except (TypeError, ValueError):
            value = cast(default)
        return max(lo, min(hi, value))

    max_frames = int(_num("max_frames", _PERF_DEFAULTS["max_frames"], 1, 20000, int))
    infer_every = int(_num("infer_every", _PERF_DEFAULTS["infer_every"], 1, 30, int))
    imgsz = int(_num("imgsz", _PERF_DEFAULTS["imgsz"], 320, 1280, int))
    # imgsz harus kelipatan 32 agar diterima Ultralytics
    imgsz = max(320, int(round(imgsz / 32.0)) * 32)
    return {
        "max_frames": max_frames,
        "infer_every": infer_every,
        "imgsz": imgsz,
        "conf": round(float(_num("conf", _PERF_DEFAULTS["conf"], 0.01, 0.99, float)), 3),
        "iou": round(float(_num("iou", _PERF_DEFAULTS["iou"], 0.05, 0.95, float)), 3),
        "warmup": int(_num("warmup", _PERF_DEFAULTS["warmup"], 0, 20, int)),
        "snapshots": bool(payload.get("snapshots", _PERF_DEFAULTS["snapshots"])),
        "preview": bool(payload.get("preview", _PERF_DEFAULTS["preview"])),
    }


def _perf_history(limit=20):
    items = []
    try:
        for name in os.listdir(PERF_RESULT_DIR):
            rdir = os.path.join(PERF_RESULT_DIR, name)
            rfile = os.path.join(rdir, "result.json")
            if not os.path.isdir(rdir) or not os.path.isfile(rfile):
                continue
            try:
                with open(rfile, "r", encoding="utf-8") as f:
                    res = json.load(f)
            except Exception:
                continue
            metrics = res.get("metrics") or {}
            lat = metrics.get("latency_ms") or {}
            items.append({
                "id": res.get("id") or name,
                "created_at": res.get("created_at"),
                "created_ts": res.get("created_ts") or 0,
                "video_name": (res.get("video") or {}).get("name"),
                "model_label": (res.get("model") or {}).get("label"),
                "cancelled": bool(res.get("cancelled")),
                "frames": metrics.get("frames_valid"),
                "elapsed_s": metrics.get("elapsed_s"),
                "fps": metrics.get("fps_wall"),
                "avg_ms": lat.get("avg"),
                "total_detections": (metrics.get("detections") or {}).get("total"),
            })
    except Exception:
        pass
    items.sort(key=lambda x: x.get("created_ts") or 0, reverse=True)
    return items[:limit]


def _perf_set_state(**kw):
    with _PERF_LOCK:
        _PERF_STATE.update(kw)


def _perf_snapshot_write(run_dir, idx, frame, dets, quality=82):
    if cv2 is None or frame is None:
        return False
    try:
        h, w = frame.shape[:2]
        snap = {
            "roi": {}, "line": {},
            "detections": [{
                "x1": d["x1"] / max(1, w), "y1": d["y1"] / max(1, h),
                "x2": d["x2"] / max(1, w), "y2": d["y2"] / max(1, h),
                "cls": d.get("cls", "?"), "conf": d.get("conf", 0.0),
            } for d in (dets or [])],
        }
        from app.overlay import annotate
        img = annotate(frame, snap, hud=False)
        path = os.path.join(run_dir, f"snapshot_{idx}.jpg")
        return bool(cv2.imwrite(path, img, [int(cv2.IMWRITE_JPEG_QUALITY), quality]))
    except Exception:
        return False


def _perf_annotated_jpeg(frame, dets, quality=72, max_w=900, overlay=None):
    """Frame + kotak deteksi -> JPEG untuk pratinjau langsung (tanpa HUD).

    Frame dikecilkan bila terlalu lebar agar encoding tetap ringan; koordinat
    deteksi dinormalisasi terhadap frame asli supaya tetap pas. `overlay`
    berisi ROI/garis video ({roi, line}) agar pengukuran tampil seperti
    dashboard rekaman.
    """
    if cv2 is None or frame is None:
        return None
    try:
        h, w = frame.shape[:2]
        img = frame
        if max_w and w > max_w:
            scale = max_w / float(w)
            img = cv2.resize(img, (max_w, max(2, int(round(h * scale)))),
                             interpolation=cv2.INTER_AREA)
        overlay = overlay or {}
        snap = {
            "roi": overlay.get("roi") or {},
            "line": overlay.get("line") or {},
            "detections": [{
                "x1": d["x1"] / max(1, w), "y1": d["y1"] / max(1, h),
                "x2": d["x2"] / max(1, w), "y2": d["y2"] / max(1, h),
                "cls": d.get("cls", "?"), "conf": d.get("conf", 0.0),
            } for d in (dets or [])],
        }
        from app.overlay import annotate
        out = annotate(img, snap, hud=False)
        ok, buf = cv2.imencode(".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        return buf.tobytes() if ok else None
    except Exception:
        return None


def _perf_publish_jpeg(run_id, data):
    """Publikasikan satu JPEG ke semua penonton MJPEG pratinjau."""
    if not data:
        return
    with _PERF_LIVE["cond"]:
        _PERF_LIVE["seq"] += 1
        _PERF_LIVE["jpeg"] = data
        _PERF_LIVE["run_id"] = run_id
        _PERF_LIVE["updated"] = time.time()
        _PERF_LIVE["cond"].notify_all()


def _perf_live_publish(run_id, frame, dets, overlay=None):
    """Perbarui frame pratinjau terakhir dan bangunkan penonton MJPEG."""
    _perf_publish_jpeg(run_id, _perf_annotated_jpeg(frame, dets, overlay=overlay))


# Sesi dashboard video rekaman (tab Uji Performa). Memakai model yang sudah
# dimuat; seluruh statistik/track terpisah dari monitoring live.
PERF_SESSION = PerfVideoSession(AI)
PERF_SESSION.set_publisher(_perf_publish_jpeg)


def _esp_active():
    try:
        return bool(ESP.info().get("active"))
    except Exception:
        return False


def _perf_playing():
    try:
        return PERF_SESSION.snapshot().get("status") == "playing"
    except Exception:
        return False


def _sync_esp_to_live():
    """Kembalikan palang fisik ke status monitoring live (saat rekaman berhenti)."""
    if not _esp_active():
        return
    try:
        snap = AI.status()
        ESP.request("close" if snap.get("barrier") else "open")
    except Exception:
        pass


def _perf_barrier_sink(closed):
    """Perintah palang dari otomatisasi rekaman; hanya saat rekaman diputar."""
    if _perf_playing() and _esp_active():
        ESP.request("close" if closed else "open")


PERF_SESSION.set_barrier_sink(_perf_barrier_sink)
PERF_SESSION.set_idle_callback(_sync_esp_to_live)


def _perf_file_iter(path, start, length, chunk=256 * 1024):
    """Iterator isi file untuk response Range tanpa memuat seluruh video."""
    with open(path, "rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            data = f.read(min(chunk, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


def _perf_worker(run_id, video_path, video_meta, settings, run_dir):
    started = time.time()
    measure_start = None
    measure_end = None
    cap = None
    frames_processed = 0
    frames_valid = 0
    latencies = []
    det_counts = []
    class_counts = {}
    total_dets = 0
    max_dets = 0
    empty_frames = 0
    snapshots = []
    total_frames = 0
    src_fps = 0.0
    width = 0
    height = 0
    planned = int(settings.get("max_frames") or 0)
    cancelled = False
    error = None
    model_info = _perf_model_info()

    def _progress(phase, processed, frame_index, elapsed):
        with _PERF_LOCK:
            _PERF_STATE.update({
                "phase": phase,
                "processed": processed,
                "frame_index": frame_index,
                "total_frames": total_frames,
                "planned": planned,
                "elapsed_s": round(elapsed, 2),
                "progress": round(min(0.99, processed / planned), 4) if planned else 0.0,
            })

    try:
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            raise RuntimeError("Video tidak dapat dibuka oleh OpenCV")
        src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        max_frames = int(settings["max_frames"])
        infer_every = int(settings["infer_every"])
        if total_frames > 0:
            planned = min(max_frames, max(1, (total_frames + infer_every - 1) // infer_every))
        else:
            planned = max_frames
        _perf_set_state(planned=planned, total_frames=total_frames)

        # Target snapshot disebar merata pada frame yang akan diukur.
        snap_targets = set()
        for frac in (0.12, 0.38, 0.64, 0.90):
            snap_targets.add(max(1, int(round(planned * frac))))

        frame_index = 0
        processed = 0
        valid = 0
        warm = int(settings["warmup"])
        last_frame = None
        last_dets = []
        last_frame_index = 0
        preview_enabled = bool(settings.get("preview", True))
        preview_s = 0.0
        last_preview = 0.0
        overlay = {}
        try:
            roi_v, line_v = _perf_video_overlay(video_meta.get("id"))
            overlay = {"roi": roi_v, "line": line_v}
        except Exception:
            overlay = {}
        with _PERF_LIVE["cond"]:
            _PERF_LIVE["run_id"] = run_id

        with AI.perf_session():
            _progress("Mengukur performa model", 0, 0, 0.0)
            while not _PERF_CANCEL.is_set():
                ok, frame = cap.read()
                if not ok:
                    break
                frame_index += 1
                if (frame_index - 1) % infer_every != 0:
                    continue
                processed += 1
                t0 = time.perf_counter()
                dets = AI.perf_infer(
                    frame,
                    imgsz=int(settings["imgsz"]),
                    conf=float(settings["conf"]),
                    iou=float(settings["iou"]),
                )
                dt_ms = (time.perf_counter() - t0) * 1000.0
                frames_processed = processed

                if processed > warm:
                    if measure_start is None:
                        measure_start = t0
                    measure_end = time.perf_counter()
                    valid += 1
                    latencies.append(dt_ms)
                    n = len(dets)
                    det_counts.append(n)
                    total_dets += n
                    if n > max_dets:
                        max_dets = n
                    if n == 0:
                        empty_frames += 1
                    for d in dets:
                        label = d.get("cls", "?")
                        class_counts[label] = class_counts.get(label, 0) + 1

                if settings.get("snapshots") and processed in snap_targets and len(snapshots) < 4:
                    if _perf_snapshot_write(run_dir, len(snapshots) + 1, frame, dets):
                        snapshots.append({
                            "idx": len(snapshots) + 1,
                            "processed": processed,
                            "frame": frame_index,
                            "detections": len(dets),
                            "url": f"/api/perf/snapshot/{run_id}/{len(snapshots) + 1}",
                        })

                # Pratinjau deteksi langsung (~10 fps). Waktu render dicatat dan
                # dikurangkan dari throughput agar hasil ukur tidak terpengaruh
                # oleh tampilan pratinjau.
                if preview_enabled:
                    now_p = time.perf_counter()
                    if now_p - last_preview >= 0.095:
                        last_preview = now_p
                        tp = time.perf_counter()
                        _perf_live_publish(run_id, frame, dets, overlay=overlay)
                        if processed > warm:
                            preview_s += time.perf_counter() - tp

                last_frame = frame
                last_dets = dets
                last_frame_index = frame_index

                if processed % 5 == 0:
                    with _PERF_LOCK:
                        _PERF_STATE["series"] = _perf_downsample(latencies, 90)
                if processed % 2 == 0 or processed >= planned:
                    _progress("Mengukur performa model", processed, frame_index, time.time() - started)
                if processed >= max_frames:
                    break

            cancelled = _PERF_CANCEL.is_set()
            frames_valid = valid

            if not snapshots and last_frame is not None:
                if _perf_snapshot_write(run_dir, 1, last_frame, last_dets):
                    snapshots.append({
                        "idx": 1,
                        "processed": frames_processed,
                        "frame": last_frame_index,
                        "detections": len(last_dets),
                        "url": f"/api/perf/snapshot/{run_id}/1",
                    })

        finished = time.time()
        elapsed = finished - started
        measured = (measure_end - measure_start) if (measure_start and measure_end) else 0.0
        measured_eff = measured - preview_s if measured > 0 else 0.0
        if measured_eff <= 0.02:
            measured_eff = measured
        sorted_lat = sorted(latencies)
        avg_ms = (sum(latencies) / len(latencies)) if latencies else None
        median_ms = statistics.median(sorted_lat) if sorted_lat else None
        p95_ms = None
        if sorted_lat:
            p95_ms = sorted_lat[min(len(sorted_lat) - 1, max(0, int(round(0.95 * (len(sorted_lat) - 1)))))]
        metrics = {
            "frames_processed": frames_processed,
            "frames_valid": frames_valid,
            "warmup": warm,
            "elapsed_s": round(elapsed, 3),
            "measured_s": round(measured, 3),
            "preview_s": round(preview_s, 3),
            "fps_wall": round(frames_valid / measured_eff, 2) if measured_eff > 0 else None,
            "fps_infer": round(frames_valid / (sum(latencies) / 1000.0), 2) if latencies and sum(latencies) > 0 else None,
            "latency_ms": {
                "avg": round(avg_ms, 2) if avg_ms is not None else None,
                "median": round(median_ms, 2) if median_ms is not None else None,
                "p95": round(p95_ms, 2) if p95_ms is not None else None,
                "min": round(min(sorted_lat), 2) if sorted_lat else None,
                "max": round(max(sorted_lat), 2) if sorted_lat else None,
            },
            "detections": {
                "total": int(total_dets),
                "avg": round(total_dets / frames_valid, 2) if frames_valid else None,
                "max": int(max_dets),
                "empty_frames": int(empty_frames),
                "per_frame": _perf_downsample(det_counts, 90),
            },
            "classes": dict(sorted(class_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
            "latency_series": _perf_downsample(latencies, 120),
        }
        result = {
            "id": run_id,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(finished)),
            "created_ts": finished,
            "cancelled": cancelled,
            "video": {
                "id": video_meta.get("id"),
                "name": video_meta.get("name"),
                "size": video_meta.get("size"),
                "width": width,
                "height": height,
                "fps": round(src_fps, 2) if src_fps else None,
                "frames": total_frames or None,
                "duration_s": round(total_frames / src_fps, 2) if (total_frames and src_fps) else None,
            },
            "settings": dict(settings),
            "model": model_info,
            "device": _perf_device_info(),
            "metrics": metrics,
            "snapshots": snapshots,
        }
        with open(os.path.join(run_dir, "result.json"), "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        with _PERF_LOCK:
            _PERF_STATE.update({
                "status": "cancelled" if cancelled else "done",
                "phase": "Dibatalkan" if cancelled else "Selesai",
                "progress": 1.0,
                "finished_at": finished,
                "elapsed_s": round(elapsed, 2),
                "frames_processed": frames_processed,
                "frames_valid": frames_valid,
                "result_id": run_id,
                "series": _perf_downsample(latencies, 90),
                "error": None,
            })
    except Exception as e:
        error = str(e)
        finished = time.time()
        try:
            with open(os.path.join(run_dir, "result.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "id": run_id,
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(finished)),
                    "created_ts": finished,
                    "cancelled": False,
                    "error": error,
                    "video": {"id": video_meta.get("id"), "name": video_meta.get("name"),
                              "size": video_meta.get("size"), "width": width, "height": height},
                    "settings": dict(settings),
                    "model": model_info,
                    "device": _perf_device_info(),
                    "metrics": {},
                    "snapshots": snapshots,
                }, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        with _PERF_LOCK:
            _PERF_STATE.update({
                "status": "error",
                "phase": "Gagal",
                "finished_at": finished,
                "result_id": run_id,
                "error": error,
            })
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
        _PERF_CANCEL.clear()
        _perf_set_state(phase=_PERF_STATE.get("phase") or "Selesai")


@app.get("/api/perf")
def perf_info():
    """Info uji performa: model aktif, perangkat, default, batas unggah, riwayat."""
    return {
        "state": _perf_state_copy(),
        "model": _perf_model_info(),
        "device": _perf_device_info(),
        "defaults": dict(_PERF_DEFAULTS),
        "limits": {
            "max_upload": PERF_MAX_UPLOAD,
            "extensions": sorted(PERF_VIDEO_EXTS),
        },
        "history": _perf_history(),
        "videos": _perf_list_videos(),
        "session": PERF_SESSION.snapshot(),
    }


def _perf_require_video(vid):
    vid = _perf_safe_id(vid)
    if not vid:
        raise HTTPException(404, "Video tidak ditemukan")
    if not os.path.isfile(_perf_video_meta_path(vid)):
        raise HTTPException(404, "Video tidak ditemukan")
    return vid


def _perf_measure_running():
    return _PERF_THREAD is not None and _PERF_THREAD.is_alive()


@app.get("/api/perf/session")
def perf_session_info():
    """Status dashboard rekaman: posisi, statistik, ROI, dan garis hitung."""
    return {"ok": True, "session": PERF_SESSION.snapshot()}


@app.post("/api/perf/session/play")
def perf_session_play(payload: dict = None):
    """Muat (bila perlu) lalu putar rekaman di dashboard Uji Performa."""
    payload = payload or {}
    if _perf_measure_running():
        raise HTTPException(409, "Uji performa sedang berjalan")
    if cv2 is None:
        raise HTTPException(503, "OpenCV belum terinstall")
    vid = str(payload.get("video_id") or "").strip()
    if payload.get("settings"):
        PERF_SESSION.set_settings(_perf_settings(payload.get("settings")))
    PERF_SESSION.set_hud_info(_perf_session_hud())
    if vid:
        path, meta = _perf_find_video(vid)
        if not path:
            raise HTTPException(404, "Video tidak ditemukan")
        cur_vid = (PERF_SESSION.snapshot().get("video") or {}).get("id")
        if cur_vid != vid:
            roi, line = _perf_video_overlay(vid)
            try:
                PERF_SESSION.load(meta, path, roi, line)
            except Exception as e:
                raise HTTPException(400, f"Gagal membuka video: {e}")
    try:
        cur_vid = (PERF_SESSION.snapshot().get("video") or {}).get("id")
    except Exception:
        cur_vid = None
    if not cur_vid:
        raise HTTPException(400, "Pilih video rekaman dulu")
    # autoplay=False dipakai saat membuka riwayat rekaman: video dimuat dan
    # frame pertama tampil, tanpa langsung memutar/menjeda monitoring live.
    if payload.get("autoplay") is False:
        st = PERF_SESSION.pause()
        _sync_esp_to_live()
        return {"ok": True, "session": st}
    try:
        # Rekaman yang sudah habis dimulai lagi dari awal saat tombol Putar ditekan.
        if PERF_SESSION.snapshot().get("status") == "ended":
            st = PERF_SESSION.restart(autoplay=True)
        else:
            st = PERF_SESSION.play()
    except Exception as e:
        raise HTTPException(400, f"Gagal memutar video: {e}")
    return {"ok": True, "session": st}


@app.post("/api/perf/session/pause")
def perf_session_pause():
    """Jeda dashboard rekaman; monitoring live langsung aktif kembali."""
    st = PERF_SESSION.pause()
    _sync_esp_to_live()
    return {"ok": True, "session": st}


@app.post("/api/perf/session/restart")
def perf_session_restart(payload: dict = None):
    """Ulang rekaman dari awal (opsional langsung diputar)."""
    payload = payload or {}
    if _perf_measure_running():
        raise HTTPException(409, "Uji performa sedang berjalan")
    if not (PERF_SESSION.snapshot().get("video") or {}).get("id"):
        raise HTTPException(400, "Belum ada video yang dimuat")
    if payload.get("settings"):
        PERF_SESSION.set_settings(_perf_settings(payload.get("settings")))
    PERF_SESSION.set_hud_info(_perf_session_hud())
    try:
        st = PERF_SESSION.restart(autoplay=bool(payload.get("play", True)))
    except Exception as e:
        raise HTTPException(400, f"Gagal mengulang video: {e}")
    return {"ok": True, "session": st}


@app.post("/api/perf/session/stop")
def perf_session_stop():
    """Lepaskan file rekaman dan kembalikan dashboard ke keadaan idle."""
    st = PERF_SESSION.stop()
    _sync_esp_to_live()
    return {"ok": True, "session": st}


@app.post("/api/perf/session/reset")
def perf_session_reset():
    """Reset hitungan dashboard rekaman (track & posisi tetap)."""
    return {"ok": True, "session": PERF_SESSION.reset_stats()}


@app.post("/api/perf/barrier/up")
def perf_barrier_up():
    """Buka palang dari tab Uji Performa (manual)."""
    st = PERF_SESSION.set_barrier_manual(False)
    if _esp_active():
        ESP.request("open")
    return {"ok": True, "session": st}


@app.post("/api/perf/barrier/down")
def perf_barrier_down():
    """Tutup palang dari tab Uji Performa (manual)."""
    st = PERF_SESSION.set_barrier_manual(True)
    if _esp_active():
        ESP.request("close")
    return {"ok": True, "session": st}


@app.post("/api/perf/barrier/mode")
def perf_barrier_mode(payload: dict):
    """Pilih mode palang rekaman: {mode: "auto"|"manual"}."""
    mode = str((payload or {}).get("mode", "")).strip().lower()
    if mode not in ("auto", "manual"):
        raise HTTPException(400, "mode harus 'auto' atau 'manual'")
    try:
        PERF_SESSION.set_barrier_mode(mode)
    except ValueError as e:
        raise HTTPException(400, str(e))
    st = PERF_SESSION.snapshot()
    # saat masuk manual, samakan perangkat dengan status yang ditampilkan
    if mode == "manual" and _esp_active():
        ESP.request("close" if st.get("barrier") else "open")
    return {"ok": True, "session": st}


@app.get("/api/perf/roi/{vid}")
def get_perf_roi(vid: str):
    """ROI efektif untuk video rekaman (tersimpan per video)."""
    vid = _perf_require_video(vid)
    roi, _ = _perf_video_overlay(vid)
    return {"video_id": vid, "points": roi.get("points", []),
            "enabled": bool(roi.get("enabled"))}


@app.post("/api/perf/roi/{vid}")
def set_perf_roi(vid: str, payload: dict):
    """Simpan ROI khusus video rekaman. Body: {points: [[x,y],...], enabled}."""
    vid = _perf_require_video(vid)
    pts = []
    for p in ((payload or {}).get("points") or []):
        try:
            pts.append([max(0.0, min(1.0, float(p[0]))),
                        max(0.0, min(1.0, float(p[1])))])
        except (TypeError, ValueError, IndexError):
            continue
    enabled = bool((payload or {}).get("enabled", True)) and len(pts) >= 3
    _perf_store_cfg(vid, "roi", {"points": pts, "enabled": enabled})
    if (PERF_SESSION.snapshot().get("video") or {}).get("id") == vid:
        PERF_SESSION.set_roi(pts, enabled)
    return {"ok": True, "video_id": vid, "points": pts, "enabled": enabled}


@app.get("/api/perf/countline/{vid}")
def get_perf_countline(vid: str):
    """Garis hitung efektif untuk video rekaman (tersimpan per video)."""
    vid = _perf_require_video(vid)
    _, line = _perf_video_overlay(vid)
    return {"video_id": vid, "points": line.get("points", []),
            "enabled": bool(line.get("enabled")), "flip": bool(line.get("flip"))}


@app.post("/api/perf/countline/{vid}")
def set_perf_countline(vid: str, payload: dict):
    """Simpan garis hitung khusus video. Body: {points, enabled, flip}."""
    vid = _perf_require_video(vid)
    payload = payload or {}
    pts = []
    for p in (payload.get("points") or [])[:2]:
        try:
            pts.append([max(0.0, min(1.0, float(p[0]))),
                        max(0.0, min(1.0, float(p[1])))])
        except (TypeError, ValueError, IndexError):
            continue
    enabled = bool(payload.get("enabled", True)) and len(pts) == 2
    flip = bool(payload.get("flip", False))
    _perf_store_cfg(vid, "line", {"points": pts, "enabled": enabled, "flip": flip})
    if (PERF_SESSION.snapshot().get("video") or {}).get("id") == vid:
        PERF_SESSION.set_line(pts, enabled, flip)
    return {"ok": True, "video_id": vid, "points": pts, "enabled": enabled, "flip": flip}


@app.post("/api/perf/upload")
async def perf_upload(file: UploadFile = File(...)):
    """Terima unggahan video uji (maks 500 MB) dan simpan ke data/test_videos/."""
    name = os.path.basename(getattr(file, "filename", "") or "video")
    ext = os.path.splitext(name)[1].lower()
    if ext not in PERF_VIDEO_EXTS:
        raise HTTPException(400, "Format video tidak didukung: " + (ext or "(tanpa ekstensi)"))
    vid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    fname = vid + ext
    dst = os.path.join(PERF_VIDEO_DIR, fname)
    total = 0
    try:
        with open(dst, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > PERF_MAX_UPLOAD:
                    raise HTTPException(413, "Ukuran video melebihi batas 500 MB")
                out.write(chunk)
    except HTTPException:
        try:
            os.unlink(dst)
        except Exception:
            pass
        raise
    except Exception as e:
        try:
            os.unlink(dst)
        except Exception:
            pass
        raise HTTPException(500, f"Gagal menyimpan video: {e}")
    finally:
        try:
            await file.close()
        except Exception:
            pass
    if total <= 0:
        try:
            os.unlink(dst)
        except Exception:
            pass
        raise HTTPException(400, "File video kosong")
    meta = {
        "id": vid,
        "name": name,
        "file": fname,
        "size": total,
        "ext": ext,
        "uploaded_at": time.time(),
        "uploaded_label": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
    }
    with open(_perf_video_meta_path(vid), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return {"ok": True, "video": meta}


@app.post("/api/perf/start")
def perf_start(payload: dict):
    """Mulai pengukuran performa untuk video yang sudah diunggah."""
    global _PERF_THREAD
    payload = payload or {}
    with _PERF_LOCK:
        if _PERF_THREAD is not None and _PERF_THREAD.is_alive():
            raise HTTPException(409, "Uji performa masih berjalan")
    if cv2 is None:
        raise HTTPException(503, "OpenCV belum terinstall")
    # Dashboard rekaman (bila sedang diputar/dijeda) berhenti dulu supaya model
    # dan GPU hanya dipakai satu jalur selama pengukuran.
    try:
        PERF_SESSION.pause()
    except Exception:
        pass
    video_path, video_meta = _perf_find_video(payload.get("video_id"))
    if not video_path:
        raise HTTPException(404, "Video uji tidak ditemukan. Unggah ulang video.")
    settings = _perf_settings(payload)

    # Validasi cepat: file harus bisa dibuka & punya minimal satu frame.
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        cap.release()
        raise HTTPException(400, "Video tidak dapat dibuka. Pastikan codec didukung OpenCV.")
    ok, _frame = cap.read()
    cap.release()
    if not ok:
        raise HTTPException(400, "Video tidak memiliki frame yang bisa dibaca")

    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    run_dir = os.path.join(PERF_RESULT_DIR, run_id)
    os.makedirs(run_dir, exist_ok=True)
    _PERF_CANCEL.clear()
    with _PERF_LOCK:
        _PERF_STATE.update({
            "id": run_id,
            "status": "running",
            "phase": "Menyiapkan video",
            "progress": 0.0,
            "processed": 0,
            "planned": settings["max_frames"],
            "frame_index": 0,
            "total_frames": 0,
            "elapsed_s": 0.0,
            "started_at": time.time(),
            "finished_at": None,
            "video": {"id": video_meta.get("id"), "name": video_meta.get("name"),
                      "size": video_meta.get("size")},
            "settings": dict(settings),
            "error": None,
            "series": [],
            "result_id": None,
        })
    _PERF_THREAD = threading.Thread(
        target=_perf_worker,
        args=(run_id, video_path, video_meta, settings, run_dir),
        name="perf-worker",
        daemon=True,
    )
    _PERF_THREAD.start()
    return {"ok": True, "state": _perf_state_copy()}


@app.get("/api/perf/status")
def perf_status():
    """Progres pengukuran performa yang sedang berjalan."""
    return {"ok": True, "state": _perf_state_copy(), "perf_active": AI.perf_active()}


@app.post("/api/perf/cancel")
def perf_cancel():
    """Batalkan pengukuran yang sedang berjalan (hasil parsial tetap disimpan)."""
    if not (_PERF_THREAD is not None and _PERF_THREAD.is_alive()):
        return {"ok": False, "message": "Tidak ada pengukuran yang berjalan",
                "state": _perf_state_copy()}
    _PERF_CANCEL.set()
    _perf_set_state(phase="Membatalkan...")
    return {"ok": True, "state": _perf_state_copy()}


@app.get("/api/perf/result/{rid}")
def perf_result(rid: str):
    """Ambil detail hasil pengukuran (JSON)."""
    rid = _perf_safe_id(rid)
    if not rid:
        raise HTTPException(404, "Hasil tidak ditemukan")
    path = os.path.join(PERF_RESULT_DIR, rid, "result.json")
    if not os.path.isfile(path):
        raise HTTPException(404, "Hasil tidak ditemukan")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


@app.delete("/api/perf/result/{rid}")
def perf_delete(rid: str):
    """Hapus satu hasil pengukuran beserta snapshot-nya."""
    rid = _perf_safe_id(rid)
    if not rid:
        raise HTTPException(404, "Hasil tidak ditemukan")
    if (_PERF_THREAD is not None and _PERF_THREAD.is_alive()
            and (_PERF_STATE.get("result_id") == rid or _PERF_STATE.get("id") == rid)):
        raise HTTPException(409, "Hasil sedang dipakai pengukuran yang berjalan")
    rdir = os.path.join(PERF_RESULT_DIR, rid)
    if not os.path.isdir(rdir):
        raise HTTPException(404, "Hasil tidak ditemukan")
    shutil.rmtree(rdir, ignore_errors=True)
    # Jika hasil ini yang terakhir ditampilkan, kembalikan status ke idle agar
    # UI tidak mencoba memuat result.json yang sudah dihapus.
    with _PERF_LOCK:
        if _PERF_STATE.get("result_id") == rid or _PERF_STATE.get("id") == rid:
            _PERF_STATE.update({
                "id": None, "status": "idle", "phase": "Siap", "progress": 0.0,
                "processed": 0, "planned": 0, "frame_index": 0, "total_frames": 0,
                "elapsed_s": 0.0, "started_at": None, "finished_at": None,
                "video": None, "settings": None, "error": None, "series": [],
                "result_id": None,
            })
    return {"ok": True, "deleted": rid}


@app.get("/api/perf/snapshot/{rid}/{idx}")
def perf_snapshot(rid: str, idx: int):
    """Snapshot frame beranotasi dari hasil pengukuran."""
    rid = _perf_safe_id(rid)
    if not rid or idx < 1 or idx > 8:
        raise HTTPException(404, "Snapshot tidak ditemukan")
    path = os.path.join(PERF_RESULT_DIR, rid, f"snapshot_{idx}.jpg")
    if not os.path.isfile(path):
        raise HTTPException(404, "Snapshot tidak ditemukan")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/perf/video/{vid}")
def perf_video(vid: str, request: Request):
    """Sajikan video uji dengan dukungan HTTP Range agar bisa diputar di browser."""
    vid = _perf_safe_id(vid)
    path, _meta = _perf_find_video(vid) if vid else (None, None)
    if not path:
        raise HTTPException(404, "Video uji tidak ditemukan")
    size = os.path.getsize(path)
    media_type = _PERF_MEDIA_TYPES.get(os.path.splitext(path)[1].lower(),
                                       "application/octet-stream")
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store, no-cache, must-revalidate",
    }
    start, end, status = 0, size - 1, 200
    range_header = (request.headers.get("range") or "").strip()
    m = re.match(r"bytes=(\d*)-(\d*)$", range_header)
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:
            length = int(m.group(2) or 0)
            start = max(0, size - length)
            end = size - 1
        if start >= size or start > end:
            raise HTTPException(416, "Range tidak valid",
                                headers={"Content-Range": f"bytes */{size}"})
        end = min(end, size - 1)
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(end - start + 1)
    return StreamingResponse(
        _perf_file_iter(path, start, end - start + 1),
        status_code=status,
        media_type=media_type,
        headers=headers,
    )


@app.get("/api/perf/live.mjpg")
def perf_live_mjpeg():
    """Pratinjau MJPEG: frame video uji + kotak deteksi saat pengukuran berjalan.

    Gambar terakhir tetap tersedia setelah pengukuran selesai, jadi penonton
    melihat frame beranotasi terakhir sampai ada pengukuran berikutnya.
    """
    def gen():
        last = -1
        try:
            while True:
                with _PERF_LIVE["cond"]:
                    if _PERF_LIVE["seq"] == last:
                        _PERF_LIVE["cond"].wait(0.8)
                    seq = _PERF_LIVE["seq"]
                    data = _PERF_LIVE["jpeg"]
                if not data or seq == last:
                    continue
                last = seq
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                       + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
        except (GeneratorExit, Exception):
            return
    return StreamingResponse(
        gen(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.websocket("/ws/ai")
async def ws_ai(ws: WebSocket):
    """WebSocket: push statistik AI real-time (~12x/detik) supaya bbox mulus."""
    await ws.accept()
    try:
        while True:
            await ws.send_json(_ai_snapshot())
            await asyncio.sleep(0.08)
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception:
        pass


# mount static (harus setelah route lain)
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

