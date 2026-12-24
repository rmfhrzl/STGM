"""Dashboard video rekaman untuk menu Uji Performa.

Pipeline-nya sama dengan monitoring live (deteksi + ByteTrack + ROI + garis
hitung + statistik), hanya sumber frame-nya file rekaman. Seluruh state
(track, hitungan, ROI/garis) terpisah dari engine live supaya statistik dan
status palang monitoring tidak berubah.
"""
from __future__ import annotations

import math
import threading
import time

import cv2

from app.ai_engine import (BIG_VEHICLES, _BARRIER_HOLD_S, _MAX_MISS,
                           _MATCH_DIST, _Track)
from app.overlay import annotate


class PerfVideoSession:
    """Sesi putar + analisis satu file video untuk tab Uji Performa."""

    def __init__(self, engine):
        self.engine = engine
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._cap = None
        self._path = None
        self._video = None
        self._pending = None
        self._status = "idle"   # idle | ready | playing | paused | ended | error
        self._error = None
        self._width = 0
        self._height = 0
        self._fps = 25.0
        self._total_frames = 0
        self._position = 0
        self._proc_fps = 0.0
        self._frame_stamps = []
        self._timing = {}
        self._last_jpeg_at = 0.0
        self._use_bytetrack = False

        # konfigurasi tampilan
        self._roi = []
        self._roi_enabled = False
        self._line = []
        self._line_enabled = False
        self._line_flip = False
        self._line_dirty = False

        # statistik (terpisah dari live)
        self._tracks = []
        self._by_id = {}
        self._next_tid = 1
        self._total = 0
        self._keluar = 0
        self._gate_count = 0
        self._gate_big = 0
        self._toward_gate = 0
        self._classes = {}
        self._dets = []
        self._settings = {}

        # palang otomatis/manual khusus sesi rekaman (memakai waktu video)
        self._barrier = False          # True = palang TERTUTUP
        self._barrier_manual = None    # None=otomatis, True=turun, False=naik
        self._barrier_until = 0.0      # mode lama: tutup sementara (detik video)
        self._barrier_sent = None      # status terakhir yang dikirim ke perangkat
        self._barrier_sink = None
        self._idle_cb = None
        self._rule_enabled = True
        self._rule_window_s = 300.0
        self._rule_min_big = 30
        self._rule_open = False
        self._win_start = 0.0
        self._last_eval = None

        # info HUD (diisi server: model/device)
        self._hud = {}
        self._publish = None

    # ------------------------------------------------------------------
    # konfigurasi / callback
    # ------------------------------------------------------------------
    def set_publisher(self, fn):
        """fn(video_id, jpeg_bytes) dipanggil untuk setiap frame pratinjau."""
        self._publish = fn

    def set_hud_info(self, info):
        with self._lock:
            self._hud = dict(info or {})

    def set_settings(self, settings):
        with self._lock:
            self._settings = dict(settings or {})

    def set_barrier_sink(self, fn):
        """fn(closed: bool) dipanggil saat status palang sesi berubah."""
        self._barrier_sink = fn

    def set_idle_callback(self, fn):
        """fn() dipanggil saat sesi berhenti/selesai (sinkronkan palang ke live)."""
        self._idle_cb = fn

    # ------------------------------------------------------------------
    # siklus video
    # ------------------------------------------------------------------
    def load(self, meta, path, roi=None, line=None):
        """Buka video dan tampilkan frame pertama (tanpa inferensi)."""
        self.pause()
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("Sesi video sebelumnya masih berhenti. Coba lagi.")
        self._release_cap()
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            try:
                cap.release()
            except Exception:
                pass
            raise RuntimeError("Video tidak dapat dibuka oleh OpenCV")
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        ok, frame = cap.read()
        if not ok:
            cap.release()
            raise RuntimeError("Video tidak memiliki frame yang bisa dibaca")
        with self._lock:
            self._cap = cap
            self._path = path
            self._video = dict(meta or {})
            self._video.update({
                "width": width, "height": height,
                "fps": round(fps, 2) if fps else None,
                "frames": total or None,
                "duration_s": round(total / fps, 2) if (total and fps) else None,
            })
            self._width = width
            self._height = height
            self._fps = fps if 1.0 <= fps <= 240.0 else 25.0
            self._total_frames = total
            self._position = 0
            self._pending = frame
            self._status = "ready"
            self._error = None
            self._proc_fps = 0.0
            self._frame_stamps = []
            if roi is not None:
                self._roi = [list(p) for p in (roi.get("points") or [])]
                self._roi_enabled = bool(roi.get("enabled")) and len(self._roi) >= 3
            if line is not None:
                self._line = [list(p) for p in (line.get("points") or [])][:2]
                self._line_enabled = bool(line.get("enabled")) and len(self._line) == 2
                self._line_flip = bool(line.get("flip"))
        self.reset_stats()
        self._publish_still(frame)
        return self.snapshot()

    def play(self):
        with self._lock:
            if self._cap is None:
                raise RuntimeError("Belum ada video yang dimuat")
            if self._status == "ended":
                return self.snapshot()
            if self._thread is not None and self._thread.is_alive():
                return self.snapshot()
            self._stop.clear()
            self._status = "playing"
            self._error = None
            self._barrier_sent = None
            self._thread = threading.Thread(
                target=self._run, name="perf-video", daemon=True)
            self._thread.start()
        return self.snapshot()

    def pause(self, timeout=8.0):
        self._stop.set()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)
        with self._lock:
            if self._status in ("playing",):
                self._status = "paused"
        return self.snapshot()

    def restart(self, autoplay=False):
        with self._lock:
            path = self._path
            meta = dict(self._video or {})
            roi = {"points": [list(p) for p in self._roi], "enabled": self._roi_enabled}
            line = {"points": [list(p) for p in self._line], "enabled": self._line_enabled,
                    "flip": self._line_flip}
            settings = dict(self._settings)
        if not path:
            raise RuntimeError("Belum ada video yang dimuat")
        self.pause()
        self.load(meta, path, roi, line)
        self.set_settings(settings)
        if autoplay:
            self.play()
        return self.snapshot()

    def stop(self):
        """Hentikan sesi dan lepaskan file (state kembali idle)."""
        self.pause()
        self._release_cap()
        with self._lock:
            self._status = "idle"
            self._video = None
            self._path = None
            self._pending = None
            self._position = 0
            self._total_frames = 0
            self._proc_fps = 0.0
        self.reset_stats()
        return self.snapshot()

    def _release_cap(self):
        with self._lock:
            cap = self._cap
            self._cap = None
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # setelan ROI / garis / statistik
    # ------------------------------------------------------------------
    def set_roi(self, points, enabled=True):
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
        return self.snapshot()

    def set_line(self, points, enabled=True, flip=False):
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
        return self.snapshot()

    def reset_stats(self):
        with self._lock:
            self._tracks = []
            self._by_id = {}
            self._next_tid = 1
            self._total = 0
            self._keluar = 0
            self._gate_count = 0
            self._gate_big = 0
            self._toward_gate = 0
            self._classes = {}
            self._dets = []
            self._barrier_until = 0.0
            now = (self._position / self._fps) if self._fps else 0.0
            self._win_start = now
            self._last_eval = None
            if self._rule_enabled:
                self._rule_open = False
            if self._barrier_manual is not None:
                self._barrier = bool(self._barrier_manual)
            elif self._rule_enabled:
                self._barrier = not self._rule_open
            else:
                self._barrier = False
        self._notify_barrier()
        return self.snapshot()

    # ------------------------------------------------------------------
    # palang otomatis / manual (waktu mengikuti posisi video)
    # ------------------------------------------------------------------
    def _now_s_locked(self):
        return (self._position / self._fps) if self._fps else 0.0

    def set_barrier_manual(self, down):
        """Kontrol manual: down=True -> tutup (HALANG), False -> buka."""
        down = bool(down)
        with self._lock:
            self._barrier_manual = down
            if not down:
                self._barrier_until = 0.0
            self._barrier = down
        self._notify_barrier(force=True)
        return self.snapshot()

    def set_barrier_mode(self, mode):
        """Pilih mode palang rekaman: 'auto' atau 'manual'."""
        mode = str(mode or "").strip().lower()
        if mode not in ("auto", "manual"):
            raise ValueError("mode harus 'auto' atau 'manual'")
        with self._lock:
            if mode == "auto":
                self._barrier_manual = None
                now = self._now_s_locked()
                barrier_now = (not self._rule_open if self._rule_enabled
                               else now < self._barrier_until)
            else:
                cur = bool(self._barrier)
                self._barrier_manual = cur
                barrier_now = cur
            self._barrier = barrier_now
        self._notify_barrier(force=True)
        return self.snapshot()

    def _rule_info_locked(self):
        now = self._now_s_locked()
        end = self._win_start + self._rule_window_s
        return {
            "enabled": bool(self._rule_enabled),
            "window_min": round(self._rule_window_s / 60.0, 2),
            "min_big": int(self._rule_min_big),
            "open": bool(self._rule_open),
            "window_big": int(self._gate_big),
            "window_total": int(self._gate_count),
            "window_start": round(self._win_start, 1),
            "window_end": round(end, 1),
            "remaining_s": max(0.0, round(end - now, 1)),
            "last_eval": self._last_eval,
        }

    def barrier_rule_info(self):
        with self._lock:
            return dict(self._rule_info_locked())

    def set_barrier_rule(self, enabled=None, window_min=None, min_big=None):
        """Atur aturan kuota palang untuk rekaman (waktu video)."""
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
            self._win_start = self._now_s_locked()
            self._last_eval = None
            self._rule_open = False
            if self._rule_enabled:
                self._gate_count = 0
                self._gate_big = 0
            else:
                self._barrier_until = 0.0
            if self._barrier_manual is None and self._rule_enabled:
                self._barrier = not self._rule_open
            info = self._rule_info_locked()
        self._notify_barrier()
        return info

    def _apply_barrier_rule(self, ts):
        """Evaluasi kuota untuk satu frame video. True = palang TERTUTUP."""
        if self._gate_big >= self._rule_min_big:
            self._rule_open = True
        if ts - self._win_start >= self._rule_window_s:
            big_win = self._gate_big
            total_win = self._gate_count
            self._last_eval = {
                "ts": round(ts, 1),
                "big": big_win,
                "total": total_win,
                "opened": big_win >= self._rule_min_big,
            }
            self._rule_open = big_win >= self._rule_min_big
            self._gate_count = 0
            self._gate_big = 0
            self._win_start = ts
        return not self._rule_open

    def _notify_barrier(self, force=False):
        with self._lock:
            closed = bool(self._barrier)
            if not force and closed == self._barrier_sent:
                return
            self._barrier_sent = closed
        fn = self._barrier_sink
        if fn is not None:
            try:
                fn(closed)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # snapshot untuk API / frontend
    # ------------------------------------------------------------------
    def snapshot(self):
        with self._lock:
            total_frames = self._total_frames
            position = self._position
            video = dict(self._video) if self._video else None
            status = self._status
            return {
                "status": status,
                "video": video,
                "position": position,
                "position_s": round(position / self._fps, 2) if self._fps else 0.0,
                "frames": total_frames or None,
                "duration_s": round(total_frames / self._fps, 2)
                if (total_frames and self._fps) else None,
                "progress": round(min(1.0, position / total_frames), 4)
                if total_frames else 0.0,
                "fps": self._fps,
                "proc_fps": round(self._proc_fps, 2),
                "timing": dict(self._timing or {}),
                "stats": {
                    "total": self._total,
                    "active": len(self._tracks),
                    "toward_gate": self._toward_gate,
                    "gate_count": self._gate_count,
                    "gate_big_count": self._gate_big,
                    "gate_small_count": max(0, self._gate_count - self._gate_big),
                    "exited": self._keluar,
                },
                "classes": dict(self._classes),
                "roi": {"points": [list(p) for p in self._roi],
                        "enabled": self._roi_enabled},
                "line": {"points": [list(p) for p in self._line],
                         "enabled": self._line_enabled, "flip": self._line_flip},
                "barrier": bool(self._barrier),
                "barrier_manual": self._barrier_manual,
                "barrier_rule": self._rule_info_locked(),
                "use_bytetrack": self._use_bytetrack,
                "error": self._error,
            }

    # ------------------------------------------------------------------
    # worker
    # ------------------------------------------------------------------
    def _run(self):
        end_status = "paused"
        try:
            with self.engine.perf_session():
                self.engine.reset_perf_tracker()
                while not self._stop.is_set():
                    with self._lock:
                        cap = self._cap
                        pending = self._pending
                        self._pending = None
                    if cap is None:
                        break
                    t0 = time.perf_counter()
                    if pending is not None:
                        frame = pending
                    else:
                        ok, frame = cap.read()
                        if not ok:
                            end_status = "ended"
                            break
                    t_read = time.perf_counter()
                    with self._lock:
                        self._position += 1
                    self._process(frame)
                    t_proc = time.perf_counter()
                    self._publish_frame(frame, force=False)
                    t_pub = time.perf_counter()
                    timing = dict(self._timing or {})
                    timing.update({
                        "read_ms": round((t_read - t0) * 1000.0, 1),
                        "process_ms": round((t_proc - t_read) * 1000.0, 1),
                        "publish_ms": round((t_pub - t_proc) * 1000.0, 1),
                        "loop_ms": round((t_pub - t0) * 1000.0, 1),
                    })
                    self._timing = timing
                    interval = 1.0 / self._fps if self._fps > 1.0 else 0.04
                    dt = time.perf_counter() - t0
                    # Patokan waktu nyata: proses tiap frame selama inferensi
                    # masih lebih cepat dari fps sumber; kalau tertinggal,
                    # lompati frame berikutnya (grab tanpa decode) supaya
                    # durasi putar tetap sama dengan rekaman aslinya.
                    skip = int(dt * self._fps) - 1 if dt > interval else 0
                    if skip > 0:
                        limit = max(1, int(self._fps * 2.0))
                        skipped = 0
                        for _ in range(min(skip, limit)):
                            if self._stop.is_set() or not cap.grab():
                                break
                            skipped += 1
                        if skipped:
                            with self._lock:
                                self._position += skipped
                                if self._total_frames:
                                    self._position = min(
                                        self._total_frames, self._position)
                            timing["skip"] = skipped
                            self._timing = timing
                    elif dt < interval:
                        self._stop.wait(interval - dt)
        except Exception as e:
            end_status = "error"
            with self._lock:
                self._error = str(e)
        finally:
            try:
                self.engine.reset_perf_tracker()
            except Exception:
                pass
            with self._lock:
                if self._error:
                    self._status = "error"
                elif end_status == "ended":
                    self._status = "ended"
                else:
                    self._status = "paused"
                self._thread = None
            cb = self._idle_cb
            if cb is not None:
                try:
                    cb()
                except Exception:
                    pass

    def _process(self, frame):
        h, w = frame.shape[:2]
        imgsz = int(self._settings.get("imgsz") or 640)
        conf = float(self._settings.get("conf") or 0.14)
        iou = float(self._settings.get("iou") or 0.45)
        t_inf = time.perf_counter()
        dets, ids = self.engine.perf_track(frame, imgsz=imgsz, conf=conf, iou=iou)
        timing = dict(self._timing or {})
        timing["infer_ms"] = round((time.perf_counter() - t_inf) * 1000.0, 1)
        self._timing = timing

        # filter ROI: titik kontak jalan (dasar box) harus di dalam poligon
        with self._lock:
            roi = [tuple(p) for p in self._roi]
            roi_on = self._roi_enabled
        if roi_on and len(roi) >= 3 and dets:
            fd, fi = [], []
            for d, tid in zip(dets, ids):
                cx = ((d["x1"] + d["x2"]) / 2.0) / max(1, w)
                cy = d["y2"] / max(1, h)
                if self._in_poly(roi, cx, cy):
                    fd.append(d)
                    fi.append(tid)
            dets, ids = fd, fi

        use_ids = any(t is not None for t in ids)
        if use_ids:
            self._update_tracks_bt(dets, ids)
        else:
            self._update_tracks_centroid(dets)
        self._use_bytetrack = use_ids

        self._count_crossings(w, h)
        self._toward_gate = self._compute_toward_gate(w, h)

        # Palang otomatis: aturan kuota (default) atau logika kendaraan besar.
        with self._lock:
            ts = self._now_s_locked()
            if self._rule_enabled:
                barrier_now = self._apply_barrier_rule(ts)
            else:
                barrier_now = ts < self._barrier_until
                if any(d.get("cls") in BIG_VEHICLES for d in dets):
                    self._barrier_until = ts + _BARRIER_HOLD_S
                    barrier_now = True
            if self._barrier_manual is not None:
                barrier_now = self._barrier_manual
            self._barrier = barrier_now
        self._notify_barrier()

        classes = {}
        norm = []
        for k, d in enumerate(dets):
            lbl = d.get("cls", "?")
            classes[lbl] = classes.get(lbl, 0) + 1
            norm.append({
                "x1": round(d["x1"] / max(1, w), 4),
                "y1": round(d["y1"] / max(1, h), 4),
                "x2": round(d["x2"] / max(1, w), 4),
                "y2": round(d["y2"] / max(1, h), 4),
                "cls": lbl,
                "conf": round(float(d.get("conf", 0.0)), 3),
                "id": ids[k] if k < len(ids) else None,
            })
        now = time.time()
        self._frame_stamps.append(now)
        if len(self._frame_stamps) > 12:
            del self._frame_stamps[:-12]
        stamps = self._frame_stamps
        if len(stamps) >= 2 and stamps[-1] > stamps[0]:
            self._proc_fps = (len(stamps) - 1) / (stamps[-1] - stamps[0])
        with self._lock:
            self._classes = classes
            self._dets = norm

    # -- tracking -------------------------------------------------------
    def _update_tracks_bt(self, dets, ids):
        seen = set()
        with self._lock:
            for d, tid in zip(dets, ids):
                if tid is None:
                    continue
                seen.add(tid)
                label = d.get("cls", "?")
                cx, cy = (d["x1"] + d["x2"]) / 2.0, (d["y1"] + d["y2"]) / 2.0
                tr = self._by_id.get(tid)
                if tr is None:
                    tr = _Track(tid, label, cx, cy,
                                [d["x1"], d["y1"], d["x2"], d["y2"]])
                    self._by_id[tid] = tr
                    self._total += 1
                else:
                    tr.prev_cx, tr.prev_cy = tr.cx, tr.cy
                    tr.cx, tr.cy = cx, cy
                    tr.box = [d["x1"], d["y1"], d["x2"], d["y2"]]
                    tr.label = label
                    tr.miss = 0
                    tr.hits += 1
            for tid, tr in list(self._by_id.items()):
                if tid in seen:
                    continue
                tr.miss += 1
                if tr.miss > _MAX_MISS:
                    self._keluar += 1
                    del self._by_id[tid]
            self._tracks = list(self._by_id.values())

    def _update_tracks_centroid(self, dets):
        centroids = [((d["x1"] + d["x2"]) / 2.0, (d["y1"] + d["y2"]) / 2.0)
                     for d in dets]
        used = [False] * len(dets)
        with self._lock:
            updated = []
            for tr in self._tracks:
                best_i, best_d = -1, _MATCH_DIST
                for i, (cx, cy) in enumerate(centroids):
                    if used[i]:
                        continue
                    dist = math.hypot(tr.cx - cx, tr.cy - cy)
                    if dist < best_d:
                        best_d, best_i = dist, i
                if best_i >= 0:
                    used[best_i] = True
                    tr.prev_cx, tr.prev_cy = tr.cx, tr.cy
                    tr.cx, tr.cy = centroids[best_i]
                    tr.box = [dets[best_i]["x1"], dets[best_i]["y1"],
                              dets[best_i]["x2"], dets[best_i]["y2"]]
                    tr.label = dets[best_i].get("cls", "?")
                    tr.miss = 0
                    tr.hits += 1
                    updated.append(tr)
                else:
                    tr.miss += 1
                    if tr.miss <= _MAX_MISS:
                        updated.append(tr)
                    else:
                        self._keluar += 1
            for i, (cx, cy) in enumerate(centroids):
                if used[i]:
                    continue
                d = dets[i]
                tid = self._next_tid
                self._next_tid += 1
                tr = _Track(tid, d.get("cls", "?"), cx, cy,
                            [d["x1"], d["y1"], d["x2"], d["y2"]])
                updated.append(tr)
                self._total += 1
            self._tracks = updated

    # -- hitung ---------------------------------------------------------
    def _count_crossings(self, w, h):
        with self._lock:
            line = [tuple(p) for p in self._line]
            flip = self._line_flip
            enabled = self._line_enabled
            dirty = self._line_dirty
            self._line_dirty = False
        if not enabled or len(line) != 2:
            return
        (ax, ay), (bx, by) = line
        mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
        s = (bx - ax) * (my + 0.1 - ay) - (by - ay) * (mx - ax)
        gate = 1 if s > 0 else -1
        if flip:
            gate = -gate
        if dirty:
            for tr in self._tracks:
                tr.side = None
        for tr in self._tracks:
            if tr.box is None:
                continue
            x = ((tr.box[0] + tr.box[2]) / 2.0) / max(1, w)
            y = tr.box[3] / max(1, h)
            side = 1 if (bx - ax) * (y - ay) - (by - ay) * (x - ax) > 0 else -1
            if tr.side is None:
                tr.side = side
                continue
            if not tr.counted and tr.side != gate and side == gate:
                tr.counted = True
                self._gate_count += 1
                if tr.label in BIG_VEHICLES:
                    self._gate_big += 1
            tr.side = side

    def _compute_toward_gate(self, w, h):
        with self._lock:
            line = [tuple(p) for p in self._line]
            flip = self._line_flip
            tracks = list(self._tracks)
        if len(line) != 2:
            return 0
        (ax, ay), (bx, by) = line
        mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
        s = (bx - ax) * (my + 0.1 - ay) - (by - ay) * (mx - ax)
        gate = 1 if s > 0 else -1
        if flip:
            gate = -gate
        nx = -(by * h - ay * h)
        ny = (bx * w - ax * w)
        nlen = math.hypot(nx, ny) or 1.0
        count = 0
        for tr in tracks:
            ds = (nx * (tr.cx - tr.prev_cx) + ny * (tr.cy - tr.prev_cy)) / nlen
            if gate * ds >= 2.0:
                count += 1
        return count

    @staticmethod
    def _in_poly(poly, x, y):
        inside = False
        j = len(poly) - 1
        for i in range(len(poly)):
            xi, yi = poly[i]
            xj, yj = poly[j]
            if (yi > y) != (yj > y):
                xt = (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi
                if x < xt:
                    inside = not inside
            j = i
        return inside

    # -- render ---------------------------------------------------------
    def _snap(self):
        with self._lock:
            stats = {
                "total": self._total,
                "active": len(self._tracks),
                "gate_count": self._gate_count,
                "gate_big_count": self._gate_big,
            }
            snap = {
                "roi": {"points": [list(p) for p in self._roi],
                        "enabled": self._roi_enabled},
                "line": {"points": [list(p) for p in self._line],
                         "enabled": self._line_enabled, "flip": self._line_flip},
                "detections": [dict(d) for d in self._dets],
                "classes": dict(self._classes),
                "fps": round(self._proc_fps, 1),
                "proc_fps": round(self._proc_fps, 1),
                "total": stats["total"],
                "active": stats["active"],
                "gate_count": stats["gate_count"],
                "gate_big_count": stats["gate_big_count"],
                "use_bytetrack": self._use_bytetrack,
                "error": self._error,
            }
            snap.update(self._hud or {})
            pos = self._position
            total = self._total_frames
            dur = (total / self._fps) if (total and self._fps) else 0
            pos_s = (pos / self._fps) if self._fps else 0
            snap["hud_extra"] = [
                "REKAMAN " + _fmt_clock(pos_s) + " / " + _fmt_clock(dur)
                + ("  " + str((self._video or {}).get("name") or ""))[:64],
            ]
            return snap

    def _publish_still(self, frame):
        if self._publish is None or frame is None:
            return
        try:
            snap = self._snap()
            snap["detections"] = []
            img = _fit_width(frame, 960)
            out = annotate(img, snap, hud=True)
            ok, buf = cv2.imencode(".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), 74])
            if ok:
                self._publish((self._video or {}).get("id"), buf.tobytes())
        except Exception:
            pass

    def _publish_frame(self, frame, force=False):
        if self._publish is None or frame is None:
            return
        now = time.time()
        if not force and now - self._last_jpeg_at < 0.075:
            return
        self._last_jpeg_at = now
        try:
            snap = self._snap()
            img = _fit_width(frame, 960)
            out = annotate(img, snap, hud=True)
            ok, buf = cv2.imencode(".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
            if ok:
                self._publish((self._video or {}).get("id"), buf.tobytes())
        except Exception:
            pass


def _fmt_clock(seconds):
    try:
        seconds = max(0, int(round(float(seconds))))
    except Exception:
        seconds = 0
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _fit_width(frame, max_w):
    try:
        h, w = frame.shape[:2]
        if max_w and w > max_w:
            scale = max_w / float(w)
            return cv2.resize(frame, (max_w, max(2, int(round(h * scale)))),
                              interpolation=cv2.INTER_AREA)
    except Exception:
        pass
    return frame
