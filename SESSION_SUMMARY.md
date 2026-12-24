# STGM (Smart Toll Gate Monitoring) — Ringkasan Sesi

Ringkasan lengkap percakapan & state proyek, agar sesi yang berbeda bisa melanjutkan tanpa kehilangan konteks.

---

## 1. Gambaran Umum Proyek

Membangun **Smart Toll Gate Monitoring System (STGM)**:
- Dashboard web menampilkan **CCTV toll live** (dari Binamarga PU / operator tol).
- Pipeline **YOLOv8 + ByteTrack (ID stabil) + fallback centroid** untuk deteksi & tracking kendaraan, perhitungan statistik (mobil/bus/truk, masuk/keluar, kendaraan aktif), deteksi kendaraan besar (bus/truk/van → barrier alert).
- **Status saat ini:** backend + dashboard live CCTV + **AI pipeline sudah terintegrasi & berfungsi**. Statistik real-time (total/hari, dalam area, menuju gerbang, kendaraan besar, status palang), alert kendaraan besar, overlay canvas, WebSocket sudah berjalan.

**Teknologi:** Python 3.11.9 + FastAPI + WebSocket, YOLOv8 (ultralytics 8.4.75, torch 2.6.0+cu124 GPU), OpenCV 4.13, **ByteTrack** (paket `lap`), frontend HTML/CSS/JS vanilla + hls.js + WebSocket client.

---

## 2. Info Lingkungan (PENTING)

| Item | Nilai |
|---|---|
| Root proyek (aktif) | `D:\DATA RAMA\COOLYEAHH\UNNES (MATA KULIAH SEMESTER)\Capstone\STGM` |
| Model YOLO (aktif) | `STGM\models\yolov8s.pt` — pretrained COCO 80 kelas (sejak sesi ini). Model kustom `best.pt` (6 kelas) disimpan juga di `models\best.pt` (sudah tidak dipakai, lemah di CCTV skala kecil) |
| Python | `3.11.9` (MS Store) — `.venv` rusak, pakai `python` global langsung |
| Package terinstall | ultralytics 8.4.75, **torch 2.6.0+cu124** (CUDA 12.4, GTX 1650), torchvision 0.21.0+cu124, opencv-python 4.13, fastapi 0.141.1, uvicorn 0.52.4 |
| GPU | **NVIDIA GTX 1650** (4 GB, Turing, driver 551.86 max CUDA 12.4) — dipakai otomatis oleh AI engine (`device='0'` bila `torch.cuda.is_available()`) |
| Perintah server | `python -m uvicorn app.server:app --host 0.0.0.0 --port 8000` (workdir STGM) |
| Atau via script | `python scripts\launch_server.py` (auto-detect system python jika .venv rusak) |
| Atau `run.bat` | Jalankan langsung — fallback ke system python otomatis |
| Port | 8000 |

**Catatan penting:**
- Waktu dicatat sesi: **13 Sep 2026**.
- Assistant (model) **tidak bisa melihat gambar** — keputusan pemilihan kamera harus dari user (mis. cek file `data/snapshots/cam_6.jpg`).
- **Windows PowerShell 5.1** — tidak mendukung `&&`; gunakan `cmd; if ($?) { cmd2 }`.
- Pastikan **hanya satu uvicorn** berjalan (dulu pernah ganda → aneh).

---

## 3. Struktur Proyek

```
STGM\
├── app\
│   ├── server.py            # Backend FastAPI (registry, /api, proxy HLS, MJPEG, AI, WS)
│   ├── ai_engine.py         # AIEngine: capture HLS -> YOLOv8 -> tracking -> stats
│   └── static\
│       ├── index.html       # Dashboard single camera (+ AI overlay & AI view)
│       ├── css\style.css    # layout 1 kamera + side panel + overlay
│       ├── js\app.js        # client hls.js + WebSocket AI + overlay canvas
│       └── vendor\hls.min.js# hls.js lokal (tanpa CDN)
├── models\
│   ├── yolov8s.pt            # model AKTIF: pretrained COCO (22 MB, 80 kelas, disaring ke kendaraan)
│   ├── yolov8n.pt            # cadangan ringan COCO (6.5 MB)
│   └── best.pt               # model kustom 6 kelas (sudah tidak dipakai)
├── data\
│   ├── cameras.json         # 82 ruas, 1308 kamera (hasil scrape)
│   └── snapshots\           # cam_6.jpg dll
├── scripts\
│   ├── scrape_cctv.py       # scraper daftar kamera Bina Marga
│   ├── launch_server.py     # start server detached (fallback system python)
│   ├── tool_snapshot_hls.py # snapshot manual (m3u8→segmen→cv2)
│   ├── grab_snapshot.py     # util lain (pernah gagal saat jmlive down)
│   └── snapshot_gates.py
├── requirements.txt         # fastapi, uvicorn, requests, bs4, opencv, ultralytics
├── run.bat                  # launcher: fallback python + firewall UAC + browse + uvicorn
└── server.log               # output uvicorn saat dijalankan via launch_server.py
```

---

## 4. State Data & Kamera

- **82 ruas tol, 1308 kamera** di `data/cameras.json`, diberi **ID global 0..1307** oleh `_build_registry()` di `server.py`.
- ID global dihitung **berurutan** dari urutan `ruas` → `cameras` di JSON.

### Kamera yang dipakai utama (SAAT INI)
- **gid 1113** — `KM 421 + 800 - A/B (GT. Manyaran)`, ruas **Semarang A/B/C**. Lokasi = gerbang tol, lalu lintas ramai (banyak deteksi).
  - Stream: `https://jmlive.jasamarga.com/hls/13/0b80eb50-5d8d-456c-8aaf-e82df7a1a2f7/index.m3u8` (UUID diperbarui 22 Okt 2026 via watchdog; rotasi **sangat cepat** — 3 UUID mati berturut-turut dalam 1 minggu: `f7ab3b64-…` → `c7dafc48-…` → `e69fcda0-…` → `0b80eb50-…`)
  - **Peringatan UUID rotasi:** UUID berganti setiap beberapa jam/hari. Jika "menghubungkan terus": re-scrape `binamarga.pu.go.id/contents/cctv_tol/?id_ruas=semarang-abc`, cari blok sekitar label "GT. Manyaran", ambil UUID `hls/13/<uuid>/index.m3u8` terbaru, update `cameras.json`.
  - Dipilih user pada sesi ini (sebelumnya gid 1115 Ujung Krapyak).

### Kamera yang sempat dipakai / dikenal
- **gid 1122** — `KM 432 C + 700 - C/Med (JPO Mrican 2)`, ruas Semarang A/B/C.
  - Stream lama: `https://jmlive.jasamarga.com/hls/13/737b14d1-03f4-475a-bc1b-c774059f8e57/index.m3u8`
- **gid 6** — `GERBANG TOL CAKUNG`, ruas `6 Tol Dalam Kota`, host `camera.jtd.co.id`.
  - Stream: `https://camera.jtd.co.id/camera/share/tios/2/81/index.m3u8`
  - **Bisa diakses browser langsung** karena host kirim `Access-Control-Allow-Origin: *` tanpa butuh header khusus.
  - Foto cek: `data/snapshots/cam_6.jpg`.
- Semarang-Solo (TMJ): gid 1138 (KM 430+200), 1139 (437+800), 1140 (486+500) — host jmlive, dulu down.

---

## 5. Penemuan Teknis Penting (sumber CCTV)

### Host & CORS
| Host | Akses | Kebutuhan khusus |
|---|---|---|
| `camera.jtd.co.id` | langsung dari browser (ACAO `*`) | tanpa header tambahan |
| `jmlive.jasamarga.com` | **harus via server-proxy** (browser tak bisa) | butuh cookie sesi `PHPSESSID` dari halaman Binamarga; load-balancer sering 502/body kosong |
| Host lain terverifikasi hidup | `pub2.hk-opt.com`, `cctv.kkdm.co.id`, `cctv.citramarga.com`, `www.tjt-info.co.id` | — |

### Header upstream yang dibutuhkan (server-side)
```
User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36
Accept: application/vnd.apple.mpegurl, application/x-mpegURL, */*
Referer : https://binamarga.pu.go.id/
Origin  : https://binamarga.pu.go.id
```
- Untuk jmlive: `Referer` = **root** `https://binamarga.pu.go.id/` (bukan sub-path cctv!) → ini yang membuat request berhasil.
- Cookie jmlive diambil dari `GET https://binamarga.pu.go.id/contents/cctv_tol/?id_ruas=semarang-abc`.

### Flaky-behavior host jmlive
- Load balancer: beberapa request 502/empty, beberapa valid.
- Solusi: `_fetch()` di server.py = **4x retry dengan jeda 1.5s + refresh cookie + invalidate session** → stabil 6/6 (awalnya ~30%).
- TTL cookie: 60 detik.

### UUID stream bisa ber-ROTASI
- Binamarga mengganti UUID kamera sewaktu-waktu. Saat kamera "mati" padahal halaman hidup → **scrape ulang halaman** untuk pasangan baru label→UUID.
- Contoh: JPO Mrican 2 lama `35505d32-...` → baru `737b14d1-...`.
- Script acuan: pola `re.findall(r'hls/13/([0-9a-f-]{36})', konten)` di dekat label.

---

## 6. Endpoint Backend (`app/server.py`)

| Route | Fungsi |
|---|---|
| `/` | dashboard index.html |
| `/api/info` | hostname, IP LAN, ringkasan URL akses |
| `/api/ruas?q=` | daftar ruas + jumlah kamera |
| `/api/cameras` | semua kamera + id global |
| `/api/cameras/{gid}` | detail satu kamera |
| `/api/ai/status` | **Baru** - statistik AI real-time terakhir (total, masuk, keluar, active, density, barrier, alerts, fps) |
| `/ws/ai` | **Baru** - WebSocket push statistik AI tiap 1.5 detik |
| `/proxy/hls/{gid}.m3u8` | playlist HLS yang di-rewrite segmennya ke `/proxy/hls/{gid}/...` |
| `/proxy/hls/{gid}/{rest:path}` | segmen `.ts` (proxy pakai cookie jmlive bila perlu) |
| `/video/{gid}.mjpeg` | MJPEG fallback (decode HLS segmen via cv2) — tidak dipakai utama |
| `/ai/video/{gid}.mjpeg` | **Baru** - MJPEG dari frame CCTV ber-annotasi deteksi YOLOv8 |

---

## 7. Perjalanan & Keputusan Streaming (KRITIS)

### Masalah "menghubungkan terus" yang berulang-ulang
Kronologi & akar masalah yang ditemukan:
1. **Versi awal** pakai `<video>` + hls.js dari CDN + proxy. Datang keluhan *"menghubungkan terus"*.
2. Sempat disalahkan sebagai "hls.js tidak stabil" → diputuskan pindah ke **MJPEG** (`/video/{gid}.mjpeg`, `<img>`).
3. Setelah dicek mendalam ternyata penyebab sebenarnya meliputi kombinasi:
   - **MJPEG hanya ~1 frame per 8 detik** karena segmen upstream lambat (5–7 dtk/fetch) + diproses sekuensial → terlihat macet.
   - `<img>` multipart **`onload` tidak selalu di-trigger** → placeholder "Menghubungkan" tidak pernah hilang walau video sebenarnya jalan.
   - **hls.js tidak dipanggil `video.play()`** setelah attach → player tersangkut (bug utama versi awal yang sebenarnya baik).
4. **Keputusan akhir: kembali ke hls.js** dengan perbaikan:
   - Panggil `video.play()` (setTimeout 800ms & 2500ms) + auto-play muted.
   - hls.js **lokal** di `/static/vendor/hls.min.js` (unduh dari jsdelivr v1.5.13, 413KB) — tanpa CDN.
   - Buffering config cukup besar; watchdog pindah-sumber tiap 45 dtk bila tak pernah *playing*.
   - `playing`/`loadeddata` → markOnline; `waiting`/`stalled` → markBuffering.
5. Untuk kamera jmlive: karena butuh cookie, sumber wajib proxy (saat ini gid 1115): `SOURCES=["/proxy/hls/1115.m3u8"]`.

### Mengapa MJPEG masih disimpan
- Fondasi untuk pipeline YOLO (sudah dapat frame via cv2), dan fallback darurat.

---

## 8. Rencana / Next Steps

1. ✅ **YOLOv8 pipeline** — sudah terintegrasi (`app/ai_engine.py` + `models/yolov8s.pt`).
2. ✅ **WebSocket real-time stats** — `/ws/ai` push stats tiap 1.5 detik, frontend menerima.
3. ✅ **Dashboard stats + alerts** — stat cards, alert list, badges, barrier overlay semua terhubung.
4. ✅ **Overlay canvas** — tombol "🔍 Deteksi AI" menampilkan kotak bounding box di atas video.
5. ✅ **AI View** — tombol "🎥 View AI" mengganti video dengan stream MJPEG ber-annotasi.
6. **Buka firewall** (manual, perlu admin):
   `netsh advfirewall firewall add rule name="SmartTollDash" dir=in action=allow protocol=TCP localport=8000`
7. ✅ **Model aktif diganti ke pretrained COCO** — `yolov8s.pt` (lihat "Ganti `best.pt` → COCO"). Conf tetap 0.18.
8. ✅ **ByteTrack (ID unik kendaraan)** — aktif via `model.track(tracker="bytetrack.yaml", persist=True)`. ID stabil per kendaraan, ditampilkan di overlay sebagai `label #id`. Fallback otomatis ke centroid tracker bila tracker error (butuh paket `lap`).
8b. ✅ **ROI area jalan (poligon interaktif)** — tombol `🗺️ ROI` di kontrol video: klik titik-titik di video untuk membentuk poligon jalan → `💾 Simpan ROI`. Poligon disimpan di `data/roi.json` (koordinat ternormalisasi 0..1) via API `GET/POST /api/roi/{gid}`, dan diterapkan engine: deteksi dihitung hanya bila **titik kontak jalan** (dasar box) ada di dalam poligon. Karena asisten tidak bisa melihat gambar, batas jalan ditentukan user lewat klik.
8c. ✅ **Garis hitung (counting line) kendaraan besar → gerbang** — tombol `📏 Garis Hitung` di kontrol video: klik **2 titik** untuk menggambar garis melintang jalan → `💾 Simpan Garis`. Garis disimpan di `data/countline.json` via `GET/POST /api/countline/{gid}` (field `points`, `enabled`, `flip`). Engine menghitung kendaraan yang **melintasi garis ke sisi gerbang** (panah oranye di overlay). Arah default = sisi bawah garis; tombol **`⇅ Balik Arah`** (`flip`) membalik ke sisi atas. Counter: `gate_count` (semua kendaraan) & `gate_big_count` (bus/truk/van) ditampilkan sebagai kartu **"Besar → Gerbang"**. Track yang melintas dihitung **sekali** (tidak dobel walau bolak-balik), arah menjauhi gerbang tidak dihitung. Push WebSocket dipercepat ke **~0.25 dtk** agar overlay & ROI/garis mulus.
9. **ROI line khusus masuk/keluar** — sekarang pakai heuristik "centroid baru muncul = masuk"; pertimbangkan garis ROI fisik jika tahu arah aliran kendaraan.
10. **Multi-camera AI** — saat ini hanya gid 1115; bisa ditambah kamera lain dengan engine instance kedua.
11. **WebSocket kompresi / delta update** — untuk skala besar, push data lebih efisien.

---

---

## 9a. Watchdog UUID otomatis (`scripts/watchdog_uuid.py`)

**Aktif** sejak sesi ini — dipakai mencegah kamera GT. Manyaran mati karena UUID stream sering berotasi.

- **Cara kerja:** cek kesehatan stream via proxy lokal tiap 12 detik → 3× gagal beruntun → scrape halaman Binamarga (`?id_ruas=semarang-abc`) → ambil UUID terdekat label kamera → cek hidup langsung ke jmlive → update `data/cameras.json` → restart uvicorn. Ada gap minimal 120 detik antar restart (anti-loop).
- **Run/stop:**
  - `python scripts\launch_watchdog.py` — **cara disarankan**: spawn watchdog sebagai proses detached (log stdout → `data\watchdog_stdout.log`, PID → `data\watchdog.pid`).
  - `python scripts\watchdog_uuid.py` (foreground) — atau sudah berjalan detached via PID di `data\watchdog.pid`.
  - `python scripts\watchdog_uuid.py --stop` — hentikan.
  - `python scripts\watchdog_uuid.py --once` — cek 1×; `--force` — paksa rotasi (debug).
- **Catatan:** `Start-Process` dari shell tool sering tidak benar-benar detached → proses mati saat shell keluar. Pakai `launch_watchdog.py` (DETACHED_PROCESS).
- **Log:** `data\watchdog.log`.
- **BUG diperbaiki (14 Okt 2026):** `_pick_python()` dulu hanya menjalankan `import sys` tanpa cek exit-code sehingga salah memilih `.venv` yang rusak (menunjuk `C:\Program Files\Python314` yang tak ada) → server gagal start. Kini menguji `import fastapi, uvicorn, cv2` **dan** memeriksa `returncode == 0`, fallback ke python system. (Sama seperti `launch_server.py`.)
- Jika dashboard "mati mendadak padahal tadi sehat" → cek `data\watchdog.log`; biasanya watchdog sudah memperbaiki otomatis dalam <1 menit.

## 9. Cara Menjalankan Server (detach/background)

```powershell
# stop semua uvicorn lama
Get-CimInstance Win32_Process -Filter "Name='python3.11.exe' or Name='python.exe'" |
  Where-Object { $_.CommandLine -match 'uvicorn' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

# start detached (tidak hang shell); auto-pilih python jika .venv rusak
python scripts\launch_server.py
#   ^ script spawn uvicorn + watchdog UUID sebagai proses terpisah, log → server.log
#   ^ (watchdog hanya di-spawn bila belum ada proses hidup di data\watchdog.pid)

# cek log
Get-Content "D:\DATA RAMA\COOLYEAHH\UNNES (MATA KULIAH SEMESTER)\Capstone\STGM\server.log" -Tail 15
```
> Jangan pakai `Start-Process ... | Out-Null` + sleep langsung di satu command bash — cenderung membuat tool hang oleh timeout. Pakai `scripts/launch_server.py`.

### Catatan environment (2026-09-13)
- Machine sekarang **LENOVO**, Python dari MS Store **3.11.9** (`C:\Users\LENOVO\AppData\Local\Microsoft\WindowsApps\python.EXE`).
- `.venv` lama dibuat untuk Python 3.14 (base dihapus) → **sudah tidak bisa dipakai**; semua paket tersedia di python system 3.11.
- `launch_server.py` dan `run.bat` sudah diubah: cek `.venv` dulu, kalau rusak fallback ke `python` (PATH).

---

## 10. Catatan yang Berguna

- Snapshot untuk cek visual: `data/snapshots/` — buat via `scripts/tool_snapshot_hls.py` (referensi cara decode segmen HLS dengan cv2).
- `_debug_hls.py` (tertulis di temp `C:\Users\Riz\AppData\Local\Temp\opencode\_debug_hls.py`) = pola debug: fetch playlist → segmen → decode cv2 → itung frame/segmen.
- File util debug lain relevan (di temp):
  - `test_proxy_1122.py` (uji playlist proxy gid 1122)
  - `probe_jmlive.py` (probe pola flaky jmlive)
  - `map_label_uuid.py` (petakan label → UUID terbaru dari halaman semarang-abc)
- Registry di-load saat import — **setiap ubah `cameras.json` wajib restart server**.
- Kamera lain yang mungkin kemungkinan besar dirotasi juga → kalau kamera lain mati, selalu re-scrape dulu halaman `cctv_tol` terkait.

---

## 11. AI Pipeline (sudah diintegrasikan)

### Struktur file baru
```
STGM/
├── models/
│   ├── yolov8s.pt            # model AKTIF: pretrained COCO (22 MB, 80 kelas, disaring ke kendaraan)
│   └── best.pt               # model kustom 6 kelas (cadangan)
├── app/
│   └── ai_engine.py          # AIEngine: capture + YOLO predict + centroid tracking
└── ...                       # (lainnya sama)
```

### Ganti `best.pt` → model pretrained COCO (sesi ini)
- **Masalah:** dataset training kustom terlalu kecil → `best.pt` gagal mendeteksi kendaraan di CCTV skala kecil (uji 6 frame: `best.pt` = 0 deteksi).
- **Solusi:** pakai `models\yolov8s.pt` (pretrained COCO 80 kelas, diunduh dari ultralytics). Uji 6 frame live:
  | Model | Deteksi | max-conf rata² | dt/frame |
  |---|---|---|---|
  | `best.pt` | 0 | 0.00 | 1.11s |
  | `yolov8n.pt` | 5 (car) | 0.149 | 0.99s |
  | **`yolov8s.pt`** | **16 (truk 6, mobil 6, bus 4)** | **0.633** | **1.58s** |
- **Implementasi:** `ai_engine._build_class_map()` memetakan `model.names` (COCO: car→mobil, motorcycle→motor, bus→bus, truck→truk, bicycle→sepeda; kustom idem) dan hanya mempertahankan kelas kendaraan (buang false positive "traffic light"). `server.MODEL_FILE` = `models\yolov8s.pt`. Bisa balik ke `best.pt` cukup dengan ubah `MODEL_FILE`.
- **Barrier** dipicu oleh `bus`/`truk`/`van` — di COCO tersedia bus & truck (dan van milik best.pt).
- **Conf threshold:** `_CONF = 0.18` — WAJIB rendah! CCTV gid 1115 (dan 1122) hanya **640x480**, kendaraan kecil; deteksi valid muncul di conf 0.19-0.35 (pretrained lebih yakin, bus/truk 0.65+). (Pernah terset 0.45 → tidak ada kendaraan terdeteksi sama sekali)
- **Img size:** 640 — **jangan pakai imgsz=1280** untuk frame kecil 640x480 (justru merusak deteksi)
- **Latency:** ~1.0-2.0 detik per frame (CPU, Python 3.11, torch 2.12); actual fps 0.8-1.5

### Alur kerja AI
0. **Dua thread terpisah** (sejak perbaikan "bounding box beku"):
   - **Thread fetch** (`_segment_loop`): fetch playlist HLS → segmen terbaru → decode **`_FRAMES_PER_SEG`=30 frame** (hampir seluruh frame segmen 4 dtk) → masukkan ke **antrean** `deque(maxlen=_FRAME_QUEUE=30)`. Retry internal; kalau upstream 502/body-kosong, antrean tetap berisi frame terakhir sukses.
   - **Thread prediksi** (`_loop`): `popleft()` satu frame dari antrean → YOLO predict → tracking → stats. Tiap frame dianalisis **tepat sekali** (sebelumnya frame terakhir dibaca berulang → angka fps sempat tidak jujur).
1. Background thread fetch playlist HLS (kamera gid 1115) → ambil segmen .ts terbaru
2. Decode .ts → ambil frame terakhir via cv2
3. YOLO predict → kotak deteksi + class + confidence
4. Centroid tracking → match antar frame:
   - Centroid baru muncul → "masuk" (total++)
   - Centroid hilang > 6 frame → "keluar"
   - Centroid tetap → "aktif"
5. Kepadatan = `active / 12 × 100%` (capped 100%)
6. Jika deteksi bus/truk/van → barrier = True selama 8 detik + alert tercatat
7. Update `self._stats_snapshot` (deteksi dinormalisasi 0-1 untuk overlay canvas)
8. WebSocket push stat snapshot tiap 1.5 detik ke frontend

**Fitur yang dihapus:** 🎥 **View AI** (MJPEG ber-annotasi). Overlay "🔍 Deteksi AI" (canvas) sudah cukup —
box digambar browser dari `detections` via WebSocket, videonya tetap live HLS. Endpoint
`/ai/video/{gid}.mjpeg`, `AI.frame()`, dan penggambaran kotak di server dihapus (hemat CPU).

**Statistik dashboard (diubah sesi ini):** kartu = **Total Kendaraan/Hari** (`total`, reset tengah malam), **Dalam Area** (`active`, = jumlah track), **Menuju Gerbang** (`toward_gate`, = track yang centroid bergerak ke bawah ≥ `_TOWARD_GATE_MOVE`=2 px/frame lewat `prev_cy`), **Kendaraan Besar** (`big`, = track baru label bus/truk/van sejak tengah malam), **Status Palang** (`barrier`). `masuk`/`keluar`/`density` tetap dihitung di API tapi tak ditampilkan lagi.

**Catatan fps:** `fps` di status = frekuensi prediksi aktual. **Sesi ini: GPU GTX 1650 aktif** (install torch `2.6.0+cu124`; sebelumnya torch 2.12.1+cpu). Benchmark:
  - yolov8s @640: CPU 1.26s/frame (0.8fps) → **CUDA 52ms (19fps)** — 24× lebih cepat
  - yolov8n @640: CPU 0.67s → CUDA 61ms (~16fps, kok lebih lambat dari s? variasi CPU turbo/thermal)
- `AI_TARGET_DPS` dinaikkan 1.0 → **10.0** (batas nyata sekarang asupan HLS segmen, bukan model).
- FPS live terverifikasi **13–18** (total 46→65, aktif 23, big 30 dalam ~40 detik) setelah engine memakai GPU + antrean frame.
- **Konfigurasi final (GPU aktif):** `_FRAMES_PER_SEG=30`, `_FRAME_QUEUE=30`, `AI_TARGET_DPS=18.0`. FPS live terverifikasi **14–17**, penghitung kendaraan naik ~1 kend/menit-> ~35 track baru dalam 35 dtk (gerbang tol ramai).
- **Batas jujur:** HLS jmlive mengirim **1 segmen ≈ 3–4 detik** video; throughput analisis 15–17 fps berarti hampir **setiap frame** video dianalisis, dengan delay ~1–3 detik. RTSP tidak tersedia (port 554/8554 tertutup, tidak ada "rtsp" di HTML Binamarga) → 10 Hz *live* tidak mungkin dari sumber ini; HLS adalah batasnya.

### Warna kelas (BGR di backend, hex di frontend)
| Kelas | BGR (OpenCV) | Hex (CSS) |
|---|---|---|
| mobil | (56, 189, 248) | #38bdf8 (biru) |
| motor | (251, 191, 36) | #fbbf24 (kuning) |
| bus | (248, 113, 113) | #f87171 (merah) |
| pickup | (52, 211, 153) | #34d399 (hijau) |
| truk | (244, 63, 94) | #f43f5e (rose) |
| van | (167, 139, 250) | #a78bfa (ungu) |

### Parameter tracking (di `app/ai_engine.py`)
| Konstanta | Nilai | Keterangan |
|---|---|---|
| `_MAX_ACTIVE` | 12 | Baseline kendaraan max untuk skala kepadatan |
| `_MATCH_DIST` | 220 px | Jarak centroid antar frame untuk dianggap kendaraan sama |
| `_MAX_MISS` | 6 | Frame tanpa match sebelum track dianggap "keluar" |
| `_BARRIER_HOLD_S` | 8 s | Waktu alert barrier bertahan setelah big vehicle terdeteksi |

### Endpoint terkait
- `GET /api/ai/status` → JSON snapshot (snapshot lengkap + kamera info)
- `WS /ws/ai` → Push snapshot JSON setiap 1.5 detik
- `GET /ai/video/1115.mjpeg` → Stream MJPEG ber-annotasi (hanya gid 1115)

## Menjalankan AI tanpa web (runner Python langsung)

Script `scripts/run_ai.py` memakai engine yang sama (`app/ai_engine.py`): YOLO + ByteTrack +
ROI + counting line + auto day/night. Tidak perlu uvicorn/browser.

```powershell
cd "D:\DATA RAMA\COOLYEAHH\UNNES (MATA KULIAH SEMESTER)\Capstone\STGM"
python scripts\run_ai.py                     # live GT Manyaran (gid 1113), window OpenCV
python scripts\run_ai.py --headless          # tanpa window (log statistik saja)
python scripts\run_ai.py --model day         # paksa model siang
python scripts\run_ai.py --model night       # paksa model malam
python scripts\run_ai.py --camera stikubank  # cari kamera dari label
python scripts\run_ai.py --source 0          # webcam laptop
python scripts\run_ai.py --source video.mp4 --no-roi --no-line
python scripts\run_ai.py --headless --duration 60 --record out.mp4
python scripts\run_ai.py --list-models
python scripts\run_ai.py --list-cameras manyaran
```

- Tekan `q`/`ESC` di window atau `Ctrl+C` di terminal untuk berhenti.
- `q`=quit, `--dps` target frame/detik (default 13), `--conf`/`--imgsz` override parameter.
- Model `auto` memilih day/night otomatis (jam + kecerahan), ByteTrack tetap aktif.
- **Jangan jalankan bersamaan dengan web server di laptop 16 GB**: dua proses torch bisa
  menghabiskan commit memory (gejala: `OpenBLAS error: Memory allocation failure`).
  Matikan uvicorn dulu bila memori/VRAM sempit.


### Viewer saat OpenCV headless (tanpa GUI)

Di mesin ini terpasang `opencv-python-headless` (GUI: NONE), sehingga `cv2.imshow` error.
`run_ai.py` sekarang mendeteksi itu otomatis dan beralih ke **MJPEG browser**:

```powershell
python scripts\run_ai.py                 # otomatis fallback -> http://127.0.0.1:8081/
python scripts\run_ai.py --mjpeg          # paksa viewer browser
python scripts\run_ai.py --mjpeg-port 8090
python scripts\run_ai.py --record out.mp4 # alternatif: simpan video overlay
```

Jika ingin window OpenCV asli (opsional, perlu internet):

```powershell
python -m pip uninstall -y opencv-python-headless
python -m pip install --force-reinstall --no-deps opencv-python==4.13.0.92
```


### Tampilan "patah-patah" (viewer)

Penyebab: MJPEG hanya menampilkan frame yang **sudah diproses AI**, dan segmen HLS datang
tiap ~2,4 dtk. Dulu buffer segmen selalu **dibuang** saat segmen baru datang, sehingga sisa
frame terlewat -> gambar loncat/beku. Sekarang `run_ai.py` default memakai **buffer ahead**:
segmen diantrekan berurutan + pacing adaptif, jadi playback kontinu.

```powershell
python scripts\run_ai.py                 # halus (default, delay +-1-2 dtk)
python scripts\run_ai.py --low-latency   # delay minimum, tampilan bisa patah-patah
```

Catatan: jalankan tanpa web server agar AI bisa ~12-13 fps (setara fps sumber).


### Perbaikan akar masalah "patah-patah" (frame hilang)

1. **`_decode_frames` salah pakai `CAP_PROP_FRAME_COUNT`.**
   Untuk segmen .ts jmlive, OpenCV melaporkan 70 frame padahal nyata 32.
   Akibatnya hanya ~15 dari 32 frame per segmen yang ter-decode. Sekarang semua
   frame dibaca satu pass lalu di-subsample di memori bila perlu -> 32 frame/segmen.

2. **Cadangan buffer (lead) ~7 detik.**
   Fetchor sengaja mulai 2 segmen di belakang live edge, jadi selalu ada
   cadangan ~3 segmen (112 frame, `--buffer`). Ini menutupi jitter upstream.

3. **Upstream kadang hang 18 detik** (terukur pada segmen tertentu).
   Timeout fetch sekarang (4,6) dtk x 2 percobaan; kalau segmen macet, segmen
   itu dilewati dan picker lompat ke dekat live edge -> playback tidak membeku.

4. **Pacing disetel ke laju sumber** (~13,5 fps; sumber 32 frame / 2,3 dtk).
   Hasil ukur viewer MJPEG: 13,25 fps, gap rata-rata 75 ms, tidak ada gap > 200 ms
   dalam 12 detik pengamatan.

Trade-off: delay naik ~7 dtk. Untuk delay minimum pakai `--low-latency`
(tampilan bisa patah-patah lagi). Atur cadangan dengan `--buffer 64` (lebih responsif)
atau `--buffer 160` (lebih tahan gangguan).


### Kenapa dashboard terasa delay dibanding run_ai.py

Terukur: video dashboard tertinggal **~11 dtk** dari jam yang di-burn-in di stream.

Penyebab:
1. Playlist upstream menulis `#EXT-X-TARGETDURATION:10` padahal segmen nyata 1,7-2,4 dtk.
   hls.js memakai `liveSyncDurationCount x TARGETDURATION` (=10 dtk) untuk live sync.
   -> proxy sekarang menghitung ulang TARGETDURATION dari EXTINF (jadi 3), dan app.js
   memakai `liveSyncDuration: 2.5`, `liveMaxLatencyDuration: 5`, `maxLiveSyncPlaybackRate: 1.5`.
   Hasil ukur: delay turun ke ~4,5-5 dtk dan stabil (tidak menumpuk).
2. Bbox dashboard digambar di browser dari AI yang membaca stream **terpisah** dari video
   (dua jam berbeda). Di run_ai.py bbox dibakar ke frame yang sama -> selalu sinkron.
3. Push WebSocket 0,25 dtk (4 Hz) untuk video 13,6 fps -> bbox bergerak per 250 ms.
   Sekarang 0,08 dtk (~12 Hz).
4. `AI_TARGET_DPS` 13,0 < laju sumber 13,6 -> AI tertinggal. Sekarang 16,0.
   Terukur proc 12,5 fps (min 10,7), antrean kosong 2/20 sampel (sebelumnya 10/50).

Catatan: segmen HLS harus selesai dulu sebelum bisa diunduh, jadi AI selalu
~1 segmen (2,3 dtk) di belakang live. Solusi paling sinkron: dashboard menampilkan
stream MJPEG yang sudah ada bbox-nya (satu jam), seperti run_ai.py.

### Stream AI di dashboard (MJPEG dengan bbox menyatu)

Dashboard sekarang default menampilkan `/video/1113.ai.mjpg` -> frame yang sama
yang diproses YOLO, dengan ROI, garis hitung, bbox+label, dan HUD dibakar ke frame.
Satu decoder + satu jam: kotak deteksi tidak mungkin bergeser dari kendaraan.

- Tombol **🖼️ Stream AI** di toolbar (aktif = AI, nonaktif = HLS biasa).
  Pilihan disimpan di `localStorage` key `stgmStreamMode` (`ai` default, `hls`).
- Mode AI mematikan player HLS dan overlay canvas. Tombol **🔍 Deteksi AI**,
  **ROI**, dan **Garis Hitung** otomatis kembali ke HLS karena butuh overlay interaktif.
- `_AiMjpegStream` di `app/server.py`: encoder JPEG lazy, mulai saat penonton
  pertama, berbagi frame terakhir ke semua penonton, berhenti 15 dtk setelah
  penonton terakhir (hemat CPU).
- Fallback: kalau belum ada frame AI dalam 12 dtk, dashboard otomatis balik ke HLS
  dan menampilkan catatan. Muat ulang halaman tetap menghormati mode tersimpan.
- Hanya untuk gid 1113 (`AI_GID`); gid lain -> 404, tanpa OpenCV -> 503.

Hasil ukur (GT. Manyaran, malam):
- Endpoint MJPEG: 12,2 fps, gap median 76 ms, JPEG valid (uji socket 6,5 dtk).
- Delay vs jam burn-in: AI ~6,5-7 dtk, HLS ~5 dtk. Selisihnya ~1 segmen (2,3 dtk)
  karena seluruh segmen harus selesai diunduh + diproses sebelum frame terbaru tampil.
  Ini batas fisik HLS; bbox selalu menempel karena satu frame.
- `scripts/run_ai.py` tetap berdiri sendiri (renderer sama dari `app/overlay.py`),
  jangan dijalankan bersamaan dengan server web (RAM 16 GB).

### Update: anti-freeze + watchdog stream AI

- Polling playlist mode low-latency dipercepat (0,10 dtk setelah ingest sukses,
  0,20 dtk saat belum ada segmen baru) supaya segmen berikutnya sudah terunduh
  sebelum buffer habis. Hasil: delay turun dari ~6,5-7 dtk menjadi **~5 dtk**
  (HLS ~5 dtk), fps 12,5-13,3, gap median ~74 ms (satu gap >200 ms saat batas segmen).
- `<img>` MJPEG **tidak** memicu event saat server berhenti mengirim frame, jadi
  dashboard memakai watchdog piksel: strip bawah frame (banner timestamp) di-hash
  tiap 3 dtk; kalau tidak berubah >9 dtk -> status Buffering + `src` disambung ulang
  (cache-buster). Sudah diuji dengan menyuntik gambar statis: `reloads=1` dan
  stream pulih otomatis. Debug: `window.__stgmAiWatch` (`ticks`, `sig`, `reloads`).
- `app.js` di-load dengan versi (`/static/js/app.js?v=5`) supaya perubahan tidak
  tertahan cache browser.

Catatan operasional: `scripts/watchdog_uuid.py` hanya memantau stream upstream
dan merotasi UUID; **bukan** supervisor proses server. Kalau uvicorn mati, jalankan
lagi `python scripts/launch_server.py`. Health endpoint `/health` memang 404
(tidak dipakai watchdog).

### Update: dashboard AI-only + editor ROI/garis di atas stream AI

- Dashboard **hanya** memakai `/video/1113.ai.mjpg`. Elemen `<video>`, player HLS,
  tombol "Stream AI", dan tombol "Deteksi AI" (overlay bbox di browser) dihapus.
  `hls.min.js` tidak lagi dimuat. Statistik tetap lewat WebSocket `/ws/ai`.
- ROI dan garis hitung sekarang diedit **langsung di atas stream AI**: kanvas
  transparan (`#aiCanvas`) menimpa `<img>`, `pointer-events` hanya aktif saat
  mode edit. Klik dipetakan ke koordinat 0..1 dengan koreksi letterbox
  `object-fit: contain`. Saat idle kanvas dibiarkan kosong karena ROI/garis/bbox
  sudah dibakar di stream.
- Mode edit ROI dan garis saling eksklusif; Simpan memanggil endpoint lama
  (`POST /api/roi/1113`, `POST /api/countline/1113`) yang langsung memanggil
  `AI.set_roi`/`AI.set_line`, jadi gambar burned-in berubah < 1 dtk tanpa reload.
- Diuji: editor ROI 3 titik + garis 2 titik tampil di kanvas, simpan tanpa
  perubahan mengembalikan nilai identik, dan perubahan ROI via API langsung
  tercermin di `AI.status()` (lalu dikembalikan ke nilai semula).
- `app.js` versi `?v=7`. Tidak ada error console; tidak ada request HLS dari
  browser (AI engine tetap mengambil segmen HLS di server).

### Update: garis hitung kendaraan menuju gerbang

- **Diagnosis**: garis hitung sudah menghitung lintasan (25 track / 75 dtk pada
  uji), tetapi (a) garis lama hanya pendek di lajur paling kiri sehingga counter
  baru bertambah saat kendaraan tiba di dekat gerbang, dan (b) kartu dashboard
  "Menuju Gerbang" selalu **0** karena `toward_gate` memakai asumsi centroid
  bergerak **ke bawah** (`cy - prev_cy >= 2`), padahal arus kendaraan di kamera
  ini bergerak **ke atas-kiri menuju gerbang** (`cy` menurun).
- `toward_gate` sekarang dihitung dari perpindahan **tegak lurus garis hitung**
  ke sisi gerbang (`prev_cx` + `prev_cy`, normal garis, arah mengikuti `flip`),
  jadi tidak lagi bergantung pada asumsi atas/bawah.
- Garis hitung `data/countline.json` 1113 diperbarui menjadi garis melintang
  penuh jalan, tegak lurus arus: `[[0.4616,0.7380],[0.5431,0.5034]]`,
  `enabled=true`, `flip=true`. Uji 75 dtk: semua 25 track yang menuju gerbang
  melintas di dalam segmen (t=0.16..0.86), counter naik 25-26.
- `set_line` menandai `_line_dirty`; frame berikutnya me-reset `side` semua track
  supaya edit garis tidak memicu lonjakan hitungan palsu (diuji: simpan garis
  tanpa perubahan dan geser garis -> delta 0-1).
- Dashboard: kartu `Menuju Gerbang` diganti label **"Melintas → Gerbang"** dan
  kini menampilkan `gate_count` kumulatif (bukan `toward_gate` sesaat).
  `Besar → Gerbang` tetap `gate_big_count`. `app.js?v=8`.
- Verifikasi setelah restart: `proc_fps` ~9,6; `toward_gate` 1-4 pada 177/188
  sampel; `gate_count` naik 14 dan `gate_big_count` naik 5 dalam 60 dtk; kartu
  dashboard = nilai API; tidak ada error console.

### Update: hapus badge judul, reset hitungan, kontrol palang manual

- Badge overlay `#1113 · KM 421 + 800 - A/B (GT. Manyaran)` di atas player dihapus
  (elemen `#videoBadge`, setter di `loadCamInfo`, dan CSS `.video-badge`).
  Nama kamera tetap ada di bar kontrol bawah video.
- Tombol baru di bar kontrol: **♻️ Reset Hitung**, **⬆️ Palang Naik**,
  **⬇️ Palang Turun**.
- `POST /api/ai/reset` -> `AI.reset_stats()`: mengosongkan `total`, `masuk`,
  `keluar`, `big`, `gate_count`, `gate_big_count`, `alerts`, dan alarm palang
  otomatis. Track/posisi aktif tidak dihapus, jadi "Dalam Area" tetap real-time.
- `POST /api/barrier/up` dan `POST /api/barrier/down` -> `AI.set_barrier_manual()`.
  State manual (`_barrier_manual`: null=auto, false=buka, true=tutup) menimpa
  status otomatis kendaraan besar. Overlay palang menampilkan
  "PALANG DITUTUP (MANUAL)" saat ditutup manual; badge `Barrier Control`
  menampilkan `Buka`/`Tutup`/`Alert`/`Aktif`.
- Frontend: konfirmasi sebelum reset, feedback tombol (`✓ Direset`, `✓ Naik`,
  `✓ Turun`), tombol palang aktif menandai state manual. `app.js?v=9`.
- Diuji via browser: badge hilang; 3 tombol ada; Palang Turun -> status HALANG,
  overlay manual, tombol aktif; Palang Naik -> Terbuka, overlay hilang; Reset ->
  total/gate/big/gate_big menjadi 0 (lalu naik lagi sesuai deteksi baru), alert
  dikosongkan; tidak ada error console.
- Catatan: `data/countline.json` sempat diubah di luar sesi ini (10:26:44) menjadi
  `[[0.2684977578475336,0.554559043348281],[0.38172645739910316,0.43348281016442447]]`
  (`flip=true`). Nilai itu dipertahankan (kemungkinan hasil edit pengguna) dan
  tidak ditimpa. Logika hitung tetap memakai garis tersimpan apa adanya.

### Update: statistik "Kecil → Gerbang", hapus alert & banner kendaraan besar

- Kartu statistik **Kendaraan Besar** diganti **Kecil → Gerbang**
  (`gate_small_count = gate_count - gate_big_count`, dihitung di engine).
  Susunan kartu sekarang: Total/Hari, Dalam Area, Melintas → Gerbang,
  Kecil → Gerbang, Besar → Gerbang, Status Palang.
- Panel **🚨 Alert Kendaraan Besar** dihapus dari `index.html`, fungsi
  `renderAlerts()` dan pemanggilannya dihapus dari `app.js`, CSS `.alert-*`
  dibersihkan. Data `alerts` masih ada di API (tidak dipakai UI).
- Banner overlay player **"KENDARAAN TINGGI DETEKSI"** dihapus. Palang otomatis
  tetap berfungsi (status `HALANG`), tetapi banner hanya muncul untuk penutupan
  manual: **"PALANG DITUTUP (MANUAL)"**.
- Teks konfirmasi reset & tooltip tombol disesuaikan (tanpa "kendaraan besar/alert").
  `app.js?v=10`.
- Diuji via browser: label kartu benar (11 kecil + 11 besar = 22 melintas),
  tidak ada panel alert/banner otomatis, Reset -> 0, Palang Turun -> banner
  manual + HALANG, Palang Naik -> banner hilang + Terbuka, tanpa error console.

### Update: akar masalah stream "ngadat" + perbaikan pipeline

Diagnosis:
- Sumber jmlive ~13,7 fps (32 frame per segmen 2,3–2,4 dtk), tetapi throughput
  unduhan per koneksi fluktuatif (~13–500 KB/s; satu segmen bisa 2–15 dtk).
- Versi lama menunggu **seluruh batch** unduhan (deadline 6 dtk) sebelum frame
  dimasukkan ke antrean. Satu segmen lambat memblokir ingest 6+ dtk; antrean
  frame terkuras -> video membeku lalu melompat. `dl_ms` selalu ~6000 ms.
- Penyebab bukan DNS/cookie/GIL: benchmark dari proses lain pada saat yang sama
  juga melambat ketika upstream sedang lambat.

Perbaikan (`app/ai_engine.py`, `app/server.py`):
- Unduhan **non-blocking**: pool tetap 4 worker (`ai-dl`), hasil masuk cache
  `_prefetch`; ingest hanya `_drain_ready()` (decode segmen yang sudah siap,
  berurutan) tanpa pernah menunggu segmen lambat.
- Playlist dipoll adaptif (0,8–2,2 dtk) dan hanya saat butuh; segmen yang gagal
  2× dilewati agar tidak memblokir antrean.
- `buffer_ahead=True` + pacing mengikuti laju sumber (`_src_interval` dari EXTINF),
  `_FRAME_QUEUE=160` (~11,7 dtk), target `AI_TARGET_DPS=13.7`.
- Session HTTP per-thread (`_JM_TLS`) untuk unduhan paralel; cookie TTL 300 dtk,
  fetch cookie di luar lock; timeout segmen 6 dtk / playlist 8 dtk (1–2 attempt).
- JPEG dashboard quality 72; diagnostik baru di `/api/ai/status`: `dl_ms`
  (median unduh segmen), `cache`, `inflight`, `decode_ms`, `ingest_ms`,
  `ingest_age`, `buf_drops`, `src_fps`, `buffer_ahead`.

Hasil ukur 120 dtk (dashboard MJPEG):
- Sebelum: ~10,3 fps, gap median 77,7 ms, p90 136 ms, **max 4,35 dtk**.
- Sesudah: **12,66 fps**, median 77,5 ms, p90 157 ms, p99 173 ms, **max 1,4 dtk**
  (hanya 2 kejadian >500 ms), antrean median 133/160. `dl_ms` median ~0,2–0,5 dtk.


### Update: bersihkan semua emoji dari dashboard (UI/UX tahap 1)

- Semua emoji/ikon dekoratif dihapus dari `index.html`, `app.js`, `style.css`:
  logo brand, ikon tombol (Muat Ulang, ROI, simpan, hapus, reset, palang),
  ikon judul panel, ikon placeholder video, dan ikon banner palang.
- Label diganti teks biasa: "Akses LAN", "Muat Ulang", "Simpan ROI",
  "Garis Hitung", "Balik Arah", "Reset Hitung", "Palang Naik", "Palang Turun",
  "Statistik Real-time", "Sistem AI".
- Elemen/CSS yang tak terpakai ikut dibersihkan: `.brand .logo`, `.barrier-icon`,
  `#barrierIcon`; flash tombol jadi "Direset"/"Gagal"/"Naik"/"Turun".
- Panah semantik `→` pada label statistik (Melintas/Kecil/Besar -> Gerbang) tetap.
- Verifikasi: pemindaian file = 0 emoji, HTML/JS yang diserve = 0 emoji,
  `node --check` OK, DOM `innerText` tanpa emoji, tanpa error console,
  tinggi header tetap 70 px (layout tidak berubah). `app.js?v=11`.

Catatan: saat verifikasi, upstream jmlive mengembalikan playlist kosong
(HTTP 200 tanpa segmen) sehingga stream AI menampilkan "Menghubungkan stream AI".
Ini gangguan upstream, bukan UI; watchdog memantau dan akan merotasi UUID.


### Update: integrasi palang fisik ESP32 + mode Otomatis/Manual

Perangkat keras (ESP32 + OLED + 2 ultrasonik + motor palang) kini dikendalikan
dari dashboard. IP tidak lagi ditulis di kode: diatur lewat panel
**Kontrol Palang (ESP32)** dan disimpan di `data/esp.json`.

Backend:
- Modul baru `app/esp_gate.py` (`EspGate`): klien HTTP ke ESP32.
  Perintah dikirim di thread sendiri (timeout 3 dtk), status dipantau tiap
  6 dtk, dan perintah identik dalam 1,5 dtk tidak dikirim dua kali.
- Endpoint baru:
  - `GET  /api/esp` -> `{ip, enabled, reachable, state, last_error, last_cmd}`.
  - `POST /api/esp` body `{ip, enabled}` -> simpan IP/aktifkan (validasi IP).
  - `POST /api/esp/test` body `{ip}` -> uji koneksi tanpa menyimpan.
  - `POST /api/barrier/mode` body `{mode: "auto"|"manual"}`.
- `POST /api/barrier/up` -> `AI.set_barrier_manual(False)` + ESP `/open`.
- `POST /api/barrier/down` -> `AI.set_barrier_manual(True)` + ESP `/close`.
- Thread `barrier-esp` memantau transisi status palang: `barrier=true`
  (kendaraan besar) -> `/close`; kembali normal -> `/open`.
- `AI.status()` sekarang menyertakan `barrier_mode` (`auto`/`manual`) dan
  `_ai_snapshot()` menyertakan `esp`.
- Mode manual mempertahankan status palang terakhir saat beralih dari auto,
  supaya palang tidak bergerak tanpa perintah operator.

UI:
- Bar kontrol baru: **Palang Otomatis** / **Palang Manual**.
  Mode otomatis: tombol **Palang Naik** dan **Palang Turun** disembunyikan.
  Mode manual: kedua tombol tampil dan langsung menggerakkan palang fisik.
- Panel **Kontrol Palang (ESP32)**: input IP, checkbox Aktifkan, tombol
  Simpan/Tes, dan status koneksi ("Terhubung - OK IDLE ..." / "Tidak
  terhubung: ..."). `app.js?v=13`.

Firmware:
- Sketch baru di `hardware/esp32_palang/esp32_palang.ino`.
- Perubahan dari sketch awal: endpoint `GET /status` (balasan
  `OK <STATE> d1=..cm d2=..cm`) untuk indikator koneksi. Logika motor,
  timer, ultrasonik, OLED, dan WiFiManager tetap sama.
- Cara pakai: upload sketch -> lihat IP di OLED -> masukkan IP di panel
  dashboard -> Aktifkan -> Simpan -> Tes.

Pengujian (server palsu di 127.0.0.1:8081):
- Simpan IP + aktif -> status "Terhubung", `/status` terbaca.
- Klik Palang Manual -> tombol Naik/Turun muncul; Turun mengirim `/close`
  (status HALANG + banner manual), Naik mengirim `/open` (Terbuka).
- Kembali ke Palang Otomatis -> tombol Naik/Turun hilang, tanpa error console.
- IP tidak valid ditolak `400 "IP/alamat ESP tidak valid"`.
- Konfigurasi uji sudah dikosongkan kembali; isi IP ESP32 asli dari panel.

Catatan: mode palang manual bersifat in-memory (kembali ke otomatis saat
server restart), sama seperti sebelumnya.

### Perbaikan: dashboard tidak memuat versi terbaru

Gejala: setelah menjalankan `scripts/launch_server.py` dan watchdog, dashboard
tetap menampilkan kode lama.

Akar masalah:
1. `launch_server.py` selalu menjalankan uvicorn baru tanpa menghentikan yang
   lama. Kalau port 8000 sudah dipakai, uvicorn baru gagal bind
   (`[Errno 10048]`) lalu mati, tetapi skrip tetap mencetak "server started".
   Browser tetap dilayani proses lama yang memakai kode lama.
2. Watchdog bisa berjalan lebih dari satu (pernah PID 3344 dan 12180). Dua
   watchdog dapat saling memicu restart server.
3. `index.html` disajikan tanpa `Cache-Control` dan `style.css` dimuat tanpa
   query versi, sehingga browser bisa memakai cache lama.
4. `run.bat` membuka browser sebelum server siap dan tidak menghentikan server
   lama.

Perbaikan:
- `scripts/launch_server.py` ditulis ulang: hentikan uvicorn lama (hanya proses
  `uvicorn` + `app.server`), tunggu port 8000 bebas (maks 25 dtk), jalankan
  server baru, verifikasi `/api/info` merespons (maks 90 dtk), tampilkan 25
  baris terakhir `server.log` bila gagal, lalu pastikan tepat satu watchdog
  (yang lama dihentikan, satu baru dijalankan setelah server siap). PID ditulis
  ke `data/server.pid` dan `data/watchdog.pid`.
- `scripts/watchdog_uuid.py`: pengaman satu-instance (`_other_watchdogs`),
  `--stop` menghapus pid file, `_restart_server` menunggu port bebas sebelum
  start, dan hanya menghentikan uvicorn `app.server`.
- `app/server.py`: middleware `Cache-Control: no-store` untuk `/` dan
  `/static/*`; `APP_BUILD` (mtime terbaru file app/static) di `/api/info` dan
  snapshot AI, plus `pid` dan `started_at`.
- `app/static/index.html`: `style.css?v=14`, `app.js?v=14`, dan baris
  **Versi Dashboard** (`#sysBuild`) di panel Sistem AI.
- `app/static/js/app.js`: menampilkan stempel build.
- `run.bat`: hentikan server lama, tunggu 2 dtk, buka browser otomatis setelah
  `/api/info` siap, baru jalankan uvicorn.

Verifikasi:
- Launcher dijalankan 2x berturut-turut: selalu 1 uvicorn + 1 watchdog, port
  dipakai ulang dengan benar.
- Watchdog kedua yang dijalankan manual langsung berhenti
  ("watchdog lain sudah berjalan (PID ...)").
- Header `/` dan `/static/js/app.js`: `Cache-Control: no-store, no-cache,
  must-revalidate, max-age=0`, `Pragma: no-cache`, `Expires: 0`.
- Dashboard memuat `app.js?v=14`, `style.css?v=14`, dan menampilkan Versi
  Dashboard `10-11-2026 19:38:44`; tidak ada error console.

Cara pakai: `python scripts\launch_server.py` (atau `run.bat`). Tab browser
lama cukup di-refresh sekali dengan Ctrl+F5; setelah itu tidak perlu karena
aset dikirim `no-store`.

### Fitur: pilihan sumber CCTV (Manyaran / ATP KM 67+200 B)

Dashboard kini punya pemilih **Sumber CCTV** di atas player:

- `KM 421 + 800 - A/B (GT. Manyaran)` -> gid 1113 (Semarang A/B/C)
- `ATP KM 67+200 B` -> gid 15 (Akses Tanjung Priok,
  `https://pub2.hk-opt.com/LiveApp/streams/356285838211375724458124.m3u8`)

Hanya kamera yang dipilih yang ditampilkan; engine AI juga dialihkan ke
kamera itu (bbox, ROI, garis hitung, dan statistik mengikuti kamera).

Backend:
- `data/active_camera.json` menyimpan pilihan terakhir (bertahan setelah
  restart dan berlaku untuk semua perangkat yang membuka dashboard).
- Endpoint baru:
  - `GET  /api/cameras/choices` -> daftar 2 pilihan + `active`.
  - `GET  /api/camera/active` -> kamera yang sedang dipilih.
  - `POST /api/camera/active` body `{gid: 15}` -> ganti kamera.
- `AI.set_source(gid)` mengganti sumber tanpa reload model: cache playlist,
  prefetch segmen, track, dan hitungan dibuang; frame sisa dari kamera lama
  ditolak lewat penanda `_source_gen`.
- ROI/garis disimpan per gid (`data/roi.json`, `data/countline.json`) dan
  dimuat ulang setiap kali kamera berganti.
- `/video/{gid}.ai.mjpg` hanya melayani kamera yang sedang aktif.
- Watchdog kini memeriksa `/proxy/hls/<gid aktif>.m3u8`, dan rotasi UUID
  jmlive hanya dilakukan saat kamera aktif adalah Manyaran (gid 1113).

UI (`app.js?v=15`, `style.css?v=15`):
- Deretan tombol **Sumber CCTV** (aktif ditandai hijau).
- Saat memilih kamera: mode edit ROI/garis ditutup, video disambung ulang,
  nama kamera dan statistik ikut berganti.
- Jika kamera diganti dari tab lain, dashboard mengikuti otomatis lewat
  snapshot WebSocket.

Perbaikan penting (bug lama yang ikut teratasi):
- Generator MJPEG kini berhenti sendiri setelah 12 dtk tanpa frame baru.
  Sebelumnya, saat upstream mati, setiap percobaan sambung ulang browser
  menahan satu thread worker selamanya; setelah ~40 percobaan seluruh
  threadpool habis dan **semua endpoint sync (termasuk halaman) hang**.
  Ini penyebab server sempat tidak merespons walau `/health` tetap 404 cepat.
- Header `Cache-Control: no-store` juga dipasang untuk `/api/*`.

Pengujian:
- Ganti ke ATP: `proc_fps` ~11-13, `gid=15`, video 480x360 tampil (JPEG valid).
- Ganti ke Manyaran: `proc_fps` 0 (upstream 502, bukan bug) dan tidak ada
  frame lama yang terbawa (fps tidak lagi "hantu").
- `/video/15.ai.mjpg` mengembalikan 404 saat kamera aktif 1113.
- 45 koneksi stream beruntun tidak lagi membuat `/api/info` hang.
- UI: 2 tombol pilihan, status aktif benar, `LIVE · AI` setelah frame pertama,
  tidak ada error console.
- Watchdog tetap 1 proses; setelah pindah ke ATP log menunjukkan
  "stream sehat" untuk gid aktif.

### Catatan tambahan (verifikasi akhir)

- OSD di pojok kiri atas frame (mis. "KM 67+200 B 2026-11-10 20:40:37" pada
  kamera ATP) adalah **teks bakar dari CCTV upstream**, bukan dari aplikasi.
  Dibuktikan dengan mengambil frame mentah langsung dari m3u8 ATP (tanpa
  overlay) - OSD sudah ada di sana. `app/overlay.py` hanya menggambar ROI,
  garis hitung, bbox+label, dan HUD; tidak pernah menggambar nama kamera.
- Subjudul header (`#brandSub`) kini mengikuti kamera aktif, contoh
  "ATP KM 67+200 B · Akses Tanjung Priok" atau
  "KM 421 + 800 - A/B (GT. Manyaran) · Semarang A/B/C". Sebelumnya subjudul
  statis menulis Manyaran sehingga menyesatkan saat kamera ATP dipilih.
- Statis `?v=16` untuk `app.js` dan `style.css`.
- Log watchdog diperjelas:
  "watchdog mulai: kamera aktif gid=<gid>, target rotasi UUID gid=1113".

### Perbaikan: teks HUD player tampak dobel / tidak sejajar

Penyebab:
1. HUD digambar dua kali dengan `cv2.putText` (hitam tebal 3 px lalu putih
   tebal 1 px). Goresan hitam jauh lebih tebal dari huruf putihnya, sehingga
   huruf putih "tenggelam" di dalam hitam dan terlihat seperti bayangan yang
   bergeser (tidak sepusat).
2. HUD dimulai di y=18, tepat menimpa OSD bawaan CCTV (nama kamera + jam)
   di pojok kiri atas, jadi dua teks putih bertumpuk.

Perbaikan (`app/overlay.py`):
- Teks HUD dirender sekali memakai Pillow (`ImageDraw.text` dengan
  `stroke_width` + `stroke_fill`) sehingga outline hitam benar-benar
  sepusat dengan huruf putih. Ada fallback ke cv2 bila Pillow tidak ada.
- Tiap baris di-cache (`_HUD_LINE_CACHE`), karena hanya baris fps/proc yang
  berubah tiap frame. Komposit memakai alpha-blend numpy, bukan konversi
  RGBA penuh per frame.
- Ukuran font mengikuti tinggi frame (`h * 0.036`, dibatasi 10-18 px) dan
  teks otomatis dipotong dengan "..." bila melebihi lebar frame.
- HUD digeser ke bawah OSD: `y_top = round(h * 0.055) + 6` (26 px pada
  480x360, 32 px pada 640x480).

Hasil:
- `annotate()` turun dari ~20,1 ms menjadi ~2,4 ms per frame (sebelum
  optimasi cache, versi PIL naif 20 ms).
- Frame live 480x360: teks putih + outline hitam rapi dan sepusat, OSD CCTV
  ("KM 67+200 B 2026-11-10 ...") tetap terlihat utuh di atasnya.
- `proc_fps` tetap ~10,7 tanpa penurunan setelah perubahan.

### Fitur: palang otomatis berbasis kuota kendaraan besar

Aturan: palang **dibuka** ketika jumlah kendaraan besar yang melintas garis
hitung (`gate_big_count`) dalam satu jendela waktu mencapai ambang. Saat
jendela berakhir, hitungan **Kecil -> Gerbang** dan **Besar -> Gerbang**
direset otomatis; palang **ditutup** bila jendela yang baru selesai tidak
mencapai ambang. Palang yang sudah terbuka tetap terbuka sampai ada jendela
yang gagal mencapai ambang.

Nilai awal: **5 menit**, **30 kendaraan besar**. Semua diatur dari dashboard
panel "Palang Otomatis (Kuota)": checkbox Aktifkan, Jendela waktu (menit),
Min. kendaraan besar.

Backend (`app/ai_engine.py`):
- `_rule_enabled`, `_rule_window_s`, `_rule_min_big`, `_rule_open`,
  `_win_start`, `_last_eval`.
- `_apply_barrier_rule(ts)` dipanggil tiap frame saat aturan aktif. Return
  flag palang (True = tertutup, konsisten dengan arti `barrier` yang sudah
  ada). Urutan: cek kuota tercapai -> buka; jika jendela habis -> evaluasi,
  reset `_line_gate_count`/`_line_big_count`, mulai jendela baru.
- `set_barrier_rule(enabled, window_min, min_big)` memvalidasi
  (0,5-1440 menit; 1-100000 kendaraan), memulai jendela baru dari nol, dan
  memperbarui snapshot agar UI langsung berubah.
- `barrier_rule_info()` -> {enabled, window_min, min_big, open,
  window_big, window_total, window_start, window_end, remaining_s,
  last_eval}.
- Saat aturan **nonaktif**, perilaku lama dipakai: kendaraan besar terdeteksi
  -> palang ditutup (hold `_BARRIER_HOLD_S`).
- Mode manual tetap mengalahkan aturan.
- Jendela & status aturan ikut direset saat ganti kamera, ganti hari, atau
  tombol "Reset Hitung".

Server (`app/server.py`):
- `data/barrier_rule.json` menyimpan {enabled, window_min, min_big};
  dibaca saat start dan diterapkan ke engine di `lifespan`.
- `GET  /api/barrier/rule` -> {config, status}.
- `POST /api/barrier/rule` body `{enabled, window_min, min_big}` (kolom yang
  tidak dikirim dibiarkan) -> snapshot terbaru; error validasi = 400.
- `barrier_rule` selalu ada di `/api/ai/status` dan snapshot WebSocket, jadi
  semua tab/perangkat melihat status yang sama.
- Perintah fisik tetap lewat `_barrier_monitor`: transisi flag palang ->
  ESP `/open` atau `/close`.

UI (`app.js?v=17`, `style.css?v=17`):
- Panel "Palang Otomatis (Kuota)" di samping: checkbox Aktifkan, input
  menit & jumlah, tombol Simpan (Enter juga menyimpan).
- Baris status: `12/30 besar - menunggu kuota - reset dalam 3:41`, berubah
  hijau "PALANG TERBUKA (kuota tercapai)" saat terbuka, plus ringkasan
  evaluasi jendela sebelumnya.

Pengujian:
- Unit: kuota tercapai -> palang buka; akhir jendela dengan kuota -> tetap
  buka & hitungan reset; akhir jendela tanpa kuota -> palang tutup & reset;
  validasi 0 / 2000 menit dan 0 / 999999 kendaraan ditolak.
- API: jendela 30 detik berjalan berulang, hitungan reset tiap jendela,
  `last_eval` tercatat, palang tertutup saat kuota tidak tercapai.
- UI: nilai 5/30 termuat, simpan 6/25 langsung berlaku (config tersimpan),
  tidak ada error console. Pengaturan dikembalikan ke 5/30.
- ESP dinonaktifkan sementara selama pengujian agar palang fisik tidak
  bergerak, lalu dikembalikan (IP 192.168.43.189, enabled true).


### Redesign UI dashboard (tema elegan / modern)

Seluruh tampilan dashboard dirombak tanpa mengubah ID, endpoint, atau perilaku
yang sudah ada.

Arah desain:
- Palet gelap graphite (`#0d0c14`) dengan aksen violet (`#9b8cff`), sorotan
  radial halus di latar, dan kartu bergaya kaca (hairline border + shadow).
- Tipografi: Plus Jakarta Sans untuk judul/angka, Inter untuk teks. Label
  kecil memakai huruf kapital dengan letter-spacing.
- Tombol minimalis berbentuk pill: default transparan dengan border tipis,
  hover lembut, aksi utama memakai gradasi violet, dan state aktif terisi.
- Topbar kaca (sticky) dengan logo mark, judul, status LIVE, dan tombol
  "Akses LAN". Video dibungkus kartu panggung; toolbar kontrol dipisah per
  kelompok (Muat Ulang/Reset, Analisis ROI & garis, kontrol palang manual).
- Panel samping: kartu statistik, Kontrol Palang ESP32, Palang Otomatis
  (kuota), dan Sistem AI. Status palang memakai kartu lebar dengan warna
  hijau/merah.
- Responsif: >1180px dua kolom (video + panel 372px); <=1180px panel menjadi
  grid 2 kolom di bawah video; <=780px satu kolom; <=560px tombol melebar
  penuh dan form bertumpuk.
- Menghormati `prefers-reduced-motion` dan menyediakan focus ring yang jelas.

File:
- `app/static/index.html` ditulis ulang (markup lebih rapi, mojibake
  `â€”`/`Â·`/`â†’` diperbaiki menjadi `—`/`·`/`→`), semua ID dipertahankan.
- `app/static/css/style.css` ditulis ulang total dengan tema baru.
- `app/static/js/app.js` tidak diubah; hanya versi aset di HTML dinaikkan
  ke `?v=18`.

Verifikasi:
- Semua ID yang dipakai `app.js` ada di HTML (kecuali `copyLan` yang dibuat
  dinamis di modal), tidak ada ID ganda.
- `node --check` lolos; dashboard dimuat tanpa error console.
- Screenshot desktop (iframe 1440px), tablet, dan mobile: layout rapi, tidak
  ada overflow horizontal; stream AI, statistik, panel kuota, dan ESP tampil
  normal.


### Fitur: opsi CCTV ketiga - KM 02+000 A

Dashboard sekarang punya **tiga** pilihan CCTV (sebelumnya dua):

| Urutan | Label | gid | Ruas |
|---|---|---|---|
| 1 | KM 421 + 800 - A/B (GT. Manyaran) | 1113 | Semarang A/B/C |
| 2 | ATP KM 67+200 B | 15 | Akses Tanjung Priok |
| 3 | KM 02+000 A | 89 | Bekasi-Cawang-Kampung Melayu |

Sumber kamera ketiga: `https://cctv.kkdm.co.id/api/cctv/1/3/index.m3u8`
(terdaftar di `data/cameras.json`, upstream merespons 200).

Perubahan:
- `app/server.py`: `CAMERA_CHOICES` ditambah `"KM 02+000 A"`.
  `_camera_choices()` sekarang melakukan dedupe berdasarkan label (menyimpan
  kemunculan pertama) supaya label yang sama di ruas lain tidak memunculkan
  tombol ganda bila `cameras.json` diperbarui.
- Frontend tidak berubah: `loadCamChoices()` membangun tombol dari
  `GET /api/cameras/choices`, jadi tombol ketiga muncul otomatis dan
  judul header mengikuti label + ruas kamera aktif.
- ROI dan garis hitung tetap per-gid. gid 89 dimulai tanpa ROI/garis
  (bisa digambar dan disimpan dari dashboard seperti kamera lain).

Verifikasi:
- `GET /api/cameras/choices` -> 3 item dengan urutan di atas.
- Pindah ke gid 89 lewat API dan lewat tombol dashboard: stream AI hidup
  (640x480, ~17 fps, GPU NVIDIA GTX 1650), `/proxy/hls/89.m3u8` 200
  (10 segmen), `/video/89.ai.mjpg` 200 `multipart/x-mixed-replace`.
- OSD bawaan kamera ketiga dua baris dan berakhir di ~21 px (480p);
  HUD AI mulai di 32 px sehingga tidak bertumpuk.
- Kamera aktif dikembalikan ke ATP gid 15 (~20 fps),
  `data/active_camera.json` = `{"gid": 15}`.

### Fitur: menu "Uji Performa" (dashboard rekaman + pengukuran model)

Menu topbar: **Monitoring** dan **Uji Performa**, satu halaman dengan dua tab
view agar tema dan navigasi tetap konsisten.

Tab Uji Performa punya dua peran:
1. **Dashboard rekaman** — memutar file rekaman dengan pipeline yang sama
   seperti monitoring live: deteksi, ByteTrack, ROI, garis hitung, statistik,
   HUD, dan kontrol putar.
2. **Pengukuran model (opsional)** — tombol **Mulai Uji** menjalankan N frame
   dan menyimpan metrik ke Riwayat Pengujian. Saat pengukuran mulai, dashboard
   rekaman otomatis dijeda supaya hanya satu pipeline inferensi berjalan.

Alur dashboard:
1. **Sumber Rekaman**: unggah baru (maks. 500 MB) atau buka rekaman tersimpan.
2. Rekaman terbuka dalam keadaan **Siap** pada frame pertama; **Putar** memulai
   analisis, **Jeda** menghentikan sementara, **Ulang** mulai dari awal,
   **Reset Hitung** mengosongkan statistik tanpa mengubah posisi.
3. Stage punya dua mode: **Deteksi** (MJPEG beranotasi) dan **Rekaman**
   (`<video>` asli dengan seek). Pindah ke Rekaman menjeda analisis.
4. **ROI** dan **Garis Hitung** dapat digambar langsung di atas video
   (klik titik), lalu disimpan per video. Garis punya **Balik Arah**.
5. Statistik: total kendaraan, dalam area, menuju gerbang, kecil/besar ke
   gerbang, status rekaman, plus daftar deteksi per kelas pada frame terakhir.

Perilaku:
- Playback mengikuti durasi asli rekaman. Jika inferensi lebih lambat dari fps
  sumber (mis. rekaman 60 fps di GTX 1650), frame berikutnya dilewati dengan
  `grab()` tanpa decode, sehingga rekaman 18 menit selesai ~18 menit, bukan
  berjam-jam. Frame yang diproses tetap dipakai untuk tracking dan hitungan.
- Selama analisis berjalan, monitoring live dijeda (`AI.perf_session()`):
  badge berubah menjadi **LIVE dijeda**, loop/fetch live berhenti, dan
  statistik/palang live tidak berubah. Pindah ke tab Monitoring, memilih mode
  Rekaman, atau menekan Jeda mengembalikan live (badge **LIVE · AI**).
- ROI/garis disimpan per video di `data/perf_sessions.json`. Jika video belum
  punya simpanan, dashboard mewarisi ROI/garis kamera aktif (untuk rekaman
  Manyaran: poligon 10 titik + garis diagonal, flip aktif). Koordinat
  dinormalisasi 0..1 sehingga aman untuk resolusi berbeda.
- Palang fisik tidak dikendalikan dari rekaman; panel statistik menampilkan
  catatan tersebut. Model yang dipakai tetap satu model aktif (Auto/Siang/Malam)
  yang sudah dimuat, aman untuk RAM 16 GB.
- Riwayat **Lihat** membuka rekaman terkait dalam keadaan jeda; **Putar**
  melanjutkan analisis. Pemutaran mengikuti frame yang diproses, bukan seek
  bebas pada stream deteksi.

Endpoint dashboard (`app/server.py`):

| Method | Path | Fungsi |
|---|---|---|
| GET | `/api/perf/session` | Snapshot sesi: status, posisi, statistik, ROI/garis, timing |
| POST | `/api/perf/session/play` | Buka/putar rekaman (`video_id`, `autoplay`, `settings`) |
| POST | `/api/perf/session/pause` | Jeda analisis, live kembali berjalan |
| POST | `/api/perf/session/restart` | Ulang dari frame 0 (`play` true/false) |
| POST | `/api/perf/session/stop` | Lepas file, state kembali idle |
| POST | `/api/perf/session/reset` | Reset hitungan, posisi dipertahankan |
| GET/POST | `/api/perf/roi/{vid}` | Baca/simpan ROI per video (normalized) |
| GET/POST | `/api/perf/countline/{vid}` | Baca/simpan garis hitung + flip per video |
| GET | `/api/perf/live.mjpg` | MJPEG hasil anotasi (dipakai dashboard & pengukuran) |
| GET | `/api/perf/video/{vid}` | File rekaman dengan dukungan HTTP Range/206 |

Mesin dashboard: `app/perf_video.py` (`PerfVideoSession`).
- Thread playback membaca frame, filter ROI (titik kontak bawah bbox harus di
  dalam poligon), tracking ByteTrack (fallback centroid bila tidak ada ID),
  hitung lintasan garis + arah flip, `toward_gate`, dan HUD
  `REKAMAN mm:ss / mm:ss + nama file`.
- `AI.perf_track()` memakai model aktif tanpa menyentuh tracker/statistik live;
  `AI.reset_perf_tracker()` dipanggil di awal dan akhir sesi agar ID tidak
  tercampur. `AI.perf_session()` memegang `_infer_lock` selama playback.
- Pratinjau dipublikasikan ke slot JPEG bersama (`_PERF_LIVE`) selebar 960 px,
  throttle ~0,075 s (maks. ~13 fps), dan tetap menyimpan frame terakhir setelah
  sesi berhenti.
- Snapshot sesi menyertakan `timing` per frame (`read_ms`, `infer_ms`,
  `process_ms`, `publish_ms`, `loop_ms`, `skip`) untuk diagnosis performa.

Pengukuran model (fitur lama, tetap tersedia):

| Method | Path | Fungsi |
|---|---|---|
| GET | `/api/perf` | Info model aktif, perangkat, default, batas unggah, riwayat |
| POST | `/api/perf/upload` | Unggah video (maks. 500 MB), validasi ekstensi |
| POST | `/api/perf/start` | Mulai pengukuran (reuse model yang sudah dimuat) |
| GET | `/api/perf/status` | Progres + status `perf_active` |
| POST | `/api/perf/cancel` | Batalkan (hasil parsial tetap disimpan) |
| GET | `/api/perf/result/{id}` | Detail hasil (JSON) |
| DELETE | `/api/perf/result/{id}` | Hapus hasil + snapshot |
| GET | `/api/perf/snapshot/{id}/{idx}` | Snapshot JPEG beranotasi |

Ekstensi yang diterima: `.mp4 .avi .mkv .mov .webm .m4v .ts .mpg .mpeg`.
Batas unggah 500 MB. Default pengukuran: inferensi tiap frame, `max_frames=300`,
`imgsz=640`, `conf=0.14`, `iou=0.45`, warm-up 3 frame (tidak dihitung), maksimal
4 snapshot. Waktu render pratinjau diakumulasi sebagai `metrics.preview_s` dan
dikurangkan dari waktu terukur, sehingga `fps_wall` tidak terdistorsi.

Penyimpanan:
- Video: `data/test_videos/<video_id><ext>` + `<video_id>.json` (metadata).
- Hasil: `data/perf_results/<run_id>/result.json` + `snapshot_1..4.jpg`.
- Konfigurasi ROI/garis rekaman: `data/perf_sessions.json`.
- Riwayat dipindai dari disk saat `GET /api/perf`, jadi tetap ada setelah
  server restart. State sesi/proses in-memory (restart -> idle).

Isolasi dari monitoring live (`app/ai_engine.py`):
- `_infer_lock` dipakai bersama oleh `_process_frame()`, `perf_session()`, dan
  `perf_track()`; tidak pernah ada dua jalur inferensi pada model yang sama.
- `_perf_active` membuat `_loop` berhenti memproses frame dan `_segment_loop`
  berhenti mengunduh/mendekode HLS selama playback/pengukuran. Buffer live
  dikosongkan sebelum dan sesudah sesi.
- Statistik, tracker, countline, dan status palang live tidak disentuh oleh
  dashboard rekaman.

Verifikasi:
- Rekaman pengguna 1920x1080 60 fps, durasi 18:03: posisi mengikuti waktu dinding
  (mis. 38,5 s video dalam ~36 s), ByteTrack aktif, statistik bertambah
  (total 66, aktif 9, gerbang 18 pada uji 44 s), HUD dan kelas tampil.
- Jeda -> posisi berhenti; Reset -> hitungan 0 tanpa mengubah posisi; Ulang ->
  posisi 0, ROI/garis tetap, putar lagi; toggle Rekaman/Deteksi berfungsi.
- ROI/garis digambar dari canvas, disimpan, dan bertahan setelah restart;
  video tanpa simpanan mewarisi ROI/garis kamera aktif.
- Pindah ke tab Monitoring menjeda sesi dan live kembali (`LIVE · AI`);
  selama sesi berjalan badge menunjukkan `LIVE dijeda`.
- `GET /api/perf/video` Range -> 206; `/api/perf/live.mjpg` -> 200 dengan frame;
  tidak ada error console.
- Pengukuran tetap terisolasi: statistik live delta 0 selama uji, hasil parsial
  tersimpan saat batal, dan riwayat tetap ada setelah restart.
