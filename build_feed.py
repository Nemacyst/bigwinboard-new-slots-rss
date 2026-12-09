import os
import re
import base64
import requests
from datetime import datetime
from urllib.parse import urlparse
from xml.etree.ElementTree import Element, SubElement, tostring
import xml.etree.ElementTree as ET

# === CONFIG ===
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
OWNER = "Nemacyst"
REPO = "bigwinboard-new-slots-rss"
BRANCH = "main"
RSS_PATH = "bigwinboard-new-slots.rss"
SOURCE_RSS = "bigwinboard-new-slots-source.rss"
IMAGES_DIR = "images"
MAX_SLOTS = 5
FEED_URL = f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{BRANCH}/{RSS_PATH}"

HEADERS = {
    "Authorization": f"token {GITHUB_TOKEN}" if GITHUB_TOKEN else "",
    "Accept": "application/vnd.github+json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

DOWNLOAD_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://www.bigwinboard.com/"
}

MIME_MAP = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp"
}

def slug_from_link(link: str) -> str:
    path = urlparse(link).path.strip("/")
    slug = path.split("/")[-1] if path else "slot"
    slug = re.sub(r"[^a-zA-Z0-9_-]", "-", slug).strip("-")
    return slug[:80] or "slot"

def get_file_info(path: str) -> dict | None:
    r = requests.get(
        f"https://api.github.com/repos/{OWNER}/{REPO}/contents/{path}",
        headers=HEADERS, params={"ref": BRANCH}
    )
    if r.status_code == 200:
        data = r.json()
        return {"sha": data.get("sha"), "size": data.get("size", 0)}
    return None

def list_images() -> list[str]:
    r = requests.get(
        f"https://api.github.com/repos/{OWNER}/{REPO}/contents/{IMAGES_DIR}",
        headers=HEADERS, params={"ref": BRANCH}
    )
    return [i["name"] for i in r.json() if i["type"] == "file"] if r.status_code == 200 else []

def upload_file(path: str, content: bytes, message: str, sha: str | None = None):
    data = {
        "message": message,
        "content": base64.b64encode(content).decode(),
        "branch": BRANCH
    }
    if sha:
        data["sha"] = sha
    r = requests.put(
        f"https://api.github.com/repos/{OWNER}/{REPO}/contents/{path}",
        headers=HEADERS, json=data
    )
    r.raise_for_status()
    return r.json()

def delete_file(path: str, sha: str, message: str):
    r = requests.delete(
        f"https://api.github.com/repos/{OWNER}/{REPO}/contents/{path}",
        headers=HEADERS, json={"message": message, "sha": sha, "branch": BRANCH}
    )
    r.raise_for_status()

def download_image(url: str) -> tuple[bytes, str] | None:
    try:
        r = requests.get(url, headers=DOWNLOAD_HEADERS, timeout=15)
        r.raise_for_status()
        if not r.headers.get("content-type", "").lower().startswith("image/"):
            return None
        if len(r.content) < 1024:
            return None
        ext = "jpg"
        ctype = r.headers.get("content-type", "").lower()
        if "webp" in ctype or url.lower().endswith(".webp"):
            ext = "webp"
        elif "png" in ctype or url.lower().endswith(".png"):
            ext = "png"
        elif url.lower().endswith((".jpg", ".jpeg")):
            ext = "jpg"
        return r.content, ext
    except Exception:
        return None

def is_valid_xml(xml_bytes: bytes) -> bool:
    try:
        ET.fromstring(xml_bytes)
        return True
    except ET.ParseError:
        return False

def parse_source_rss() -> list[dict]:
    r = requests.get(
        f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{BRANCH}/{SOURCE_RSS}",
        timeout=15
    )
    if r.status_code != 200:
        print("Quell-Datei fehlt")
        return []
    root = ET.fromstring(r.content)
    slots = []
    for item in root.findall(".//item"):
        slots.append({
            "title": item.findtext("title") or "",
            "link": item.findtext("link") or "",
            "image_url": item.find("enclosure").get("url") if item.find("enclosure") is not None else "",
            "release": "",
            "provider": "",
            "maxwin": "",
            "rtp": "",
            "pulse": ""
        })
        # extract from description if present
        desc = item.findtext("description") or ""
        if "Release:" in desc:
            parts = [p.strip() for p in desc.split("|")]
            for p in parts:
                if p.startswith("Release:"):
                    slots[-1]["release"] = p.replace("Release:", "").strip()
                elif p.startswith("Provider:"):
                    slots[-1]["provider"] = p.replace("Provider:", "").strip()
                elif p.startswith("Max Win:"):
                    slots[-1]["maxwin"] = p.replace("Max Win:", "").strip()
                elif p.startswith("RTP:"):
                    slots[-1]["rtp"] = p.replace("RTP:", "").strip()
                elif p.startswith("Pulse:"):
                    slots[-1]["pulse"] = p.replace("Pulse:", "").strip()
    return slots[:MAX_SLOTS]

def build_and_update(slots: list[dict]):
    if not slots:
        print("No slots found – aborting without changes.")
        return

    used_filenames = set()
    rss = Element("rss", {
        "version": "2.0",
        "xmlns:atom": "http://www.w3.org/2005/Atom",
        "xmlns:media": "http://search.yahoo.com/mrss/"
    })
    channel = SubElement(rss, "channel")
    SubElement(channel, "title").text = "RSS feed for Bigwinboard new slots"
    SubElement(channel, "link").text = "https://www.bigwinboard.com/new-slots/"
    SubElement(channel, "description").text = "RSS feed for Bigwinboard new slots"
    SubElement(channel, "language").text = "en"
    SubElement(channel, "lastBuildDate").text = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S +0000")
    atom = SubElement(channel, "atom:link")
    atom.set("href", FEED_URL)
    atom.set("rel", "self")
    atom.set("type", "application/rss+xml")

    for slot in slots[:MAX_SLOTS]:
        link = slot.get("link", "")
        title = slot.get("title", "")
        orig_img = slot.get("image_url", "")
        slug = slug_from_link(link)

        img_url = orig_img
        mime = "image/jpeg"
        length = 0
        filename = None

        if orig_img and "bigwinboard.com" in orig_img:
            downloaded = None
            ext_guess = "jpg"
            if orig_img.lower().endswith(".webp"):
                ext_guess = "webp"
            elif orig_img.lower().endswith(".png"):
                ext_guess = "png"
            expected_name = f"{slug}.{ext_guess}"
            img_path = f"{IMAGES_DIR}/{expected_name}"
            existing = get_file_info(img_path)

            if existing and existing.get("size", 0) > 1024:
                filename = expected_name
                length = existing["size"]
                mime = MIME_MAP.get(ext_guess, "image/jpeg")
                img_url = f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{BRANCH}/{img_path}"
                used_filenames.add(filename)
                print(f"Reused existing image: {filename}")
            else:
                try:
                    downloaded = download_image(orig_img)
                    if downloaded:
                        content, ext = downloaded
                        filename = f"{slug}.{ext}"
                        img_path = f"{IMAGES_DIR}/{filename}"
                        mime = MIME_MAP.get(ext, "image/jpeg")
                        length = len(content)
                        upload_file(img_path, content, f"Add image {filename}")
                        img_url = f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{BRANCH}/{img_path}"
                        used_filenames.add(filename)
                        print(f"Downloaded and uploaded: {filename} ({length} bytes)")
                    else:
                        print(f"Download failed or invalid image for {slug}, keeping original URL")
                except Exception as e:
                    print(f"Error processing image for {slug}: {e}")
                    img_url = orig_img

        item = SubElement(channel, "item")
        SubElement(item, "title").text = title
        SubElement(item, "link").text = link
        SubElement(item, "guid").text = link
        SubElement(item, "pubDate").text = slot.get("pubDate", datetime.utcnow().strftime("%a, %d %b %Y 00:00:00 GMT"))

        desc_text = (
            f"Release: {slot.get('release', '')} | "
            f"Provider: {slot.get('provider', '')} | "
            f"Max Win: {slot.get('maxwin', 'N/A')} | "
            f"RTP: {slot.get('rtp', 'N/A')} | "
            f"Pulse: {slot.get('pulse', 'N/A')}"
        )
        SubElement(item, "description").text = desc_text

        enc = SubElement(item, "enclosure")
        enc.set("url", img_url)
        enc.set("type", mime)
        if length:
            enc.set("length", str(length))

        media = SubElement(item, "media:content")
        media.set("url", img_url)
        media.set("type", mime)
        media.set("medium", "image")

    xml_bytes = tostring(rss, encoding="utf-8", xml_declaration=True)
    if not is_valid_xml(xml_bytes):
        raise ValueError("Generated XML is invalid – aborting")

    rss_info = get_file_info(RSS_PATH)
    rss_sha = rss_info["sha"] if rss_info else None
    upload_file(RSS_PATH, xml_bytes, "Update RSS feed from source with hosted images", rss_sha)
    print("RSS feed updated.")

    for name in list_images():
        if name not in used_filenames:
            path = f"{IMAGES_DIR}/{name}"
            info = get_file_info(path)
            if info and info.get("sha"):
                try:
                    delete_file(path, info["sha"], f"Remove unused image {name}")
                    print(f"Removed unused image: {name}")
                except Exception:
                    pass

if __name__ == "__main__":
    slots = parse_source_rss()
    build_and_update(slots)
