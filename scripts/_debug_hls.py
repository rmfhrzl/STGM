"""Debug: uji decode HLS -> berapa frame per segmen."""
import json
import os
import tempfile
import time
import cv2
import requests

data = json.load(open("data/cameras.json", encoding="utf-8"))
cam = None
for r in data["ruas"]:
    for c in r["cameras"]:
        if c["label"] == "GERBANG TOL CAKUNG":
            cam = c
            break
print("cam:", cam)

h = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36",
    "Referer": "https://binamarga.pu.go.id/",
    "Origin": "https://binamarga.pu.go.id",
}

# fetch playlist
r = requests.get(cam["stream"], headers=h, timeout=20)
print("playlist status:", r.status_code)
body = r.text
segs = [l.strip() for l in body.splitlines() if l.strip() and not l.startswith("#")]
print("playlist segments count:", len(segs))
for s in segs:
    print("   ", s)

base = cam["stream"].rsplit("/", 1)[0]

for i, s in enumerate(segs[-3:]):
    url = f"{base}/{s}"
    t0 = time.time()
    sr = requests.get(url, headers=h, timeout=20)
    dt = time.time() - t0
    with tempfile.NamedTemporaryFile(suffix=".ts", delete=False) as f:
        f.write(sr.content)
        tmp = f.name
    cap = cv2.VideoCapture(tmp)
    opened = cap.isOpened()
    frames = 0
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        frames += 1
        if frames > 10:
            break
    cap.release()
    os.unlink(tmp)
    print(f"seg {i}: bytes={len(sr.content)} fetch={dt:.2f}s cv2_open={opened} frames={frames}")