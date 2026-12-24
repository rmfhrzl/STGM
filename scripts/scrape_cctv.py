"""Scrape daftar kamera CCTV jalan tol dari website Bina Marga."""
import json
import re
import sys
import time
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin

BASE = "https://binamarga.pu.go.id"
LIST_PAGE = f"{BASE}/contents/cctv_tol"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": LIST_PAGE,
}


def get_ruas_list():
    """Ambil daftar ruas tol dari halaman utama."""
    r = requests.get(LIST_PAGE, headers=HEADERS, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    ruas = []
    for box in soup.select("div.bpjn-box a[href*='id_ruas=']"):
        href = box.get("href", "")
        # nama ruas ada di h1 dalam box yang sama
        container = box.find_parent("div", class_="bpjn-box")
        name = ""
        if container:
            h1 = container.find("h1")
            if h1:
                name = h1.get_text(" ", strip=True)
        if href and name:
            ruas.append({"name": name, "url": urljoin(BASE, href)})
    # dedupe by url
    seen = set()
    out = []
    for x in ruas:
        if x["url"] not in seen:
            seen.add(x["url"])
            out.append(x)
    return out


def get_with_retry(url, retries=4, timeout=40):
    for i in range(retries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r
        except requests.exceptions.RequestException as e:
            print(f"     retry {i+1}/{retries}: {type(e).__name__}")
            time.sleep(2 * (i + 1))
    return None


def get_cameras(ruas_url, ruas_name):
    """Ambil daftar kamera (m3u8 + label) dari halaman satu ruas."""
    r = get_with_retry(ruas_url)
    if r is None:
        print(f"  [skip] failed for {ruas_name}")
        return []
    if r.status_code != 200:
        print(f"  [skip] HTTP {r.status_code} for {ruas_name}")
        return []
    soup = BeautifulSoup(r.text, "html.parser")
    cams = []
    # setiap video card berisi <source src="...m3u8"> dan <h5> label
    for video in soup.select("video"):
        src = video.find("source")
        if not src or not src.get("src"):
            continue
        m3u8 = src["src"].strip()
        if ".m3u8" not in m3u8:
            m3u8 = m3u8 + ".m3u8"
        label = ""
        # cari h5 terdekat dalam card
        card = video.find_parent("div", class_="card-cctv") or video.find_parent("div", class_="post-grid")
        if card:
            h5 = card.find("h5")
            if h5:
                label = h5.get_text(" ", strip=True)
        if not m3u8.endswith(".m3u8"):
            continue
        # relative URL -> absolute
        m3u8 = urljoin(BASE, m3u8)
        cams.append({"label": label, "stream": m3u8})
    return cams


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else "data/cameras.json"
    only_ruas = sys.argv[2] if len(sys.argv) > 2 else None

    print("Mengambil daftar ruas tol...")
    ruas = get_ruas_list()
    print(f"Ditemukan {len(ruas)} ruas tol")

    result = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "ruas": []}

    for i, rua in enumerate(ruas, 1):
        if only_ruas and only_ruas.lower() not in rua["name"].lower():
            continue
        print(f"[{i}/{len(ruas)}] {rua['name']} ...")
        cams = get_cameras(rua["url"], rua["name"])
        print(f"   -> {len(cams)} kamera")
        result["ruas"].append({
            "name": rua["name"],
            "page_url": rua["url"],
            "cameras": cams,
        })
        time.sleep(0.5)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    total = sum(len(r["cameras"]) for r in result["ruas"])
    print(f"\nSelesai. {len(result['ruas'])} ruas, {total} kamera -> {out_path}")


if __name__ == "__main__":
    main()
