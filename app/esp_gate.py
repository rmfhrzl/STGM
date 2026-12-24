"""Klien HTTP untuk palang otomatis ESP32.

Sketch ESP32 menyediakan endpoint:
    GET /open    -> naikkan palang
    GET /close   -> turunkan palang (dengan jeda aman + sensor ultrasonik)
    GET /status  -> status singkat (opsional, firmware baru)

IP perangkat diatur dari dashboard (disimpan di data/esp.json), bukan di kode.
Perintah dikirim di thread terpisah supaya loop AI tidak pernah menunggu
jaringan, dan hanya dikirim saat status palang berubah.
"""

import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")


def normalize_target(raw):
    """Ubah input pengguna menjadi 'host' atau 'host:port'.

    Menerima '192.168.1.50', '192.168.1.50:80', atau 'http://192.168.1.50/'.
    Mengembalikan string kosong jika input kosong.
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    try:
        p = urllib.parse.urlsplit(s)
        port = p.port
    except ValueError:
        raise ValueError("Format IP/alamat tidak valid")
    if p.scheme not in ("http", "https"):
        raise ValueError("Hanya alamat http/https yang didukung")
    host = (p.hostname or "").strip()
    if not host:
        raise ValueError("IP/alamat ESP belum diisi")
    if not _HOST_RE.match(host):
        raise ValueError("IP/alamat ESP tidak valid")
    if port is None:
        port = 80
    if not (0 < port < 65536):
        raise ValueError("Port ESP tidak valid")
    return host if port == 80 else "%s:%d" % (host, port)


def _err_text(exc):
    """Pesan error ringkas untuk ditampilkan di dashboard."""
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError):
            return "timeout"
        if isinstance(reason, ConnectionRefusedError):
            return "koneksi ditolak"
        if isinstance(reason, OSError):
            if getattr(reason, "winerror", None) in (10061, 1225):
                return "koneksi ditolak"
            if getattr(reason, "winerror", None) in (10065, 10051):
                return "jaringan tidak terjangkau"
        return str(reason or exc)
    if isinstance(exc, TimeoutError):
        return "timeout"
    text = str(exc) or exc.__class__.__name__
    return text[:120]


class EspGate:
    """Kontrol palang ESP32: simpan IP, kirim perintah, pantau koneksi."""

    CMD_TIMEOUT = 3.0
    POLL_INTERVAL = 6.0
    DEDUPE_WINDOW = 1.5

    def __init__(self, config_path):
        self._path = config_path
        self._lock = threading.Lock()
        self._ip = ""
        self._enabled = False
        self._reachable = None
        self._state = ""
        self._last_error = ""
        self._last_ok_at = 0.0
        self._last_cmd = ""
        self._last_cmd_ok = None
        self._last_cmd_at = 0.0
        self._cmd_q = queue.Queue(maxsize=32)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._load()
        for target, name in ((self._cmd_loop, "esp-cmd"), (self._poll_loop, "esp-poll")):
            threading.Thread(target=target, name=name, daemon=True).start()

    # ------------------------------------------------------------------
    # konfigurasi
    # ------------------------------------------------------------------
    def _load(self):
        cfg = {}
        try:
            if os.path.exists(self._path):
                with open(self._path, "r", encoding="utf-8") as f:
                    cfg = json.load(f) or {}
        except Exception:
            cfg = {}
        try:
            self._ip = normalize_target(cfg.get("ip", ""))
        except ValueError:
            self._ip = ""
        self._enabled = bool(cfg.get("enabled", False))

    def _save(self):
        data = {"ip": self._ip, "enabled": self._enabled}
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._path)
        except Exception as e:
            with self._lock:
                self._last_error = "Gagal menyimpan konfigurasi: %s" % _err_text(e)

    def configure(self, ip, enabled):
        """Simpan IP + status aktif. Melempar ValueError jika IP tidak valid."""
        target = normalize_target(ip)
        enabled = bool(enabled)
        if enabled and not target:
            raise ValueError("Isi IP ESP32 terlebih dahulu")
        with self._lock:
            self._ip = target
            self._enabled = enabled
            self._reachable = None
            self._state = ""
            self._last_error = "" if (target and enabled) else (
                "IP ESP belum diisi" if not target else ""
            )
        self._save()
        self._wake.set()
        return self.info()

    def info(self):
        with self._lock:
            active = bool(self._ip and self._enabled)
            return {
                "ip": self._ip,
                "enabled": self._enabled,
                "active": active,
                "reachable": self._reachable if active else None,
                "state": self._state if active else "",
                "last_error": self._last_error,
                "last_ok_at": round(self._last_ok_at, 3) if self._last_ok_at else 0,
                "last_cmd": self._last_cmd,
                "last_cmd_ok": self._last_cmd_ok,
                "last_cmd_at": round(self._last_cmd_at, 3) if self._last_cmd_at else 0,
            }

    # ------------------------------------------------------------------
    # perintah
    # ------------------------------------------------------------------
    def request(self, cmd):
        """Antre perintah 'open'/'close'. Return False jika ESP tidak aktif."""
        cmd = str(cmd or "").strip().lower()
        if cmd not in ("open", "close"):
            raise ValueError("Perintah harus 'open' atau 'close'")
        now = time.time()
        with self._lock:
            if not self._ip or not self._enabled:
                self._last_error = "IP ESP belum diisi" if not self._ip else "Kontrol ESP nonaktif"
                return False
            if cmd == self._last_cmd and (now - self._last_cmd_at) < self.DEDUPE_WINDOW:
                return True  # baru saja dikirim, jangan dobel
            self._last_cmd = cmd
            self._last_cmd_at = now
            self._last_cmd_ok = None
        self._enqueue(cmd)
        return True

    def _enqueue(self, cmd):
        try:
            self._cmd_q.put_nowait(cmd)
        except queue.Full:
            # antrean penuh: buang yang paling lama, simpan perintah terbaru
            try:
                self._cmd_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._cmd_q.put_nowait(cmd)
            except queue.Full:
                pass

    # ------------------------------------------------------------------
    # uji koneksi (dipanggil dari endpoint /api/esp/test)
    # ------------------------------------------------------------------
    def test(self, ip=None):
        target = ""
        try:
            target = normalize_target(ip) if str(ip or "").strip() else ""
        except ValueError as e:
            res = self.info()
            res.update({"reachable": False, "last_error": str(e), "tested_ip": str(ip or "")})
            return res
        if not target:
            with self._lock:
                target = self._ip
        if not target:
            res = self.info()
            res.update({"reachable": False, "last_error": "IP ESP belum diisi", "tested_ip": ""})
            return res
        ok, err, body = self._http(target, "/status", timeout=3.5, accept_http_error=True)
        now = time.time()
        with self._lock:
            if target == self._ip:
                self._reachable = ok
                if ok:
                    self._last_ok_at = now
                    self._state = body[:60]
                    self._last_error = ""
                else:
                    self._last_error = err
        res = self.info()
        res.update({
            "tested_ip": target,
            "reachable": ok,
            "last_error": "" if ok else err,
        })
        if ok and body:
            res["state"] = body[:60]
        return res

    # ------------------------------------------------------------------
    # worker
    # ------------------------------------------------------------------
    def _cmd_loop(self):
        while not self._stop.is_set():
            try:
                cmd = self._cmd_q.get(timeout=0.5)
            except queue.Empty:
                continue
            # hanya keadaan akhir yang penting: buang perintah yang sudah usang
            while True:
                try:
                    cmd = self._cmd_q.get_nowait()
                except queue.Empty:
                    break
            with self._lock:
                ip, enabled = self._ip, self._enabled
            if not ip or not enabled:
                with self._lock:
                    self._last_cmd_ok = False
                    self._last_error = "Kontrol ESP nonaktif"
                continue
            ok, err, _body = self._http(ip, "/" + cmd, timeout=self.CMD_TIMEOUT)
            with self._lock:
                self._last_cmd_ok = ok
                self._last_cmd_at = time.time()
                if ok:
                    self._reachable = True
                    self._last_ok_at = time.time()
                    self._last_error = ""
                else:
                    self._reachable = False
                    self._last_error = err

    def _poll_loop(self):
        while not self._stop.is_set():
            self._wake.wait(timeout=self.POLL_INTERVAL)
            self._wake.clear()
            if self._stop.is_set():
                break
            with self._lock:
                ip, enabled = self._ip, self._enabled
            if not ip or not enabled:
                continue
            ok, err, body = self._http(ip, "/status", timeout=2.5, accept_http_error=True)
            with self._lock:
                if ip != self._ip or not self._enabled:
                    continue
                self._reachable = ok
                if ok:
                    self._last_ok_at = time.time()
                    self._state = body[:60]
                    self._last_error = ""
                else:
                    self._last_error = err

    def _http(self, ip, path, timeout, accept_http_error=False):
        url = "http://%s%s" % (ip, path)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "STGM-Dashboard/1.0", "Connection": "close"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read(96).decode("utf-8", "ignore").strip()
                return True, "", body
        except urllib.error.HTTPError as e:
            # Perangkat menjawab, hanya endpoint tidak ada (firmware lama).
            if accept_http_error:
                return True, "", ""
            return False, "HTTP %s" % e.code, ""
        except Exception as e:
            return False, _err_text(e), ""

    def stop(self):
        self._stop.set()
        self._wake.set()
