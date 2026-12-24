"""Ambil snapshot frame dari stream HLS CCTV via proxy backend."""
import sys
import os
import cv2
import requests

BASE = "http://127.0.0.1:8000"
OUT = "data/snapshots"


def grab_snapshot(cam_id: int, filename: str, tries: int = 6) -> bool:
    """Rekam beberapa detik dari stream, simpan frame terbaik (paling tajam)."""
    os.makedirs(OUT, exist_ok=True)
    m3u8 = f"{BASE}/proxy/hls/{cam_id}.m3u8"
    cap = cv2.VideoCapture(m3u8)
    if not cap.isOpened():
        print(f"  cam {cam_id}: gagal membuka stream")
        return False

    best = None
    best_score = -1
    n = 0
    while n < tries * 10:
        ok, frame = cap.read()
        if not ok:
            break
        n += 1
        # laplacian score = ketajaman (sharpeness), frame blur biasanya score rendah
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        score = cv2.Laplacian(gray, cv2.CV_64F).var()
        if score > best_score:
            best_score = score
            best = frame
        if n % 10 == 0:
            print(f"  cam {cam_id}: diambil {n} frame, best sharpness={best_score:.0f}")

    if best is None:
        print(f"  cam {cam_id}: tidak ada frame")
        cap.release()
        return False

    path = os.path.join(OUT, filename)
    cv2.imwrite(path, best)
    print(f"  cam {cam_id}: snapshot -> {path} (shape {best.shape}, sharp {best_score:.0f})")
    cap.release()
    return True


if __name__ == "__main__":
    targets = [(1138, "smg_solo_a_km430.jpg"), (1139, "smg_solo_b_km437.jpg"), (1140, "smg_solo_c_km486.jpg")]
    for cid, fname in targets:
        print(f"Ambil kamera {cid} ...")
        grab_snapshot(cid, fname)