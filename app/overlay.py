"""Renderer overlay bersama (dipakai dashboard & script/run_ai.py).

Satu tempat untuk menggambar ROI, garis hitung, bbox + label, dan HUD supaya
tampilan dashboard (stream MJPEG) dan runner standalone identik.
"""
from __future__ import annotations

import os

import cv2
import numpy as np

try:  # Pillow dipakai untuk HUD ber-outline rapi (opsional)
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # pragma: no cover
    Image = None

COLORS = {
    "mobil": (60, 200, 60),
    "bus": (0, 170, 255),
    "truk": (40, 40, 240),
    "motor": (220, 80, 220),
    "van": (200, 160, 0),
    "pickup": (0, 200, 200),
    "?": (200, 200, 200),
}

# ---------------------------------------------------------------------------
# HUD teks: putih dengan garis luar hitam yang benar-benar sepusat.
#
# cv2.putText dua kali (hitam tebal 3 + putih tebal 1) membuat huruf putih
# tipis "tenggelam" di goresan hitam, jadi tampak dobel/tidak sejajar. Di sini
# teks dirender sekali memakai stroke FreeType (PIL), digambar 2x lalu
# diperkecil -> tepi putih/hitam rapi dan simetris.
# ---------------------------------------------------------------------------
_HUD_FONTS = (
    "C:/Windows/Fonts/segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)
_HUD_FONT_PATH = next((p for p in _HUD_FONTS if os.path.exists(p)), None)
_HUD_FONT_CACHE = {}
_HUD_LINE_CACHE = {}


def _hud_font(px):
    f = _HUD_FONT_CACHE.get(px)
    if f is None:
        if _HUD_FONT_PATH:
            f = ImageFont.truetype(_HUD_FONT_PATH, px)
        else:
            f = ImageFont.load_default()
        _HUD_FONT_CACHE[px] = f
    return f


def _fit_text(text, font, max_w):
    """Potong teks dengan elipsis bila lebih lebar dari `max_w`."""
    text = str(text)
    if font.getlength(text) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand = text[:mid].rstrip() + "..."
        if font.getlength(cand) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "..."


def _hud_line_img(text, size):
    """Render satu baris HUD (RGBA) dengan outline hitam simetris; di-cache.

    Cache penting: sebagian besar baris HUD (total, GPU, kelas) tidak berubah
    tiap frame, jadi rasterisasi FreeType hanya terjadi sekali per teks.
    """
    key = (text, size)
    arr = _HUD_LINE_CACHE.get(key)
    if arr is not None:
        return arr
    font = _hud_font(size)
    stroke = max(2, int(round(size * 0.16)))
    ascent, descent = font.getmetrics()
    tw = int(font.getlength(text)) + 2 * stroke + 2
    th = ascent + descent + 2 * stroke + 2
    layer = Image.new("RGBA", (max(1, tw), max(1, th)), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text(
        (stroke + 1, stroke), text, font=font,
        fill=(255, 255, 255, 255),
        stroke_width=stroke, stroke_fill=(0, 0, 0, 255),
    )
    arr = np.asarray(layer)
    if len(_HUD_LINE_CACHE) > 300:  # jaga memori; isi ulang bila penuh
        _HUD_LINE_CACHE.clear()
    _HUD_LINE_CACHE[key] = arr
    return arr


def _blend_rgba(dst_bgr, arr, x, y):
    """Alpha-blend tile RGBA ke frame BGR pada posisi (x, y)."""
    dh, dw = dst_bgr.shape[:2]
    ah, aw = arr.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(dw, x + aw), min(dh, y + ah)
    if x1 <= x0 or y1 <= y0:
        return
    sub = arr[y0 - y:y1 - y, x0 - x:x1 - x]
    a = sub[:, :, 3:4].astype(np.float32) * (1.0 / 255.0)
    rgb = sub[:, :, 2::-1].astype(np.float32)  # RGBA -> BGR
    roi = dst_bgr[y0:y1, x0:x1].astype(np.float32)
    dst_bgr[y0:y1, x0:x1] = (rgb * a + roi * (1.0 - a)).astype(np.uint8)


def _draw_hud(img, lines, x=8, y_top=26):
    """Gambar blok teks HUD (putih + outline hitam simetris) di `img` (BGR)."""
    if not lines:
        return
    h, w = img.shape[:2]
    if Image is None:  # fallback tanpa Pillow
        y = y_top + 11
        for t in lines:
            cv2.putText(img, t, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                        (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(img, t, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                        (255, 255, 255), 1, cv2.LINE_AA)
            y += 17
        return

    size = max(10, min(18, int(round(h * 0.036))))
    max_w = max(40, w - 2 * x - size)
    font = _hud_font(size)
    line_h = int(round(size * 1.42))
    y = y_top
    for t in lines:
        text = _fit_text(t, font, max_w)
        _blend_rgba(img, _hud_line_img(text, size), x, y)
        y += line_h


def annotate(frame, snap, scale=1.0, hud=True):
    """Gambar overlay deteksi + HUD ke salinan `frame` (BGR).

    `snap` = hasil AIEngine.status(): berisi detections ternormalisasi 0..1,
    roi, line, statistik gate, mode/model, dll.
    """
    snap = snap or {}
    img = frame.copy()
    h, w = img.shape[:2]

    roi = snap.get("roi") or {}
    if roi.get("enabled") and len(roi.get("points") or []) >= 3:
        pts = [(int(x * w), int(y * h)) for x, y in roi["points"]]
        cv2.polylines(img, [np.array(pts, dtype="int32")], True, (255, 200, 0), 2)

    line = snap.get("line") or {}
    if line.get("enabled") and len(line.get("points") or []) == 2:
        (x1, y1), (x2, y2) = line["points"]
        cv2.line(img, (int(x1 * w), int(y1 * h)), (int(x2 * w), int(y2 * h)), (0, 220, 255), 2)

    for d in snap.get("detections") or []:
        x1 = int(float(d.get("x1", 0)) * w)
        y1 = int(float(d.get("y1", 0)) * h)
        x2 = int(float(d.get("x2", 0)) * w)
        y2 = int(float(d.get("y2", 0)) * h)
        cls = d.get("cls", "?")
        color = COLORS.get(cls, COLORS["?"])
        cv2.rectangle(img, (x1, y1), (x2, y2), color, 2)
        tid = d.get("id")
        tag = f"{cls}" + (f" #{tid}" if tid is not None else "") + f" {float(d.get('conf', 0)):.2f}"
        (tw, th), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
        cv2.rectangle(img, (x1, max(0, y1 - th - 6)), (x1 + tw + 6, y1), color, -1)
        cv2.putText(img, tag, (x1 + 3, max(10, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX,
                    0.45, (20, 20, 20), 1, cv2.LINE_AA)

    if hud:
        mode = str(snap.get("mode") or "single")
        if mode == "auto":
            mode_txt = f"AUTO {snap.get('auto_regime') or '?'} | {snap.get('auto_model_label') or ''}"
        else:
            mode_txt = f"MODEL {snap.get('model_rel') or snap.get('model_path') or ''}"
        hud_lines = [
            f"fps {snap.get('fps')}  proc {snap.get('proc_fps')}  |  {mode_txt}",
            f"total {snap.get('total', 0)}  aktif {snap.get('active', 0)}  "
            f"gate {snap.get('gate_count', 0)} (besar {snap.get('gate_big_count', 0)})",
            f"{snap.get('gpu_name') or 'CPU'}  device={snap.get('model_device') or snap.get('device')}  "
            f"track={'ByteTrack' if snap.get('use_bytetrack') else 'centroid'}",
        ]
        classes = snap.get("classes") or {}
        if classes:
            hud_lines.append("kelas: " + ", ".join(f"{k}={v}" for k, v in classes.items()))
        if snap.get("error"):
            hud_lines.append(f"error: {snap['error']}")
        if snap.get("upstream"):
            hud_lines.append(f"upstream: {str(snap['upstream'])[:70]}")
        for extra in (snap.get("hud_extra") or []):
            hud_lines.append(str(extra))

        # Mulai di bawah OSD bawaan CCTV (nama kamera + jam di pojok kiri atas)
        # supaya kedua teks tidak saling menimpa.
        _draw_hud(img, hud_lines, x=8, y_top=int(round(h * 0.055)) + 6)

    if abs(scale - 1.0) > 1e-3:
        img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_LINEAR)
    return img
