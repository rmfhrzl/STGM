"""AI pipeline STGM: YOLOv8 detection + ByteTrack (fallback centroid) untuk CCTV toll.

Engine berjalan dengan dua thread terpisah:
  Thread fetch (_segment_loop):
    1. Fetch playlist HLS & segmen terbaru (lewat fetch_fn server, termasuk cookie jmlive)
    2. Decode frame via OpenCV â†’ simpan ke buffer
  Thread prediksi (_loop):
    3. Ambil frame dari buffer â†’ Deteksi kendaraan pakai model YOLOv8 (ultralytics)
    4. Tracking ByteTrack: ID unik & stabil per kendaraan (fallback centroid tracker)
    5. Statistik (kepadatan, alert kendaraan besar) â†’ push via WebSocket

Rancangan dua thread memastikan bounding box tetap update meski upstream (jmlive) glitch â€”
frame terakhir sukses tetap tersedia di buffer; prediksi tidak menunggu fetch selesai.

Impor ultralytics/torch dilakukan lazy (saat thread pertama jalan) supaya
startup server tetap cepat dan tidak error kalau ultralytics belum terinstall.
"""
import math
import os
import statistics
import tempfile
import threading
import time
from collections import deque
from contextlib import contextmanager

import cv2

BIG_VEHICLES = {"bus", "truk", "van"}
# Nama kelas bawaan COCO (pretrained) -> label Indonesia
EN_TO_LABEL = {
    "car": "mobil",
    "motorcycle": "motor",
    "bus": "bus",
    "truck": "truk",
    "bicycle": "sepeda",
}
# Label yang sudah Indonesia (pakai langsung apa adanya, mis. checkpoint kustom best.pt)
ID_LABELS = {"mobil", "motor", "bus", "pickup", "truk", "van", "sepeda"}

_MAX_ACTIVE = 12       # batas "wajar" kendaraan aktif utk skala kepadatan
_MATCH_DIST = 220.0    # jarak centroid (px) antar frame utk dianggap kelanjutan
_MAX_MISS = 6          # jumlah frame hilang sebelum track dianggap keluar
_BARRIER_HOLD_S = 8.0  # berapa lama alert kendaraan besar bertahan
_TOWARD_GATE_MOVE = 2.0  # pergeseran centroid tegak lurus garis (px/frame) menuju sisi gerbang
_CONF = 0.14            # confidence threshold (CCTV 640x480; lebih rendah = recall naik, noise bisa naik)
_IOU = 0.45
_IMGSZ = 640            # ukuran inferensi; naikkan (mis. 800) untuk objek kecil tapi fps turun
_FRAMES_PER_SEG = 32     # proses seluruh frame segmen (~2.4 dtk @13fps) -> bbox halus
_FRAME_QUEUE = 160       # buffer segmen (~11,7 dtk @13,7fps); menahan glitch upstream
_AUTO_CHECK_S = 20       # evaluasi mode auto tiap N detik
_AUTO_SWITCH_HOLD_S = 90 # regime baru harus stabil N detik sebelum ganti model
_AUTO_DAY_START = 6      # jam mulai "siang" (lokal)
_AUTO_DAY_END = 18       # jam mulai "malam" (lokal, exclusive utk siang)
_AUTO_BRIGHT_DAY = 58.0  # mean V (HSV) di atas ini -> sinyal terang
_AUTO_BRIGHT_NIGHT = 32.0  # mean V di bawah ini -> sinyal gelap


class _Track:
    __slots__ = ("tid", "label", "cx", "cy", "prev_cx", "prev_cy", "box", "miss",
                 "hits", "side", "counted")

    def __init__(self, tid, label, cx, cy, box):
        self.tid = tid
        self.label = label
        self.cx = cx
        self.cy = cy
        self.prev_cx = cx
        self.prev_cy = cy
        self.box = box
        self.miss = 0
        self.hits = 1
        self.side = None       # sisi garis hitung terakhir (+1 / -1)
        self.counted = False   # sudah dihitung melewati garis hitung?


class AIEngine:
    def __init__(self, model_path, fetch_fn, stream_url_fn, gid, target_dps=1.0, proxy_url_fn=None):
        self.model_path = model_path
        self.fetch = fetch_fn
        self.stream_url_fn = stream_url_fn
        self.proxy_url_fn = proxy_url_fn
        self.gid = gid
        self._source_gen = 0          # naik saat sumber kamera diganti
        self.target_dps = max(0.2, target_dps)
        self.continuous = False  # False = mode segmen (lebih stabil di proxy ini); True = baca HLS kontinu
        self.buffer_ahead = False  # True = antre beberapa segmen -> playback halus (delay sedikit naik)
        self._last_seg = None      # URL segmen terakhir yang berhasil diambil

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._fetch_thread = None

        # --- uji performa video ---
        # _infer_lock memastikan hanya satu jalur (live / uji performa) yang
        # memakai model pada satu waktu. _perf_active membuat loop live berhenti
        # memproses frame selama pengukuran, sehingga statistik, tracker, dan
        # status palang tidak berubah.
        self._infer_lock = threading.RLock()
        self._perf_active = threading.Event()

        self.model = None
        self.model_error = None
        self.online = False
        self.device = "cpu"

        # pemetaan index kelas model -> label Indonesia (diturunkan dari model.names)
        self._idx_to_label = {}
        self._keep_idx = set()

        # mode: "single" (1 model + ByteTrack), "ensemble" (gabung + NMS + centroid), "auto" (day/night + ByteTrack)
        self.mode = "single"
        self.ensemble_label = ""
        self._ensemble = []  # [{path,label,model,idx_to_label,keep_idx}]
        # auto day/night
        self.auto_regime = None       # 'day' | 'night'
        self.auto_brightness = None
        self.auto_reason = ""
        self._active_model_label = ""
        self._auto = {"day": None, "night": None, "day_label": "", "night_label": "",
                      "day_id": "", "night_id": "", "day_start": _AUTO_DAY_START, "day_end": _AUTO_DAY_END}
        self._auto_last_check = 0.0
        self._auto_pending = None
        self._auto_pending_since = 0.0

        # state hasil
        self._frame = None              # frame asli terakhir (untuk ukuran)
        self._fps = 0.0
        self._stats_snapshot = None

        # buffer frame segar (diisi thread fetch, dikonsumsi thread prediksi)
        self._buf_lock = threading.Lock()
        self._buf_frames = deque(maxlen=_FRAME_QUEUE)
        self._buf_drops = 0             # frame terbuang karena antrean penuh
        self._last_upstream_error = None
        self._proc_times = []           # ringbuffer durasi proses prediksi utk fps
        self._frame_stamps = deque(maxlen=40)  # timestamp frame diproses (laju nyata)
        self._src_interval = None       # jarak antar frame sumber (detik), dari EXTINF/segmen
        self._last_dl_ms = None         # durasi unduh batch segmen terakhir (diagnostik)
        self._last_decode_ms = None     # durasi decode batch terakhir (diagnostik)
        self._last_ingest_ms = None     # durasi total _ingest_once terakhir (diagnostik)
        self._last_ingest_ok = 0.0      # waktu ingest sukses terakhir
        self._inflight = set()          # segmen yang sedang diunduh (hindari duplikat)
        self._prefetch = {}             # cache segmen yang selesai di background
        self._prefetch_lock = threading.Lock()
        self._dl_pool = None            # ThreadPoolExecutor tetap (batasi 4 koneksi)
        self._segs = []                 # playlist terakhir (urutan playback)
        self._seg_durs = {}             # url -> durasi EXTINF
        self._pl_at = 0.0               # waktu playlist terakhir diambil
        self._dl_times = deque(maxlen=12)  # durasi unduh per segmen (diagnostik)
        self._seg_fails = {}            # url -> jumlah kegagalan unduh

        self._tracks = []
        self._next_tid = 1
        self._use_bytetrack = True      # tracking ID stabil; fallback ke centroid bila gagal
        self._bt_tracks = {}            # tid -> _Track (mode ByteTrack)
        self._bt_error = None
        self._roi = []                  # poligon area jalan (koordinat ternormalisasi 0..1)
        self._roi_enabled = False
        self._line = []                 # garis hitung: [[x1,y1],[x2,y2]] ternormalisasi 0..1
        self._line_enabled = False
        self._line_flip = False         # True = arah gerbang dibalik (sisi atas garis)
        self._line_dirty = False        # garis baru diset -> sisi track perlu di-reset
        self._line_gate_count = 0       # kendaraan (semua) melintas menuju gerbang
        self._line_big_count = 0        # kendaraan besar melintas menuju gerbang
        self._total = 0
        self._masuk = 0
        self._keluar = 0
        self._date = time.strftime("%Y-%m-%d", time.localtime())
        self._big_day = 0
        self._alerts = []               # [{ts, label}]
        self._barrier_until = 0.0
        self._barrier_manual = None     # None=otomatis, True=ditutup manual, False=dibuka manual
        # --- aturan palang otomatis berbasis kuota ---
        self._rule_enabled = True       # aturan kuota aktif?
        self._rule_window_s = 300.0     # panjang jendela (detik); default 5 menit
        self._rule_min_big = 30         # minimal kendaraan besar per jendela
        self._rule_open = False         # keputusan aturan: True = palang dibuka
        self._win_start = time.time()   # awal jendela hitung saat ini
        self._last_eval = None          # evaluasi jendela terakhir {ts, big, total, opened}
        self._seen_segs = set()

    # ------------------------------------------------------------------
    # siklus hidup
    # ------------------------------------------------------------------
    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ai-engine", daemon=True)
        self._thread.start()
        self._fetch_thread = threading.Thread(target=self._segment_loop,
                                              name="ai-fetch", daemon=True)
        self._fetch_thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._fetch_thread is not None:
            self._fetch_thread.join(timeout=5)
            self._fetch_thread = None

    def push_frame(self, frame):
        """Masukkan frame eksternal (file video/webcam) ke buffer prediksi.

        Dipakai runner standalone (`scripts/run_ai.py`) supaya pipeline
        deteksi/tracking/ROI sama persis dengan mode HLS.
        """
        with self._buf_lock:
            self._buf_frames.clear()
            self._buf_frames.append(frame)

    # ------------------------------------------------------------------
    # Uji performa video (memakai model yang sama, tanpa menyentuh statistik)
    # ------------------------------------------------------------------
    def perf_active(self):
        """True bila pengukuran performa sedang memakai model."""
        return self._perf_active.is_set()

    @contextmanager
    def perf_session(self):
        """Sesi eksklusif untuk pengukuran performa.

        Loop live dihentikan sementara (lewat `_perf_active`) lalu kunci
        inferensi diambil, jadi tidak ada dua jalur yang memakai GPU/model
        bersamaan. Buffer live dikosongkan sebelum dan sesudah sesi supaya
        monitoring langsung memakai frame terbaru saat dilanjutkan.
        """
        self._perf_active.set()
        self._infer_lock.acquire()
        try:
            with self._buf_lock:
                self._buf_frames.clear()
            yield self
        finally:
            try:
                with self._buf_lock:
                    self._buf_frames.clear()
            except Exception:
                pass
            self._infer_lock.release()
            self._perf_active.clear()

    def perf_infer(self, frame, imgsz=_IMGSZ, conf=_CONF, iou=_IOU):
        """Inferensi satu frame untuk uji performa (tanpa tracking/statistik).

        Memakai model aktif yang sudah dimuat di engine (single/auto/ensemble),
        jadi tidak ada model kedua yang dimuat. Hasil berupa daftar deteksi
        dengan koordinat piksel, dipakai untuk metrik dan snapshot.
        """
        models = []
        with self._lock:
            if getattr(self, "mode", "") == "ensemble" and getattr(self, "_ensemble", None):
                for m in self._ensemble:
                    models.append({
                        "model": m.get("model"),
                        "map": dict(m.get("idx_to_label") or {}),
                        "keep": set(m.get("keep_idx") or set()),
                    })
            else:
                models.append({
                    "model": self.model,
                    "map": dict(self._idx_to_label),
                    "keep": set(self._keep_idx),
                })
        dets = []
        for item in models:
            model = item["model"]
            if model is None:
                continue
            try:
                res = model.predict(
                    source=frame, conf=float(conf), iou=float(iou),
                    imgsz=int(imgsz), verbose=False, device=self.device,
                )
            except Exception as e:
                self.model_error = str(e)
                continue
            if not res or res[0].boxes is None:
                continue
            boxes = res[0].boxes
            for box in boxes:
                cls = int(box.cls[0].item())
                if cls not in item["keep"]:
                    continue
                label = item["map"].get(cls)
                if label is None:
                    continue
                xyxy = box.xyxy[0].cpu().numpy()
                dets.append({
                    "x1": float(xyxy[0]), "y1": float(xyxy[1]),
                    "x2": float(xyxy[2]), "y2": float(xyxy[3]),
                    "cls": label, "conf": float(box.conf[0].item()),
                })
        # Ensemble: gabungkan hasil beberapa model dengan NMS per kelas.
        if len(models) > 1 and dets:
            label_ids = {}
            rows = []
            for d in dets:
                lid = label_ids.setdefault(d["cls"], len(label_ids))
                rows.append([d["x1"], d["y1"], d["x2"], d["y2"], lid, d["conf"]])
            rows = self._nms_dets(rows, iou)
            id_label = {v: k for k, v in label_ids.items()}
            dets = [{
                "x1": r[0], "y1": r[1], "x2": r[2], "y2": r[3],
                "cls": id_label.get(int(r[4]), "?"), "conf": float(r[5]),
            } for r in rows]
        return dets

    # ------------------------------------------------------------------
    # loop utama: prediksi dari frame segar (diisi thread fetch)
    # ------------------------------------------------------------------
    def perf_track(self, frame, imgsz=_IMGSZ, conf=_CONF, iou=_IOU):
        """Inferensi + ByteTrack untuk dashboard video rekaman.

        Berbeda dari `perf_infer` (yang hanya mengukur), versi ini
        mengembalikan ID track supaya ROI, garis hitung, dan statistik bisa
        berjalan sama seperti monitoring live. Tetap memakai model aktif yang
        sudah dimuat dan tidak menyentuh statistik live.

        Return: (dets, ids) dengan `dets` = daftar dict koordinat piksel dan
        `ids` = daftar ID ByteTrack sejajar (None bila tidak tersedia).
        """
        with self._lock:
            mode = getattr(self, "mode", "single")
            ensemble = (mode == "ensemble" and bool(getattr(self, "_ensemble", None)))
            model = self.model
            keep = set(self._keep_idx)
            label_map = dict(self._idx_to_label)
        if ensemble or model is None:
            dets = self.perf_infer(frame, imgsz=imgsz, conf=conf, iou=iou)
            return dets, [None] * len(dets)
        try:
            res = model.track(
                source=frame, persist=True, tracker="bytetrack.yaml",
                conf=float(conf), iou=float(iou), imgsz=int(imgsz),
                verbose=False, device=self.device,
            )
        except Exception as e:
            # tracker bermasalah -> tetap tampilkan deteksi tanpa ID
            self.model_error = str(e)
            dets = self.perf_infer(frame, imgsz=imgsz, conf=conf, iou=iou)
            return dets, [None] * len(dets)
        dets = []
        ids = []
        if not res or res[0].boxes is None:
            return dets, ids
        boxes = res[0].boxes
        id_arr = None
        if getattr(boxes, "id", None) is not None:
            try:
                id_arr = boxes.id.cpu().numpy().astype(int).tolist()
            except Exception:
                id_arr = None
        for i, box in enumerate(boxes):
            cls = int(box.cls[0].item())
            if cls not in keep:
                continue
            label = label_map.get(cls)
            if label is None:
                continue
            xyxy = box.xyxy[0].cpu().numpy()
            dets.append({
                "x1": float(xyxy[0]), "y1": float(xyxy[1]),
                "x2": float(xyxy[2]), "y2": float(xyxy[3]),
                "cls": label, "conf": float(box.conf[0].item()),
            })
            ids.append(int(id_arr[i]) if id_arr is not None and i < len(id_arr) else None)
        return dets, ids

    def reset_perf_tracker(self):
        """Kosongkan state ByteTrack sebelum/sesudah sesi video rekaman.

        Tracker dipakai bersama oleh model yang sama; reset mencegah ID dari
        rekaman terbawa ke monitoring live (dan sebaliknya).
        """
        models = []
        try:
            with self._lock:
                if getattr(self, "model", None) is not None:
                    models.append(self.model)
                for item in (getattr(self, "_ensemble", None) or []):
                    if item.get("model") is not None:
                        models.append(item["model"])
        except Exception:
            return
        for model in models:
            try:
                for tr in (getattr(getattr(model, "predictor", None), "trackers", None) or []):
                    tr.reset()
            except Exception:
                pass

    def _loop(self):
        # jangan timpa konfigurasi yang sudah disiapkan (auto/ensemble/single reload)
        if getattr(self, "mode", "single") == "single" and self.model is None:
            self._load_model()
        elif self.model is None and not (getattr(self, "mode", "") == "ensemble" and getattr(self, "_ensemble", None)):
            self._load_model()
        base_interval = 1.0 / self.target_dps
        interval = base_interval
        while not self._stop.is_set():
            # Uji performa sedang berjalan -> hentikan inferensi live agar GPU,
            # model, dan statistik hanya dipakai oleh satu jalur.
            if self._perf_active.is_set():
                self._stop.wait(0.20)
                continue
            # Pacing mengikuti laju frame sumber (~13,7 fps). Kalau loop mengonsumsi
            # lebih cepat dari upstream (mis. 16 fps), antrean terkuras habis tiap
            # segmen -> video "ngadat" lalu melompat saat segmen baru datang.
            src_iv = getattr(self, "_src_interval", None)
            if src_iv and 0.015 <= src_iv <= 0.25:
                interval = max(base_interval, src_iv)
            else:
                interval = base_interval
            if getattr(self, "buffer_ahead", False):
                q = len(self._buf_frames)
                if q > 56:
                    # antrean menumpuk -> percepat sedikit agar delay tidak terus naik
                    interval = max(base_interval * 0.85, interval * 0.90)
                elif q < 6:
                    # hampir kosong -> regangkan frame terakhir agar tidak freeze mendadak
                    interval = min(0.20, interval * 1.20)
            start = time.time()
            try:
                try:
                    with self._infer_lock:
                        self._auto_tick()
                except Exception:
                    pass
                # proses frame berurutan dari segmen terbaru (halus); backlog dibatasi buffer
                with self._buf_lock:
                    frame = self._buf_frames.popleft() if self._buf_frames else None
                    frame_gen = self._source_gen
                if frame is not None and frame_gen != self._source_gen:
                    # sisa frame dari kamera sebelumnya -> buang
                    frame = None
                has_model = self.model is not None or (getattr(self, "mode", "") == "ensemble" and getattr(self, "_ensemble", None))
                if frame is not None and has_model:
                    self._process_frame(frame)
                    self._proc_times.append(time.time() - start)
                    self._frame_stamps.append(time.time())
                    if len(self._proc_times) > 8:
                        self._proc_times.pop(0)
                    avg = sum(self._proc_times) / max(1, len(self._proc_times))
                    self._fps = round(1.0 / max(avg, 1e-3), 2)
            except Exception as e:
                # kesalahan saat prediksi frame (bukan upstream); jangan ubah online
                self.model_error = str(e)
            # jaga laju target + jangan busy-loop saat pemrosesan sangat cepat
            elapsed = time.time() - start
            remaining = interval - elapsed
            if remaining > 0:
                self._stop.wait(remaining)

    # ------------------------------------------------------------------
    # loop fetch: ambil segmen HLS terbaru & simpan 1 frame segar ke buffer.
    # Terpisah dari prediksi supaya glitch upstream (502/body-kosong) tidak
    # membekukan bounding box â€” buffer selalu menyimpan frame terakhir sukses.
    # ------------------------------------------------------------------
    def _proxy_url(self):
        try:
            if self.proxy_url_fn:
                u = self.proxy_url_fn(self.gid)
                if u:
                    return u
        except Exception:
            pass
        return f"http://127.0.0.1:8000/proxy/hls/{self.gid}.m3u8"

    def _continuous_once(self, url) -> int:
        """Baca stream via OpenCV/FFmpeg sampai putus. Return jumlah frame."""
        cap = cv2.VideoCapture(url)
        if not cap.isOpened():
            return 0
        n = 0
        try:
            while not self._stop.is_set():
                ok, frame = cap.read()
                if not ok:
                    break
                with self._buf_lock:
                    self._buf_frames.clear()
                    self._buf_frames.append(frame)
                self._last_upstream_error = None
                n += 1
        except Exception as e:
            self._last_upstream_error = str(e)
        finally:
            try:
                cap.release()
            except Exception:
                pass
        return n

    def _segment_loop(self):
        fails = 0
        while not self._stop.is_set():
            # Selama uji performa, unduhan/decoding live ikut dijeda agar
            # CPU & jaringan tidak bersaing dengan video uji.
            if self._perf_active.is_set():
                self._stop.wait(0.25)
                continue
            try:
                # jalur utama: stream kontinu (halus, delay rendah)
                if self.continuous and fails < 3:
                    purl = self._proxy_url()
                    if purl:
                        n = self._continuous_once(purl)
                        if n > 0:
                            fails = 0
                        else:
                            fails += 1
                        self._stop.wait(0.5)
                        continue
                # fallback: ambil segmen terbaru
                stream_url = self.stream_url_fn(self.gid)
                if not stream_url:
                    self._stop.wait(2)
                    continue
                ok = self._ingest_once(stream_url)
                if ok:
                    fails = 0
                    # unduhan berjalan di latar; poll cepat hanya saat antrean
                    # frame menipis supaya frame yang siap segera dipakai.
                    if getattr(self, "buffer_ahead", False):
                        _q = len(self._buf_frames)
                        self._stop.wait(0.15 if _q < 48 else (0.35 if _q < 96 else 0.60))
                    else:
                        self._stop.wait(0.25)
                else:
                    self._stop.wait(0.50 if getattr(self, "buffer_ahead", False) else 0.35)
            except Exception as e:
                self._last_upstream_error = str(e)
                self._stop.wait(1.0)

    def _load_model(self):
        try:
            import torch
            from ultralytics import YOLO
            self.device = "0" if torch.cuda.is_available() else "cpu"
            self._use_bytetrack = True
            self._bt_tracks = {}
            self.model = YOLO(self.model_path)
            if not os.path.exists(self.model_path):
                self.model_error = f"Model tidak ditemukan: {self.model_path}"
                self.model = None
            else:
                self._build_class_map()
            self.online = self.model is not None
        except Exception as e:
            self.model = None
            self.online = False
            self.model_error = f"gagal muat model: {e}"

    def _build_class_map_for(self, model):
        """Petakan index kelas model -> (label map, keep set)."""
        mapping = {}
        keep = set()
        names = getattr(model, "names", None) or {}
        for idx, raw in names.items():
            name = str(raw).strip()
            label = name if name in ID_LABELS else EN_TO_LABEL.get(name)
            if label is None:
                continue  # bukan kendaraan -> buang
            mapping[int(idx)] = label
            keep.add(int(idx))
        return mapping, keep

    def _build_class_map(self):
        """Petakan index kelas model -> label Indonesia; hanya pertahankan kendaraan."""
        if self.model is None:
            self._idx_to_label = {}
            self._keep_idx = set()
            return
        self._idx_to_label, self._keep_idx = self._build_class_map_for(self.model)

    def _activate_single(self, model_path, keep_mode=None, active_label=None):
        """Load 1 model (ByteTrack aktif). keep_mode='auto' mempertahankan mode auto."""
        if not model_path or not os.path.exists(model_path):
            return {"ok": False, "error": f"Model tidak ditemukan: {model_path}"}
        try:
            import torch
            from ultralytics import YOLO
            device = "0" if torch.cuda.is_available() else "cpu"
            new_model = YOLO(model_path)
            idx_to_label, keep_idx = self._build_class_map_for(new_model)
        except Exception as e:
            with self._lock:
                self.model_error = f"gagal muat model: {e}"
                self.online = False
            return {"ok": False, "error": f"gagal muat model: {e}"}

        with self._lock:
            self.mode = keep_mode or "single"
            if self.mode != "ensemble":
                self.ensemble_label = ""
                self._ensemble = []
            self.model_path = model_path
            self.model = new_model
            self.device = device
            self._idx_to_label = idx_to_label
            self._keep_idx = keep_idx
            self._use_bytetrack = True  # pertahankan ByteTrack
            self._bt_tracks = {}
            self._bt_error = None
            self._tracks = []
            self._next_tid = 1
            self._proc_times = []
            self._fps = 0.0
            self.model_error = None
            self.online = True
            self._stats_snapshot = None
            if active_label:
                self._active_model_label = active_label
            with self._buf_lock:
                self._buf_frames.clear()
        return {"ok": True, "model_path": model_path, "mode": self.mode}

    def reload_model(self, model_path):
        """Ganti model YOLO saat runtime (thread-safe). Reset tracking/fps/errors."""
        return self._activate_single(model_path, keep_mode="single")

    @staticmethod
    def _nms_dets(dets, iou_thr):
        """Class-aware NMS untuk dets [[x1,y1,x2,y2,cls,conf], ...]."""
        if not dets:
            return dets
        try:
            import torch
            from torchvision.ops import nms
            boxes = torch.tensor([[d[0], d[1], d[2], d[3]] for d in dets], dtype=torch.float32)
            scores = torch.tensor([d[5] for d in dets], dtype=torch.float32)
            clss = torch.tensor([int(d[4]) for d in dets], dtype=torch.int64)
            keep = []
            for c in clss.unique().tolist():
                idx = (clss == c).nonzero(as_tuple=False).view(-1)
                k = nms(boxes[idx], scores[idx], float(iou_thr))
                keep.extend(idx[k].tolist())
            keep = sorted(set(keep), key=lambda i: dets[i][5], reverse=True)
            return [dets[i] for i in keep]
        except Exception:
            # fallback: no merge
            return dets

    def _infer_ensemble(self, frame):
        """Inferensi gabungan beberapa model (predict) + NMS. Return dets unified."""
        dets = []
        if not self._ensemble:
            return dets
        # unified class space (stabil) dari label -> id
        label_order = ["bus", "mobil", "truk", "motor", "pickup", "van", "sepeda"]
        label_to_uid = {k: i for i, k in enumerate(label_order)}
        uid_to_label = {i: k for k, i in label_to_uid.items()}
        for m in self._ensemble:
            model = m.get("model")
            m_map = m.get("idx_to_label") or {}
            m_keep = m.get("keep_idx") or set()
            if model is None:
                continue
            try:
                res = model.predict(source=frame, conf=_CONF, iou=_IOU,
                                    imgsz=_IMGSZ, verbose=False, device=self.device)
                if not res or res[0].boxes is None:
                    continue
                for box in res[0].boxes:
                    cls = int(box.cls[0].item())
                    if cls not in m_keep:
                        continue
                    label = m_map.get(cls)
                    if label is None:
                        continue
                    uid = label_to_uid.setdefault(label, len(label_to_uid))
                    if uid not in uid_to_label:
                        uid_to_label[uid] = label
                    xyxy = box.xyxy[0].cpu().numpy()
                    conf = float(box.conf[0].item())
                    dets.append([float(xyxy[0]), float(xyxy[1]), float(xyxy[2]), float(xyxy[3]), uid, conf])
            except Exception as e:
                self.model_error = str(e)
        dets = self._nms_dets(dets, _IOU)
        # set class map untuk render/status
        self._idx_to_label = dict(uid_to_label)
        self._keep_idx = set(uid_to_label.keys())
        return dets

    # ------------------------------------------------------------------
    # Auto day/night (1 model aktif + ByteTrack dipertahankan)
    # ------------------------------------------------------------------
    def configure_auto(self, day_path, night_path, day_label="", night_label="", day_id="", night_id="",
                       day_start=_AUTO_DAY_START, day_end=_AUTO_DAY_END):
        self._auto.update({
            "day": day_path, "night": night_path,
            "day_label": day_label or os.path.basename(day_path or ""),
            "night_label": night_label or os.path.basename(night_path or ""),
            "day_id": day_id, "night_id": night_id,
            "day_start": int(day_start), "day_end": int(day_end),
        })

    def _frame_brightness(self):
        frame = getattr(self, "_frame", None)
        if frame is None:
            return None
        try:
            small = frame
            h, w = frame.shape[:2]
            if w > 320:
                small = cv2.resize(frame, (320, max(1, int(h * 320 / w))))
            hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
            return float(hsv[:, :, 2].mean())
        except Exception:
            return None

    def _decide_regime(self, brightness):
        lt = time.localtime()
        hour = lt.tm_hour + lt.tm_min / 60.0
        ds = float(self._auto.get("day_start", _AUTO_DAY_START))
        de = float(self._auto.get("day_end", _AUTO_DAY_END))
        time_regime = "day" if (ds <= hour < de) else "night"
        reason = f"waktu({lt.tm_hour:02d}:{lt.tm_min:02d})"
        regime = time_regime
        if brightness is not None:
            reason += f", kecerahan({brightness:.0f})"
            # override kuat dari kecerahan
            if time_regime == "day" and brightness <= 22.0:
                regime, reason = "night", reason + " -> gelap"
            elif time_regime == "night" and brightness >= 88.0:
                regime, reason = "day", reason + " -> terang"
        return regime, reason

    def _switch_auto_regime(self, regime):
        path = self._auto.get(regime)
        label = self._auto.get(f"{regime}_label") or regime
        if not path or not os.path.exists(path):
            return {"ok": False, "error": f"Model {regime} tidak ditemukan: {path}"}
        # sudah aktif & model sama -> skip
        if self.auto_regime == regime and os.path.normcase(os.path.abspath(self.model_path or "")) == os.path.normcase(os.path.abspath(path)):
            return {"ok": True, "skipped": True}
        res = self._activate_single(path, keep_mode="auto", active_label=label)
        if res.get("ok"):
            self.auto_regime = regime
            self._active_model_label = label
        return res

    def enable_auto(self):
        """Aktifkan mode auto dan pilih model awal (ByteTrack tetap)."""
        if not self._auto.get("day") or not self._auto.get("night"):
            return {"ok": False, "error": "Model day/night belum dikonfigurasi"}
        self.mode = "auto"
        self.ensemble_label = ""
        self._ensemble = []
        self._auto_pending = None
        self._auto_pending_since = 0.0
        self.auto_brightness = self._frame_brightness()
        regime, reason = self._decide_regime(self.auto_brightness)
        self.auto_reason = reason
        res = self._switch_auto_regime(regime)
        if not res.get("ok"):
            return res
        self._auto_last_check = time.time()
        return {"ok": True, "mode": "auto", "regime": self.auto_regime, "reason": self.auto_reason,
                "model_label": self._active_model_label}

    def _auto_tick(self):
        if getattr(self, "mode", "") != "auto":
            return
        now = time.time()
        if now - float(getattr(self, "_auto_last_check", 0) or 0) < _AUTO_CHECK_S:
            return
        self._auto_last_check = now
        self.auto_brightness = self._frame_brightness()
        desired, reason = self._decide_regime(self.auto_brightness)
        self.auto_reason = reason
        current = getattr(self, "auto_regime", None)
        if desired == current:
            self._auto_pending = None
            self._auto_pending_since = 0.0
            return
        if self._auto_pending != desired:
            self._auto_pending = desired
            self._auto_pending_since = now
            return
        if now - float(self._auto_pending_since or now) >= _AUTO_SWITCH_HOLD_S:
            self._switch_auto_regime(desired)
            self._auto_pending = None
            self._auto_pending_since = 0.0

    def reload_ensemble(self, items, label=None):
        """Aktifkan mode ensemble gabungan beberapa model.
        items: [{path, label?}, ...] atau [path, ...]
        """
        norm = []
        for it in (items or []):
            p = it if isinstance(it, str) else (it or {}).get("path")
            lab = None if isinstance(it, str) else (it or {}).get("label")
            if p and os.path.exists(p):
                norm.append({"path": p, "label": lab or os.path.basename(p)})
        if not norm:
            return {"ok": False, "error": "Tidak ada model valid untuk ensemble"}
        try:
            import torch
            from ultralytics import YOLO
            device = "0" if torch.cuda.is_available() else "cpu"
            loaded = []
            for it in norm:
                m = YOLO(it["path"])
                idx_to_label, keep_idx = self._build_class_map_for(m)
                loaded.append({"path": it["path"], "label": it["label"], "model": m,
                               "idx_to_label": idx_to_label, "keep_idx": keep_idx})
        except Exception as e:
            with self._lock:
                self.model_error = f"gagal muat ensemble: {e}"
                self.online = False
            return {"ok": False, "error": f"gagal muat ensemble: {e}"}

        ens_label = label or " + ".join([x["label"] for x in loaded])
        with self._lock:
            self.mode = "ensemble"
            self.ensemble_label = ens_label
            self._ensemble = loaded
            self.device = device
            self._use_bytetrack = False  # ensemble pakai predict+NMS + centroid tracker
            self._bt_tracks = {}
            self._bt_error = None
            self._tracks = []
            self._next_tid = 1
            self._proc_times = []
            self._fps = 0.0
            self.model_error = None
            self.online = True
            self._stats_snapshot = None
            self.model = loaded[0]["model"] if loaded else None
            self.model_path = loaded[0]["path"] if loaded else self.model_path
            with self._buf_lock:
                self._buf_frames.clear()
        return {"ok": True, "mode": "ensemble", "label": ens_label, "count": len(loaded)}

    # ------------------------------------------------------------------
    # ambil 1 frame segar dari segmen HLS terbaru -> simpan ke buffer
    # ------------------------------------------------------------------
    def _next_targets(self, segs, limit):
        """Segmen berikutnya yang perlu diunduh.

        buffer_ahead=True: berurutan setelah segmen terakhir (playback kontinu).
        buffer_ahead=False: hanya segmen terbaru yang belum diproses (low latency).
        """
        if not getattr(self, "buffer_ahead", False):
            for url in reversed(segs):
                if url not in self._seen_segs:
                    return [url]
            return []
        if self._last_seg is None:
            # awal: mulai 3 segmen di belakang live edge -> cadangan ~7 dtk
            start = max(0, len(segs) - 4)
        elif self._last_seg in segs:
            start = segs.index(self._last_seg) + 1
        else:
            # tertinggal terlalu jauh / UUID berganti: lompat ke dekat live edge,
            # jangan memutar ulang segmen lama (menambah delay tanpa manfaat)
            start = max(0, len(segs) - 2)
        out = []
        for url in segs[start:]:
            if url in self._seen_segs:
                continue
            out.append(url)
            if len(out) >= limit:
                break
        return out

    def _get_pool(self):
        """ThreadPoolExecutor tetap: batasi koneksi paralel & pakai ulang TLS."""
        if getattr(self, "_dl_pool", None) is None:
            from concurrent.futures import ThreadPoolExecutor
            self._dl_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ai-dl")
        return self._dl_pool

    def _fetch_bytes(self, u):
        t = time.time()
        try:
            data = self.fetch(u).content
        except Exception as e:
            self._last_upstream_error = str(e)
            data = None
        self._dl_times.append((time.time() - t) * 1000.0)
        return data

    def _stash_bg(self, u, fut):
        """Callback unduhan: simpan ke cache (dipakai playback berurutan)."""
        self._inflight.discard(u)
        try:
            data = fut.result()
        except Exception:
            data = None
        if not data:
            n = int(self._seg_fails.get(u, 0)) + 1
            self._seg_fails[u] = n
            if n >= 2:
                self._seen_segs.add(u)  # terus gagal -> lewati, jangan blokir antrean
            return
        self._seg_fails.pop(u, None)
        with self._prefetch_lock:
            if len(self._prefetch) < 24:
                self._prefetch[u] = data
            else:
                self._seen_segs.add(u)

    def _submit_downloads(self, urls):
        """Mulai unduh segmen di latar belakang (tidak menunggu selesai)."""
        if not urls:
            return
        pool = self._get_pool()
        for u in urls:
            if u in self._inflight:
                continue
            with self._prefetch_lock:
                if u in self._prefetch:
                    continue
            self._inflight.add(u)
            fut = pool.submit(self._fetch_bytes, u)
            fut.add_done_callback(lambda f, uu=u: self._stash_bg(uu, f))

    def _playlist(self, stream_url):
        """Ambil playlist terbaru (urutan segmen + durasi EXTINF)."""
        base = stream_url.rsplit("/", 1)[0]
        pl = self.fetch(stream_url)
        body = pl.content.decode("utf-8", errors="ignore")
        segs, durs = _parse_playlist_ext(body, stream_url, base)
        if segs:
            self._segs = segs
            self._seg_durs = {u: d for u, d in zip(segs, durs)}
            self._pl_at = time.time()

    def _drain_ready(self):
        """Ambil frame dari segmen yang SUDAH terunduh, berurutan. Tanpa jaringan."""
        segs = self._segs
        if not segs:
            return [], None
        if self._last_seg is None:
            # awal: mulai 4 segmen di belakang live edge -> cadangan ~9 dtk
            start = max(0, len(segs) - 4)
        elif self._last_seg in segs:
            start = segs.index(self._last_seg) + 1
        else:
            # segmen terakhir keluar playlist: pakai cache paling awal yang tersisa
            idxs = [segs.index(u) for u in list(self._prefetch) if u in segs]
            start = min(idxs) if idxs else max(0, len(segs) - 2)

        frames = []
        last_ok = None
        for u in segs[start:]:
            with self._prefetch_lock:
                data = self._prefetch.pop(u, None)
            if data is None:
                break  # tunggu segmen ini; jangan lompat urutan
            self._seen_segs.add(u)
            fr = _decode_frames(data, _FRAMES_PER_SEG)
            if not fr:
                last_ok = u
                continue
            dur = self._seg_durs.get(u)
            if dur and dur > 0.2:
                try:
                    self._src_interval = max(0.015, min(0.25, float(dur) / len(fr)))
                except Exception:
                    pass
            frames.extend(fr)
            last_ok = u
        return frames, last_ok

    def _ingest_once(self, stream_url) -> bool:
        """Satu siklus ingest: drain cache -> isi unduhan -> drain lagi.

        Tidak pernah menunggu satu segmen lambat: unduhan berjalan di pool
        latar, playback mengambil segmen yang sudah siap secara berurutan.
        """
        t_ing = time.time()
        gen = self._source_gen
        _t_dec = time.time()
        frames, last_ok = self._drain_ready()
        self._last_decode_ms = round((time.time() - _t_dec) * 1000.0, 1)

        # Playlist cukup dipoll saat antrean menipis; kalau buffer sehat jarang.
        q = len(self._buf_frames)
        if not getattr(self, "buffer_ahead", False):
            interval_pl = 0.8
        elif q < _FRAME_QUEUE * 0.5:
            interval_pl = 0.8
        elif q < _FRAME_QUEUE * 0.8:
            interval_pl = 1.4
        else:
            interval_pl = 2.2

        if (not self._segs) or (time.time() - self._pl_at >= interval_pl):
            try:
                self._playlist(stream_url)
                self._last_upstream_error = None
            except Exception as e:
                self._last_upstream_error = str(e)

            if self._segs:
                # buang state segmen yang sudah keluar playlist (jangan clear:
                # bisa memutar ulang segmen lama)
                keep = set(self._segs)
                if self._last_seg:
                    keep.add(self._last_seg)
                self._seen_segs &= keep
                with self._prefetch_lock:
                    for k in list(self._prefetch):
                        if k not in keep:
                            self._prefetch.pop(k, None)
                if len(self._seg_fails) > 64:
                    self._seg_fails = {k: v for k, v in self._seg_fails.items() if k in keep}

                # jaga beberapa segmen di depan; makin kosong makin agresif
                if not getattr(self, "buffer_ahead", False):
                    limit = 1
                elif q < _FRAME_QUEUE * 0.35:
                    limit = 8
                elif q < _FRAME_QUEUE * 0.65:
                    limit = 5
                else:
                    limit = 3
                self._submit_downloads(self._next_targets(self._segs, limit))

                if not frames:
                    _t_dec2 = time.time()
                    frames, last_ok = self._drain_ready()
                    self._last_decode_ms = round((time.time() - _t_dec2) * 1000.0, 1)

        if frames:
            # low latency: ganti buffer (buang backlog lama)
            # buffer_ahead: tambahkan ke antrean -> playback tidak "patah-patah"
            # _lock dipakai bersama set_source(): frame dari kamera lama tidak
            # boleh masuk setelah sumber berganti.
            with self._lock:
                if gen != self._source_gen:
                    return False
                with self._buf_lock:
                    if getattr(self, "buffer_ahead", False):
                        before = len(self._buf_frames)
                        self._buf_frames.extend(frames)
                        cap = self._buf_frames.maxlen or 0
                        if cap:
                            self._buf_drops += max(0, before + len(frames) - cap)
                    else:
                        self._buf_frames.clear()
                        self._buf_frames.extend(frames)
                if last_ok:
                    self._last_seg = last_ok
                self._last_ingest_ok = time.time()
        elif gen != self._source_gen:
            return False

        self._last_ingest_ms = round((time.time() - t_ing) * 1000.0, 1)
        return bool(frames) or bool(self._inflight)

    # ------------------------------------------------------------------
    # deteksi + update keadaan
    # ------------------------------------------------------------------
    def _process_frame(self, frame):
        """Proses frame live di bawah kunci inferensi.

        Kunci yang sama dipakai `perf_session()`, jadi pengukuran performa
        tidak akan pernah berjalan bersamaan dengan pemrosesan live.
        """
        with self._infer_lock:
            self._process_frame_locked(frame)

    def _process_frame_locked(self, frame):
        self._frame = frame
        dets = []     # [x1, y1, x2, y2, cls, conf]  (cls = index di self._idx_to_label)
        det_ids = []  # id track (ByteTrack) per deteksi, None bila tidak ada
        if getattr(self, "mode", "single") == "ensemble" and getattr(self, "_ensemble", None):
            dets = self._infer_ensemble(frame)
            det_ids = [None] * len(dets)
        else:
            boxes = self._infer_boxes(frame)
            if boxes is not None:
                id_arr = None
                if getattr(boxes, "id", None) is not None:
                    try:
                        id_arr = boxes.id.cpu().numpy().astype(int).tolist()
                    except Exception:
                        id_arr = None
                for i, box in enumerate(boxes):
                    xyxy = box.xyxy[0].cpu().numpy()
                    cls = int(box.cls[0].item())
                    if cls not in self._keep_idx:
                        continue  # bukan kendaraan (mis. "traffic light")
                    conf = float(box.conf[0].item())
                    dets.append([float(xyxy[0]), float(xyxy[1]), float(xyxy[2]), float(xyxy[3]), cls, conf])
                    tid = None
                    if id_arr is not None and i < len(id_arr):
                        tid = int(id_arr[i])
                    det_ids.append(tid)

        h, w = frame.shape[:2]
        ts = time.time()

        today = time.strftime("%Y-%m-%d", time.localtime(ts))
        if today != self._date:
            # pergantian hari -> reset statistik harian
            self._date = today
            self._total = 0
            self._masuk = 0
            self._keluar = 0
            self._big_day = 0
            self._line_gate_count = 0
            self._line_big_count = 0
            self._tracks = []
            self._bt_tracks = {}
            self._win_start = ts
            self._last_eval = None
            self._rule_open = False

        # filter ROI: hanya kendaraan yang titik kontak jalan-nya di dalam poligon
        if self._roi_enabled and len(self._roi) >= 3 and dets:
            fd, fid = [], []
            for d, tid in zip(dets, det_ids):
                cx = ((d[0] + d[2]) / 2) / max(1, w)
                cy = d[3] / max(1, h)  # dasar box = titik kontak dengan jalan
                if self._in_roi(cx, cy):
                    fd.append(d)
                    fid.append(tid)
            dets, det_ids = fd, fid

        if any(x is not None for x in det_ids):
            self._update_tracks_bt(dets, det_ids)
        else:
            self._update_tracks(dets)
            det_ids = [None] * len(dets)

        # garis hitung: hitung kendaraan yang melintas menuju gerbang
        if self._line_enabled and len(self._line) == 2:
            self._count_crossings(w, h)

        # ----------------------------------------------------------------
        # Palang otomatis
        # - aturan kuota (default): palang DIBUKA begitu kendaraan besar yang
        #   melintas garis dalam satu jendela mencapai ambang. Saat jendela
        #   berakhir, hitungan Kecil/Besar direset; palang DITUTUP bila jendela
        #   yang baru selesai tidak mencapai ambang.
        # - bila aturan dimatikan: perilaku lama (kendaraan besar -> tutup).
        # ----------------------------------------------------------------
        if self._rule_enabled:
            barrier_now = self._apply_barrier_rule(ts)
        else:
            barrier_now = ts < self._barrier_until
            for d in dets:
                label = self._idx_to_label.get(int(d[4]), "?")
                if label in BIG_VEHICLES:
                    self._barrier_until = ts + _BARRIER_HOLD_S
                    barrier_now = True
                    if (not self._alerts or self._alerts[0]["ts"] != ts):
                        self._alerts.insert(0, {"ts": ts, "label": label})
                        del self._alerts[8:]

        # kontrol manual mengalahkan status otomatis (alert kendaraan besar)
        if self._barrier_manual is not None:
            barrier_now = self._barrier_manual

        active = len(self._tracks)
        density = min(100.0, round(active / _MAX_ACTIVE * 100))
        # "menuju gerbang" = track yang bergerak ke sisi gerbang (arah mengikuti
        # garis hitung, bukan asumsi selalu ke bawah).
        toward_gate = 0
        with self._lock:
            line = [tuple(p) for p in self._line]
            flip = self._line_flip
        if len(line) == 2:
            (ax, ay), (bx, by) = line
            mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
            s = (bx - ax) * (my + 0.1 - ay) - (by - ay) * (mx - ax)
            gate = (1 if s > 0 else -1)
            if flip:
                gate = -gate
            # normal garis dalam koordinat piksel (sama dengan arah kenaikan s)
            nx = -(by * h - ay * h)
            ny = (bx * w - ax * w)
            nlen = math.hypot(nx, ny) or 1.0
            for tr in self._tracks:
                ds = (nx * (tr.cx - tr.prev_cx) + ny * (tr.cy - tr.prev_cy)) / nlen
                if gate * ds >= _TOWARD_GATE_MOVE:
                    toward_gate += 1
        else:
            toward_gate = sum(1 for tr in self._tracks
                              if tr.cy - tr.prev_cy >= _TOWARD_GATE_MOVE)

        classes = {}
        for d in dets:
            lbl = self._idx_to_label.get(int(d[4]), "?")
            classes[lbl] = classes.get(lbl, 0) + 1

        with self._lock:
            self._stats_snapshot = {
                "ok": True,
                "online": self.online,
                "ts": ts,
                "date": self._date,
                "total": self._total,
                "masuk": self._masuk,
                "keluar": self._keluar,
                "big": self._big_day,
                "toward_gate": toward_gate,
                "active": active,
                "density": density,
                "barrier": barrier_now,
                "barrier_manual": self._barrier_manual,
                "barrier_rule": self._rule_info_locked(),
                "fps": round(self._fps, 2),
                "classes": classes,
                "roi": {"points": self._roi, "enabled": self._roi_enabled},
                "line": {"points": self._line, "enabled": self._line_enabled,
                         "flip": self._line_flip},
                "gate_count": self._line_gate_count,
                "gate_big_count": self._line_big_count,
                "gate_small_count": max(0, self._line_gate_count - self._line_big_count),
                "alerts": list(self._alerts),
                "detections": [{
                    "x1": round(d[0] / max(1, w), 4),
                    "y1": round(d[1] / max(1, h), 4),
                    "x2": round(d[2] / max(1, w), 4),
                    "y2": round(d[3] / max(1, h), 4),
                    "cls": self._idx_to_label.get(int(d[4]), "?"),
                    "conf": round(d[5], 3),
                    "id": det_ids[k] if k < len(det_ids) else None,
                } for k, d in enumerate(dets)],
            }

    # ------------------------------------------------------------------
    # ROI (area jalan): poligon ternormalisasi untuk membatasi deteksi
    # ------------------------------------------------------------------
    def set_roi(self, points, enabled=True):
        """Simpan poligon ROI. `points` = [[x,y],...] ternormalisasi 0..1."""
        pts = []
        for p in (points or []):
            try:
                pts.append([max(0.0, min(1.0, float(p[0]))),
                            max(0.0, min(1.0, float(p[1])))])
            except (TypeError, ValueError, IndexError):
                continue
        with self._lock:
            self._roi = pts
            self._roi_enabled = bool(enabled) and len(pts) >= 3

    def _in_roi(self, x, y):
        """Ray casting: apakah (x,y) ternormalisasi ada di dalam poligon ROI."""
        poly = self._roi
        n = len(poly)
        if n < 3:
            return True
        inside = False
        j = n - 1
        for i in range(n):
            xi, yi = poly[i]
            xj, yj = poly[j]
            if (yi > y) != (yj > y):
                xt = (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi
                if x < xt:
                    inside = not inside
            j = i
        return inside

    # ------------------------------------------------------------------
    # garis hitung (counting line): hitung kendaraan menuju gerbang
    # ------------------------------------------------------------------
    def set_line(self, points, enabled=True, flip=False):
        """Simpan garis hitung. `points` = [[x1,y1],[x2,y2]] ternormalisasi 0..1."""
        pts = []
        for p in (points or [])[:2]:
            try:
                pts.append([max(0.0, min(1.0, float(p[0]))),
                            max(0.0, min(1.0, float(p[1])))])
            except (TypeError, ValueError, IndexError):
                continue
        with self._lock:
            self._line = pts
            self._line_enabled = bool(enabled) and len(pts) == 2
            self._line_flip = bool(flip)
            self._line_dirty = True

    def reset_stats(self):
        """Reset semua hitungan statistik; track & posisi aktif tidak diubah."""
        with self._lock:
            self._total = 0
            self._masuk = 0
            self._keluar = 0
            self._big_day = 0
            self._line_gate_count = 0
            self._line_big_count = 0
            self._alerts = []
            self._barrier_until = 0.0
            # mulai jendela kuota baru; palang mengikuti aturan lagi
            self._win_start = time.time()
            self._last_eval = None
            if self._rule_enabled:
                self._rule_open = False
            snap = dict(self._stats_snapshot or {})
            if snap:
                snap.update({
                    "ts": time.time(),
                    "total": 0, "masuk": 0, "keluar": 0, "big": 0,
                    "gate_count": 0, "gate_big_count": 0, "gate_small_count": 0, "alerts": [],
                    "barrier": bool(self._barrier_manual) if self._barrier_manual is not None else False,
                    "barrier_manual": self._barrier_manual,
                })
                self._stats_snapshot = snap

    def set_barrier_manual(self, down):
        """Kontrol palang manual: down=True -> tutup (HALANG), False -> buka."""
        down = bool(down)
        with self._lock:
            self._barrier_manual = down
            if not down:
                self._barrier_until = 0.0
            snap = dict(self._stats_snapshot or {})
            if snap:
                snap["ts"] = time.time()
                snap["barrier"] = down
                snap["barrier_manual"] = down
                snap["barrier_mode"] = "manual"
                self._stats_snapshot = snap

    def set_barrier_mode(self, mode):
        """Pilih mode palang: 'auto' (ikut deteksi) atau 'manual'.

        Saat beralih ke manual, status palang terakhir dipertahankan supaya
        palang fisik tidak bergerak tanpa perintah operator.
        """
        mode = str(mode or "").strip().lower()
        if mode not in ("auto", "manual"):
            raise ValueError("mode harus 'auto' atau 'manual'")
        with self._lock:
            if mode == "auto":
                self._barrier_manual = None
                barrier_now = (not self._rule_open if self._rule_enabled
                               else time.time() < self._barrier_until)
            else:
                snap0 = self._stats_snapshot or {}
                cur = snap0.get("barrier")
                if cur is None:
                    cur = bool(self._barrier_manual)
                self._barrier_manual = bool(cur)
                barrier_now = bool(cur)
            snap = dict(self._stats_snapshot or {})
            if snap:
                snap["ts"] = time.time()
                snap["barrier"] = barrier_now
                snap["barrier_manual"] = self._barrier_manual
                snap["barrier_mode"] = mode
                self._stats_snapshot = snap

    # ------------------------------------------------------------------
    # aturan palang otomatis berbasis kuota kendaraan besar
    # ------------------------------------------------------------------
    def _rule_info_locked(self):
        """Ringkasan aturan kuota (pemanggil harus memegang `_lock`)."""
        now = time.time()
        end = self._win_start + self._rule_window_s
        return {
            "enabled": bool(self._rule_enabled),
            "window_min": round(self._rule_window_s / 60.0, 2),
            "min_big": int(self._rule_min_big),
            "open": bool(self._rule_open),
            "window_big": int(self._line_big_count),
            "window_total": int(self._line_gate_count),
            "window_start": round(self._win_start, 1),
            "window_end": round(end, 1),
            "remaining_s": max(0.0, round(end - now, 1)),
            "last_eval": self._last_eval,
        }

    def barrier_rule_info(self):
        with self._lock:
            return dict(self._rule_info_locked())

    def set_barrier_rule(self, enabled=None, window_min=None, min_big=None):
        """Atur aturan palang otomatis.

        Palang dibuka saat jumlah kendaraan besar yang melintas garis dalam
        satu jendela mencapai `min_big`, dan ditutup bila jendela berikutnya
        tidak mencapai ambang. Hitungan Kecil/Besar direset tiap jendela.

        `window_min` dalam menit (0,5 - 1440), `min_big` 1 - 100000.
        """
        with self._lock:
            if enabled is not None:
                self._rule_enabled = bool(enabled)
            if window_min is not None:
                try:
                    wm = float(window_min)
                except (TypeError, ValueError):
                    raise ValueError("jendela waktu tidak valid")
                if not (0.5 <= wm <= 1440):
                    raise ValueError("jendela waktu harus 0,5 - 1440 menit")
                self._rule_window_s = wm * 60.0
            if min_big is not None:
                try:
                    mb = int(float(min_big))
                except (TypeError, ValueError):
                    raise ValueError("jumlah kendaraan besar tidak valid")
                if not (1 <= mb <= 100000):
                    raise ValueError("jumlah kendaraan besar harus 1 - 100000")
                self._rule_min_big = mb
            # perubahan langsung berlaku: mulai jendela baru dari nol
            self._win_start = time.time()
            self._last_eval = None
            if self._rule_enabled:
                self._line_gate_count = 0
                self._line_big_count = 0
                self._rule_open = False
            else:
                self._rule_open = False
                self._barrier_until = 0.0
            snap = dict(self._stats_snapshot or {})
            if snap:
                snap["ts"] = time.time()
                snap["barrier_rule"] = self._rule_info_locked()
                if self._rule_enabled:
                    snap["gate_count"] = 0
                    snap["gate_big_count"] = 0
                    snap["gate_small_count"] = 0
                if self._barrier_manual is None and self._rule_enabled:
                    snap["barrier"] = not self._rule_open
                self._stats_snapshot = snap
            return dict(self._rule_info_locked())

    def _apply_barrier_rule(self, ts):
        """Evaluasi aturan kuota untuk satu frame.

        Return flag palang seperti snapshot: True = palang TERTUTUP.
        Palang dibuka (`_rule_open`) begitu jumlah kendaraan besar dalam
        jendela mencapai ambang; saat jendela berakhir, hitungan Kecil/Besar
        direset dan palang ditutup bila jendela itu tidak mencapai ambang.
        """
        if self._line_big_count >= self._rule_min_big:
            self._rule_open = True
        if ts - self._win_start >= self._rule_window_s:
            big_win = self._line_big_count
            total_win = self._line_gate_count
            self._last_eval = {
                "ts": round(ts, 1),
                "big": big_win,
                "total": total_win,
                "opened": big_win >= self._rule_min_big,
            }
            self._rule_open = big_win >= self._rule_min_big
            self._line_gate_count = 0
            self._line_big_count = 0
            self._win_start = ts
        return not self._rule_open

    def set_source(self, gid):
        """Ganti kamera sumber analisis (mis. Manyaran <-> ATP Tanjung Priok).

        Semua cache HLS, track, dan hitungan dibuang karena milik kamera lama.
        Model YOLO tetap dimuat (tidak reload) supaya perpindahan cepat.
        """
        gid = int(gid)
        with self._lock:
            self.gid = gid
            self._source_gen += 1
            self._last_seg = None
            self._segs = []
            self._seg_durs = {}
            self._pl_at = 0.0
            self._seen_segs = set()
            self._seg_fails = {}
            self._tracks = []
            self._bt_tracks = {}
            self._next_tid = 1
            self._line_dirty = True
            self._last_upstream_error = None
            self._src_interval = None
            self._fps = 0.0
            self._frame = None
            self._stats_snapshot = None
            self._total = 0
            self._masuk = 0
            self._keluar = 0
            self._big_day = 0
            self._line_gate_count = 0
            self._line_big_count = 0
            self._alerts = []
            self._barrier_until = 0.0
            self._date = time.strftime("%Y-%m-%d", time.localtime())
            # jendela kuota dimulai dari nol untuk kamera baru
            self._win_start = time.time()
            self._last_eval = None
            self._rule_open = False
        with self._buf_lock:
            self._buf_frames.clear()
            self._buf_drops = 0
        with self._prefetch_lock:
            self._prefetch.clear()
            self._inflight.clear()
        try:
            self._proc_times.clear()
            self._frame_stamps.clear()
        except Exception:
            pass
        return gid

    def _gate_sign(self):
        """Tanda sisi yang dianggap 'menuju gerbang'. Default sisi bawah garis;
        `_line_flip=True` membalik ke sisi atas."""
        (ax, ay), (bx, by) = self._line
        mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
        s = (bx - ax) * (my + 0.1 - ay) - (by - ay) * (mx - ax)
        sign = 1 if s > 0 else -1
        return -sign if self._line_flip else sign

    def _count_crossings(self, w, h):
        """Deteksi lintasan garis hitung per track (titik kontak jalan)."""
        # snapshot garis + flag di bawah lock supaya edit garis dari request
        # lain tidak menghasilkan hitungan palsu satu frame.
        with self._lock:
            line = [tuple(p) for p in self._line]
            flip = self._line_flip
            dirty = self._line_dirty
            self._line_dirty = False
        if len(line) != 2:
            return
        (ax, ay), (bx, by) = line
        mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
        s = (bx - ax) * (my + 0.1 - ay) - (by - ay) * (mx - ax)
        gate = (1 if s > 0 else -1)
        if flip:
            gate = -gate
        if dirty:
            # garis baru (mis. hasil edit ROI/garis): jangan bandingkan sisi
            # lama vs sisi baru -> hindari hitungan palsu satu frame.
            for tr in self._tracks:
                tr.side = None
        for tr in self._tracks:
            d = tr.box
            if d is None:
                continue
            x = ((d[0] + d[2]) / 2) / max(1, w)
            y = d[3] / max(1, h)  # dasar box = titik kontak dengan jalan
            s = (bx - ax) * (y - ay) - (by - ay) * (x - ax)
            side = 1 if s > 0 else -1
            if tr.side is None:
                tr.side = side
                continue
            if not tr.counted and tr.side != gate and side == gate:
                tr.counted = True
                self._line_gate_count += 1
                if tr.label in BIG_VEHICLES:
                    self._line_big_count += 1
            tr.side = side

    # ------------------------------------------------------------------
    # inferensi: ByteTrack (ID stabil) dengan fallback predict murni
    # ------------------------------------------------------------------
    def _infer_boxes(self, frame):
        if self._use_bytetrack:
            try:
                res = self.model.track(
                    source=frame, persist=True, tracker="bytetrack.yaml",
                    conf=_CONF, iou=_IOU, imgsz=_IMGSZ, verbose=False,
                    device=self.device,
                )
                self._bt_error = None
                if res and res[0].boxes is not None:
                    return res[0].boxes
                return None
            except Exception as e:
                # tracker bermasalah -> matikan ByteTrack, pakai centroid
                self._bt_error = str(e)
                self._use_bytetrack = False
        try:
            res = self.model.predict(source=frame, conf=_CONF, iou=_IOU,
                                     imgsz=_IMGSZ, verbose=False, device=self.device)
            if res and res[0].boxes is not None:
                return res[0].boxes
        except Exception as e:
            self.model_error = str(e)
        return None

    # ------------------------------------------------------------------
    # tracking berbasis ID ByteTrack (tid stabil per kendaraan)
    # ------------------------------------------------------------------
    def _update_tracks_bt(self, dets, det_ids):
        seen = set()
        for d, tid in zip(dets, det_ids):
            if tid is None:
                continue
            seen.add(tid)
            label = self._idx_to_label.get(int(d[4]), "?")
            cx, cy = (d[0] + d[2]) / 2, (d[1] + d[3]) / 2
            tr = self._bt_tracks.get(tid)
            if tr is None:
                tr = _Track(tid, label, cx, cy, d)
                self._bt_tracks[tid] = tr
                self._total += 1
                self._masuk += 1
                if label in BIG_VEHICLES:
                    self._big_day += 1
            else:
                tr.prev_cx = tr.cx
                tr.prev_cy = tr.cy
                tr.cx, tr.cy = cx, cy
                tr.box = d
                tr.label = label
                tr.miss = 0
                tr.hits += 1
        # track yang tidak muncul frame ini
        for tid, tr in list(self._bt_tracks.items()):
            if tid in seen:
                continue
            tr.miss += 1
            if tr.miss > _MAX_MISS:
                self._keluar += 1
                del self._bt_tracks[tid]
        self._tracks = list(self._bt_tracks.values())

    # ------------------------------------------------------------------
    # tracking centroid sederhana (fallback)
    # ------------------------------------------------------------------
    def _update_tracks(self, dets):
        # centroid per deteksi
        centroids = [((d[0] + d[2]) / 2, (d[1] + d[3]) / 2) for d in dets]
        used = [False] * len(dets)
        new_tracks = []

        for tr in self._tracks:
            best_i = -1
            best_d = _MATCH_DIST
            for i, (cx, cy) in enumerate(centroids):
                if used[i]:
                    continue
                d = ((tr.cx - cx) ** 2 + (tr.cy - cy) ** 2) ** 0.5
                if d < best_d:
                    best_d = d
                    best_i = i
            if best_i >= 0:
                used[best_i] = True
                tr.prev_cx = tr.cx
                tr.prev_cy = tr.cy
                tr.cx, tr.cy = centroids[best_i]
                tr.box = dets[best_i]
                tr.miss = 0
                tr.hits += 1
                new_tracks.append(tr)
            else:
                tr.miss += 1
                if tr.miss <= _MAX_MISS:
                    new_tracks.append(tr)
                else:
                    # objek keluar dari frame
                    self._keluar += 1

        # deteksi baru -> unknown -> track baru = kendaraan masuk
        for i, (cx, cy) in enumerate(centroids):
            if used[i]:
                continue
            label = self._idx_to_label.get(int(dets[i][4]), "?")
            new_tracks.append(_Track(self._next_tid, label, cx, cy, dets[i]))
            self._next_tid += 1
            self._total += 1
            self._masuk += 1
            if label in BIG_VEHICLES:
                self._big_day += 1

        self._tracks = new_tracks

    # ------------------------------------------------------------------
    # akses eksternal
    # ------------------------------------------------------------------
    def status(self):
        with self._lock:
            snap = dict(getattr(self, "_stats_snapshot", None) or {})
        snap.setdefault("ok", self.model is not None or getattr(self, "mode", "") == "ensemble")
        snap["online"] = self.online
        snap["barrier_manual"] = getattr(self, "_barrier_manual", None)
        snap["barrier_mode"] = "manual" if snap["barrier_manual"] is not None else "auto"
        if snap["barrier_manual"] is not None:
            snap["barrier"] = bool(snap["barrier_manual"])
        snap["barrier_rule"] = self.barrier_rule_info()
        if snap.get("barrier") is None:
            snap["barrier"] = (not self._rule_open) if self._rule_enabled else False
        snap["error"] = self.model_error
        snap["upstream"] = self._last_upstream_error
        snap["gid"] = self.gid
        snap["mode"] = getattr(self, "mode", "single")
        snap["device"] = getattr(self, "device", "cpu")
        snap["model_path"] = os.path.basename(getattr(self, "model_path", "") or "")
        try:
            _mp = getattr(self, "model_path", "") or ""
            _base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            snap["model_rel"] = os.path.relpath(_mp, _base).replace("\\", "/") if _mp else None
        except Exception:
            snap["model_rel"] = None
        snap["use_bytetrack"] = bool(getattr(self, "_use_bytetrack", False))
        try:
            snap["queue"] = len(self._buf_frames)
            snap["buf_drops"] = int(getattr(self, "_buf_drops", 0) or 0)
            snap["buffer_ahead"] = bool(getattr(self, "buffer_ahead", False))
            _si = getattr(self, "_src_interval", None)
            snap["src_fps"] = round(1.0 / _si, 2) if _si else None
            snap["dl_ms"] = round(statistics.median(self._dl_times), 1) if self._dl_times else None
            snap["cache"] = len(self._prefetch)
            snap["inflight"] = len(self._inflight)
            snap["decode_ms"] = getattr(self, "_last_decode_ms", None)
            snap["ingest_ms"] = getattr(self, "_last_ingest_ms", None)
            _iok = getattr(self, "_last_ingest_ok", 0.0) or 0.0
            snap["ingest_age"] = round(time.time() - _iok, 2) if _iok else None
        except Exception:
            snap["queue"] = None
            snap["buf_drops"] = None
        try:
            stamps = list(getattr(self, "_frame_stamps", []))
            if len(stamps) >= 2:
                span = stamps[-1] - stamps[0]
                snap["proc_fps"] = round((len(stamps) - 1) / span, 2) if span > 0 else 0.0
            else:
                snap["proc_fps"] = 0.0
        except Exception:
            snap["proc_fps"] = None
        try:
            import torch
            snap["cuda_available"] = bool(torch.cuda.is_available())
            snap["torch_version"] = torch.__version__
            snap["torch_cuda"] = getattr(torch.version, "cuda", None)
            snap["gpu_name"] = torch.cuda.get_device_name(0) if torch.cuda.is_available() else None
            mdl = getattr(self, "model", None)
            if mdl is not None:
                d = getattr(mdl, "device", None)
                snap["model_device"] = str(d) if d is not None else None
        except Exception as e:
            snap["cuda_error"] = str(e)
        if snap["mode"] == "ensemble":
            snap["ensemble_label"] = getattr(self, "ensemble_label", "")
            snap["ensemble_count"] = len(getattr(self, "_ensemble", []) or [])
            snap["ensemble_models"] = [os.path.basename(m.get("path", "")) for m in (getattr(self, "_ensemble", []) or [])]
        elif snap["mode"] == "auto":
            snap["auto_regime"] = getattr(self, "auto_regime", None)
            snap["auto_brightness"] = getattr(self, "auto_brightness", None)
            snap["auto_reason"] = getattr(self, "auto_reason", "")
            snap["auto_model_label"] = getattr(self, "_active_model_label", "")
        return snap


def _parse_playlist_ext(body, stream_url, base):
    """Parse playlist m3u8 -> (segments, durasi EXTINF per segmen).

    Durasi dipakai untuk menghitung laju frame asli (fps) supaya playback
    AI bisa dipacing sama dengan sumber. Entri tanpa EXTINF -> None.
    """
    segs = []
    durs = []
    pending = None
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            try:
                pending = float(line.split(":", 1)[1].split(",")[0])
            except Exception:
                pending = None
            continue
        if line.startswith("#"):
            continue
        if line.startswith("http://") or line.startswith("https://"):
            segs.append(line)
        elif line.startswith("/"):
            segs.append(f"{stream_url.rsplit('/', 2)[0]}{line}")
        else:
            segs.append(f"{base}/{line.lstrip('/')}")
        durs.append(pending)
        pending = None
    return segs, durs


def _parse_playlist(body, stream_url, base):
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


def _decode_frames(ts_bytes, max_frames=1):
    """Decode beberapa frame dari segmen .ts secara kronologis.

    Catatan penting: `CAP_PROP_FRAME_COUNT` pada segmen .ts dari jmlive tidak
    akurat (mis. dilaporkan 70 padahal nyata 32). Dulu angka itu dipakai untuk
    memilih index frame, sehingga hanya ~15 dari 32 frame yang ter-decode dan
    playback jadi "patah-patah". Sekarang semua frame dibaca dulu (satu pass),
    lalu disubsample di memori bila perlu.
    """
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".ts", delete=False) as f:
            f.write(ts_bytes)
            tmp = f.name
        cap = cv2.VideoCapture(tmp)
        if not cap.isOpened():
            return []
        frames = []
        while True:
            ok, f2 = cap.read()
            if not ok:
                break
            frames.append(f2)
        cap.release()
        if not frames:
            return []
        if max_frames and max_frames > 0 and len(frames) > max_frames:
            if max_frames == 1:
                return [frames[-1]]
            # spread merata, selalu sertakan frame terakhir (paling utuh)
            step = (len(frames) - 1) / float(max_frames - 1)
            out = []
            seen = set()
            for i in range(max_frames):
                idx = int(round(i * step))
                if idx not in seen:
                    seen.add(idx)
                    out.append(frames[idx])
            return out
        return frames
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass
