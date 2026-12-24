"""Ambil snapshot dari kandidat kamera gerbang tol di host yang live."""
import os
import re
import cv2
import requests

# cari id global dari registry server (pakai api langsung)
BASE = "http://127.0.0.1:8000"


def get_registry():
    r = requests.get(f"{BASE}/api/cameras", timeout=15)
    return r.json()["cameras"]


REGEX = re.compile(r"\b(gate|gerbang|\bgt\b|gt\.|entrance)\b", re.IGNORECASE)
LIVE_HOSTS = ["camera.jtd.co.id", "pub2.hk-opt.com", "cctv.kkdm.co.id",
              "cctv.citramarga.com", "www.tjt-info.co.id"]

cams = get_registry()
cand = []
for c in cams:
    host = c["stream"].split("/")[2]
    if REGEX.search(c["label"]) and any(h in host for h in LIVE_HOSTS):
        cand.append(c)

print(f"{len(cand)} kandidat gate di host live")

# pilih sampel representatif (beragam host & ruas), max 12
seen_host = set()
samples = []
for c in cand:
    host = c["stream"].split("/")[2]
    if host not in seen_host or len(samples) < 12:
        samples.append(c)
        seen_host.add(host)
    if len(samples) >= 12:
        break

os.makedirs("data/snapshots", exist_ok=True)
for c in samples:
    gid = c["id"]
    label = c["label"].replace(" ", "_")[:30]
    fname = f"gate_{gid}_{label}.jpg"
    m3u8 = f"{BASE}/proxy/hls/{gid}.m3u8"
    cap = cv2.VideoCapture(m3u8)
    if not cap.isOpened():
        print(f"[{gid}] gagal buka {c['label']}")
        continue
    best, best_score, n = None, -1, 0
    while n < 40:
        ok, frame = cap.read()
        if not ok:
            break
        n += 1
        score = cv2.Laplacian(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()
        if score > best_score:
            best_score, best = score, frame
    if best is None:
        print(f"[{gid}] tidak ada frame {c['label']}")
        cap.release()
        continue
    path = os.path.join("data/snapshots", fname)
    cv2.imwrite(path, best)
    print(f"[{gid}] {c['label']} :: {c['stream'].split('/')[2]} -> {path} (sharp {best_score:.0f})")
    cap.release()