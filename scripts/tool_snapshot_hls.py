"""Ambil snapshot HLS secara manual resolusi: m3u8 -> segmen TS -> cv2."""
import os
import tempfile
import cv2
import requests

BASE = "http://127.0.0.1:8000"


def get_segment_bytes(gid):
    """Ambil segmen TS terbaru dari kamera via proxy."""
    m3u8 = requests.get(f"{BASE}/proxy/hls/{gid}.m3u8", timeout=15)
    if m3u8.status_code != 200:
        return None, f"m3u8 {m3u8.status_code}"
    lines = [l.strip() for l in m3u8.text.splitlines() if l.strip() and not l.startswith("#")]
    if not lines:
        return None, "m3u8 kosong"
    seg_url = lines[-1]  # segmen terbaru (di-rewrite ke proxy)
    r = requests.get(f"{BASE}{seg_url}", timeout=20)
    if r.status_code != 200:
        return None, f"segmen {r.status_code}"
    if not r.content:
        return None, "segmen kosong"
    return r.content, None


def snapshot_from_segment(gid, tries=5):
    for i in range(tries):
        content, err = get_segment_bytes(gid)
        if content is None:
            return None, err
        with tempfile.NamedTemporaryFile(suffix=".ts", delete=False) as f:
            f.write(content)
            tmp = f.name
        try:
            cap = cv2.VideoCapture(tmp)
            if not cap.isOpened():
                os.unlink(tmp)
                return None, "cv2 gagal buka TS"
            best, best_score, n = None, -1, 0
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                n += 1
                score = cv2.Laplacian(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()
                if score > best_score:
                    best_score, best = score, frame
            cap.release()
            os.unlink(tmp)
            if best is not None:
                return best, None
            return None, "tidak ada frame di segmen"
        except Exception as e:
            os.unlink(tmp)
            return None, str(e)
    return None, "max tries"


def grab(cam_id, filename, label=""):
    os.makedirs("data/snapshots", exist_ok=True)
    frame, err = snapshot_from_segment(cam_id)
    if frame is None:
        print(f"[{cam_id}] {label}: GAGAL - {err}")
        return False
    path = os.path.join("data/snapshots", filename)
    cv2.imwrite(path, frame)
    print(f"[{cam_id}] {label}: OK -> {path}")
    return True


if __name__ == "__main__":
    targets = [
        (0, "jtd_cakung.jpg", "GERBANG TOL CAKUNG"),
        (1, "jtd_pulo.jpg", "GT Pulo Gebang (coba)"),
    ]
    import sys
    ids = [int(x) for x in sys.argv[1:]] if len(sys.argv) > 1 else [0]
    for gid in ids:
        try:
            r = requests.get(f"{BASE}/api/cameras/{gid}", timeout=10)
            cam = r.json()
            grab(gid, f"cam_{gid}.jpg", cam["label"])
        except Exception as e:
            print(gid, "ERR", e)