# STGM — Smart Toll Gate Monitoring

Sistem monitoring gerbang tol cerdas berbasis web: dashboard CCTV tol live, deteksi & tracking kendaraan (YOLOv8 + ByteTrack), statistik lalu lintas real-time, overlay canvas, dan alert kendaraan besar yang terhubung ke palang/gerbang (ESP32).

## Fitur Utama

- **Dashboard CCTV tol live** (HLS/m3u8 via hls.js) dengan pemilih kamera dari data Bina Marga.
- **AI pipeline**: YOLOv8 (day/night auto model) + ByteTrack (ID stabil) + fallback centroid.
- **Statistik real-time**: total kendaraan, kendaraan aktif, kendaraan besar, hitungan melintasi garis (masuk/keluar gerbang).
- **ROI & counting line** yang bisa diatur per kamera.
- **Overlay canvas** dan push WebSocket (~4 Hz) untuk bounding box & statistik.
- **Alert kendaraan besar** (bus/truk/van) dengan aturan jendela waktu & ambang jumlah.
- **Integrasi gerbang**: pengendalian palang via ESP32.
- **Perf testing**: unggah video uji, analisis, dan hasil performa.

## Teknologi

- Backend: Python 3.11+, FastAPI, Uvicorn, WebSocket, OpenCV, Ultralytics YOLOv8, ByteTrack (`lap`), NumPy.
- Frontend: HTML/CSS/JS vanilla, hls.js (lokal di `app/static/vendor`).
- Hardware: ESP32 (`hardware/esp32_palang/esp32_palang.ino`).

## Struktur Proyek

```
STGM/
├─ app/
│  ├─ server.py          # Backend FastAPI (REST, proxy HLS, MJPEG, AI, WebSocket)
│  ├─ ai_engine.py       # Capture stream -> YOLOv8 -> tracking -> statistik
│  ├─ overlay.py         # Render overlay/annotasi
│  ├─ esp_gate.py        # Integrasi gerbang/palang ESP32
│  ├─ perf_video.py      # Analisis video uji
│  └─ static/            # Dashboard (index.html, css, js, vendor/hls.min.js)
├─ models/               # Bobot model YOLO (COCO & model kustom day/night)
├─ data/                 # Konfigurasi kamera, ROI, garis hitung, aturan palang, dll.
├─ scripts/              # Scraper CCTV, launcher server, watchdog, snapshot, dll.
├─ hardware/             # Firmware ESP32 palang
├─ requirements.txt
└─ run.bat               # Launcher Windows (venv + server)
```

## Cara Menjalankan (Windows)

1. Pastikan Python 3.11+ terpasang.
2. Install dependency:

   ```powershell
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

   Untuk GPU NVIDIA (CUDA 12.4), install torch manual:

   ```powershell
   pip install torch==2.6.0+cu124 torchvision==0.21.0+cu124 --index-url https://download.pytorch.org/whl/cu124
   ```

3. Jalankan server:

   ```powershell
   python -m uvicorn app.server:app --host 0.0.0.0 --port 8000
   ```

   atau langsung `run.bat`.

4. Buka dashboard di `http://127.0.0.1:8000`.

## Konfigurasi Data

- `data/cameras.json` — daftar ruas & kamera CCTV.
- `data/active_camera.json` — kamera aktif.
- `data/ai_config.json` — model AI aktif (auto day/night).
- `data/roi.json`, `data/countline.json` — ROI & garis hitung per kamera.
- `data/barrier_rule.json` — aturan alert kendaraan besar.
- `data/esp.json` — alamat & status perangkat gerbang.

## Catatan

- File besar dan hasil runtime tidak diikutkan di repo (lihat `.gitignore`): `.venv/`, video uji (`data/test_videos/`, >1 GB), snapshot & hasil perf, log, serta arsip `.zip`. File tersebut tetap tersedia di lingkungan lokal pengembangan.
- Ringkasan lengkap pengembangan & state proyek ada di [`SESSION_SUMMARY.md`](SESSION_SUMMARY.md).
