import os
import re
import sys
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import requests
from io import BytesIO
from PIL import Image

SRC = "bigwinboard-new-slots-source.rss"
OUT = "bigwinboard-new-slots.rss"
IMG_DIR = "images"
RAW = "https://raw.githubusercontent.com/Nemacyst/bigwinboard-new-slots-rss/main/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://www.bigwinboard.com/",
    "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
}
EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
MEDIA = "{http://search.yahoo.com/mrss/}"

ET.register_namespace("atom", "http://www.w3.org/2005/Atom")
ET.register_namespace("media", "http://search.yahoo.com/mrss/")


def slug(link):
    last = urlparse(link).path.strip("/").split("/")[-1] or "slot"
    return (re.sub(r"[^a-zA-Z0-9_-]", "-", last).strip("-") or "slot")[:80]


def fetch(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        if r.status_code == 200 and ctype in EXT and len(r.content) > 1000:
            return r.content, ctype
        print(f"  abgelehnt: status={r.status_code} type={ctype} bytes={len(r.content)}")
    except Exception as e:
        print("  Fehler:", e)
    return None


def to_jpg(data):
    try:
        img = Image.open(BytesIO(data))
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        return buf.getvalue()
    except Exception as e:
        print("  JPG-Konvertierung fehlgeschlagen:", e)
        return None


def main():
    if not os.path.exists(SRC):
        print("Quell-Datei fehlt:", SRC)
        sys.exit(0)
    tree = ET.parse(SRC)
    channel = tree.getroot().find("channel")
    items = channel.findall("item")
    if not items:
        print("Keine Items, nichts geändert.")
        sys.exit(0)
    os.makedirs(IMG_DIR, exist_ok=True)
    used = set()

    for item in items:
        title = item.findtext("title") or "?"
        print("Slot:", title)
        desc = item.find("description")
        if desc is not None and desc.text:
            t = re.sub(r"<img[^>]*>", "", desc.text)
            desc.text = re.sub(r"<br\s*/?>", "", t).strip()

        enc = item.find("enclosure")
        media = item.find(MEDIA + "content")
        src_url = None
        if enc is not None:
            src_url = enc.get("url")
        elif media is not None:
            src_url = media.get("url")
        if not src_url or not urlparse(src_url).netloc.endswith("bigwinboard.com"):
            print("  Bild bleibt unverändert")
            continue

        s = slug(item.findtext("link") or title)
        name = f"{s}.jpg"
        path = os.path.join(IMG_DIR, name)

        # reuse existing JPG if large enough
        if os.path.exists(path) and os.path.getsize(path) > 1000:
            print("  bestehendes JPG wiederverwendet:", name)
        else:
            got = fetch(src_url)
            if not got:
                print("  Fallback: Original-URL bleibt")
                continue
            data, ctype = got
            jpg = to_jpg(data)
            if not jpg or len(jpg) < 1000:
                print("  JPG-Konvertierung fehlgeschlagen, Fallback")
                continue
            with open(path, "wb") as fh:
                fh.write(jpg)
            print("  Bild als JPG gespeichert:", name, f"({len(jpg)} bytes)")

        used.add(name)
        size = os.path.getsize(path)
        url = RAW + "images/" + name
        if enc is not None:
            enc.set("url", url)
            enc.set("type", "image/jpeg")
            enc.set("length", str(size))
        if media is not None:
            media.set("url", url)
            media.set("type", "image/jpeg")

    # cleanup unused images
    for f in os.listdir(IMG_DIR):
        if f not in used:
            os.remove(os.path.join(IMG_DIR, f))
            print("Entfernt:", f)

    tree.write(OUT, encoding="utf-8", xml_declaration=True)
    print("Feed geschrieben:", OUT)


if __name__ == "__main__":
    main()
