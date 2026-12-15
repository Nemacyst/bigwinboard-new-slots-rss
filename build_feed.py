#!/usr/bin/env python3
"""Build the BigWinBoard new-slots feed, and post queued slots one at a time.

Original behaviour (queue empty): rebuild bigwinboard-new-slots.rss from
bigwinboard-new-slots-source.rss, hosting images as JPGs in images/.

Stagger queue: if stagger_queue.json has remaining slots, they are added to
the source feed ONE at a time, interval_seconds apart (default 1500 = 25 min,
so MonitoRSS on the free tier, polling every 20 minutes, posts each slot
individually on Discord). Each slot is committed and pushed by this script
during the workflow run; state in stagger_queue.json is committed with it,
so an interrupted run resumes on the next workflow trigger.
"""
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
CDN = "https://cdn.jsdelivr.net/gh/Nemacyst/bigwinboard-new-slots-rss@main/"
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


def build_feed():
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

        size = os.path.getsize(path)
        url = CDN + "images/" + name
        if enc is not None:
            enc.set("url", url)
            enc.set("type", "image/jpeg")
            enc.set("length", str(size))
        if media is not None:
            media.set("url", url)
            media.set("type", "image/jpeg")

    # Alte Bilder bleiben erhalten, damit frühere Discord-Posts nicht brechen.
    tree.write(OUT, encoding="utf-8", xml_declaration=True)
    print("Feed geschrieben:", OUT)


# ---------------------------------------------------------------------------
# Stagger queue: post queued slots one at a time (added 15 Dec 2026).
# ---------------------------------------------------------------------------
import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

QUEUE_FILE = "stagger_queue.json"
SOURCE_FILE = "bigwinboard-new-slots-source.rss"


def _git(*args, check=True):
    print("+ git", " ".join(args), flush=True)
    return subprocess.run(["git", *args], check=check)


def _commit_and_push(message):
    _git("config", "user.name", "feed-bot")
    _git("config", "user.email", "feed-bot@users.noreply.github.com")
    _git("add", "-A")
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        print("nothing to commit", flush=True)
        return
    _git("commit", "-m", message)
    for attempt in range(3):
        if subprocess.run(["git", "push"]).returncode == 0:
            return
        print(f"push failed (attempt {attempt + 1}), rebasing", flush=True)
        _git("pull", "--rebase")
    raise RuntimeError("git push failed after retries")


def _add_slot_to_source(slot, now):
    tree = ET.parse(SOURCE_FILE)
    ch = tree.getroot().find("channel")
    items = ch.findall("item")
    if slot["link"] in [it.findtext("link") for it in items]:
        print(f"already in source feed: {slot['title']}", flush=True)
        return False
    item = ET.Element("item")

    def sub(tag, text=None, attrib=None):
        e = ET.SubElement(item, tag, attrib or {})
        if text is not None:
            e.text = text
        return e

    sub("title", slot["title"])
    sub("link", slot["link"])
    sub("guid", slot["link"])
    sub("pubDate", format_datetime(now))
    sub("description", slot["description"])
    img_type = "image/webp" if slot["image"].endswith(".webp") else "image/jpeg"
    sub("enclosure", None, {"url": slot["image"], "type": img_type})
    sub(MEDIA + "content", None,
        {"url": slot["image"], "type": img_type, "medium": "image"})
    ch.insert(list(ch).index(items[0]), item)
    for extra in ch.findall("item")[15:]:
        ch.remove(extra)
    ch.find("lastBuildDate").text = format_datetime(now)
    ET.indent(tree, space="  ")
    tree.write(SOURCE_FILE, encoding="utf-8", xml_declaration=True)
    return True


def process_queue():
    if not os.path.exists(QUEUE_FILE):
        return False
    with open(QUEUE_FILE) as f:
        queue = json.load(f)
    if not queue.get("remaining"):
        return False
    interval = int(queue.get("interval_seconds", 1500))
    while queue["remaining"]:
        last = queue.get("last_posted_at_utc")
        if last and interval:
            due = datetime.fromisoformat(last) + timedelta(seconds=interval)
            wait = (due - datetime.now(timezone.utc)).total_seconds()
            if wait > 0:
                print(f"waiting {wait:.0f}s before next slot", flush=True)
                time.sleep(wait)
        slot = queue["remaining"][0]
        now = datetime.now(timezone.utc).replace(microsecond=0)
        print(f"posting {slot['title']} at {now.isoformat()}", flush=True)
        _add_slot_to_source(slot, now)
        build_feed()
        queue["remaining"].pop(0)
        slot["committed_at_utc"] = now.isoformat()
        queue["posted"].append(slot)
        queue["last_posted_at_utc"] = now.isoformat()
        with open(QUEUE_FILE, "w") as f:
            json.dump(queue, f, indent=2, ensure_ascii=False)
            f.write("\n")
        total = len(queue["posted"]) + len(queue["remaining"])
        name = slot["title"].split(" (")[0]
        _commit_and_push(
            f"Update Bigwinboard new slots source RSS: add {name} "
            f"({len(queue['posted'])}/{total})")
    print("stagger queue empty, done", flush=True)
    return True


if __name__ == "__main__":
    try:
        handled = process_queue()
    except Exception as e:
        print("stagger queue error:", e, flush=True)
        handled = False
    if not handled:
        build_feed()
