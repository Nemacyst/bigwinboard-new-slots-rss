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


# Uniform tile size for Discord embeds (added 15 Dec 2026): every image is
# centre-cropped to the same aspect ratio and scaled to the same pixel size,
# so MonitoRSS posts all render as equal-sized tiles.
TARGET_SIZE = (436, 252)


def _normalize(img):
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    tw, th = TARGET_SIZE
    scale = max(tw / img.width, th / img.height)
    resized = img.resize((round(img.width * scale), round(img.height * scale)),
                         Image.LANCZOS)
    left = (resized.width - tw) // 2
    top = (resized.height - th) // 2
    return resized.crop((left, top, left + tw, top + th))


def to_jpg(data):
    try:
        img = _normalize(Image.open(BytesIO(data)))
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=88, optimize=True)
        return buf.getvalue()
    except Exception as e:
        print("  JPG-Konvertierung fehlgeschlagen:", e)
        return None


def normalize_existing(path):
    """Reprocess an already-hosted JPG to the uniform tile size."""
    try:
        with Image.open(path) as img:
            if img.size == TARGET_SIZE:
                return
            out = _normalize(img.copy())
        out.save(path, format="JPEG", quality=88, optimize=True)
        print("  Bild auf einheitliche Kachelgrösse gebracht:", path)
    except Exception as e:
        print("  Normalisierung fehlgeschlagen:", e)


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
            normalize_existing(path)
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


def _another_run_active():
    """True if an older workflow run is still active (added 31 Dec 2026).

    A long stagger run (one slot every 25 min) overlaps the :10/:40
    schedule; without this check parallel runs processed the same queue
    and posted slots twice. The workflow file cannot be edited from
    Muse (403), so the lock lives here: the oldest active run wins,
    younger runs exit immediately. Fails open if the API is unreachable.
    """
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if not (token and repo and run_id):
        return False
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{repo}/actions/runs",
            params={"per_page": 10},
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json"},
            timeout=20)
        if resp.status_code != 200:
            print(f"run lock check: API {resp.status_code}, proceeding",
                  flush=True)
            return False
        for run in resp.json().get("workflow_runs", []):
            if (run["id"] < int(run_id)
                    and run["status"] in ("in_progress", "queued",
                                          "waiting", "pending")):
                print(f"run lock: older run {run['id']} is "
                      f"{run['status']}, exiting", flush=True)
                return True
    except Exception as e:
        print("run lock check error, proceeding:", e, flush=True)
    return False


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


def _load_queue():
    if os.path.exists(QUEUE_FILE):
        with open(QUEUE_FILE) as f:
            return json.load(f)
    return {"posted": [], "remaining": [], "interval_seconds": 1500,
            "last_posted_at_utc": None}


def _save_queue(queue):
    with open(QUEUE_FILE, "w") as f:
        json.dump(queue, f, indent=2, ensure_ascii=False)
        f.write("\n")


def process_queue(queue=None):
    if queue is None:
        queue = _load_queue()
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
        if slot["link"] in [s["link"] for s in queue.get("posted", [])]:
            print(f"already posted, dropping duplicate {slot['title']}",
                  flush=True)
            queue["remaining"].pop(0)
            _save_queue(queue)
            continue
        now = datetime.now(timezone.utc).replace(microsecond=0)
        print(f"posting {slot['title']} at {now.isoformat()}", flush=True)
        _add_slot_to_source(slot, now)
        build_feed()
        queue["remaining"].pop(0)
        slot["committed_at_utc"] = now.isoformat()
        queue["posted"].append(slot)
        queue["last_posted_at_utc"] = now.isoformat()
        _save_queue(queue)
        total = len(queue["posted"]) + len(queue["remaining"])
        name = slot["title"].split(" (")[0]
        _commit_and_push(
            f"Update Bigwinboard new slots source RSS: add {name} "
            f"({len(queue['posted'])}/{total})")
    print("stagger queue empty, done", flush=True)
    return True


# ---------------------------------------------------------------------------
# Future updater: discover new slots on BigWinBoard (added 15 Dec 2026).
# The existing workflow schedule (cron :10/:40) runs this script; discovery
# fetches the new-slots list, queues unseen slots, then the stagger queue
# posts them one every 25 minutes. If BigWinBoard blocks the fetch
# (Cloudflare), discovery logs and skips without breaking the feed build.
# ---------------------------------------------------------------------------
import html as _html
import re as _re

SEEN_FILE = "seen_slots.json"
NEW_SLOTS_URLS = [
    "https://www.bigwinboard.com/wp-json/wp/v2/pages?slug=new-slots&_fields=content",
    "https://www.bigwinboard.com/new-slots/",
]
_BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _clean(text):
    return _html.unescape(_re.sub(r"<[^>]+>", "", text or "")).strip()


def _parse_cards(page_html):
    cards = []
    # Each card starts with a div whose class list contains ldx-card.
    parts = _re.split(r'<div class="ldx-card[ "]', page_html)
    for part in parts[1:]:
        title_m = _re.search(
            r'<a class="ldx-title" href="([^"]+)">(.*?)</a>', part, _re.S)
        if not title_m:
            continue
        link, title = title_m.group(1), _clean(title_m.group(2))
        # Markup changed ~27 Dec 2026: provider is div.ldx-sub (was
        # span.ldx-prov-name), date is div.ldx-date "Dec 28, 2026" (was
        # span.ldx-date "28 Dec"), and the Max win/RTP/Pulse stats were
        # removed from the cards entirely. Max win/RTP now come from the
        # review page (see _fetch_review_stats); Pulse no longer exists
        # on the site, the card's critic-score ring replaces it.
        prov_m = (_re.search(r'<div class="ldx-sub">(.*?)</div>', part, _re.S)
                  or _re.search(r'<span class="ldx-prov-name">(.*?)</span>',
                                part, _re.S))
        date_m = (_re.search(r'<div class="ldx-date">(.*?)</div>', part, _re.S)
                  or _re.search(r'<span class="ldx-date">(.*?)</span>',
                                part, _re.S))
        score_m = _re.search(
            r'class="ldx-score[^"]*".*?<text[^>]*>(.*?)</text>', part, _re.S)
        img_m = _re.search(r'<img src="([^"]+)"', part)
        stats = {}
        for k, v in _re.findall(
                r'<span class="ldx-stat-k">(.*?)</span>\s*'
                r'<span class="ldx-stat-v">(.*?)</span>', part, _re.S):
            stats[_clean(k)] = _clean(v)
        image = img_m.group(1) if img_m else ""
        image = _re.sub(r"-300x173(\.\w+)$", r"\1", image)
        cards.append({
            "title": title,
            "provider": _clean(prov_m.group(1)) if prov_m else "N/A",
            "date_text": _clean(date_m.group(1)) if date_m else "",
            "link": link,
            "image": image,
            "max_win": stats.get("Max win"),
            "rtp": stats.get("RTP"),
            "score": _clean(score_m.group(1)) if score_m else "N/A",
        })
    return cards


_last_review_status = None


def _parse_review_stats(page_html):
    """Extract (max_win, rtp) from review-page HTML, or (None, None).

    Tags are replaced with a space, not removed: if label and value sit
    in adjacent elements without whitespace between them
    ("<span>RTP</span><strong>96.37%</strong>"), removing the tags would
    glue them into "RTP96.37%" and no label pattern would match. After
    the 29 Dec 2026 case fix every new slot was still held (the same
    six on the next run, then twelve), so the extraction must not
    depend on whitespace existing between label and value.
    """
    text = _re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page_html,
                   flags=_re.S | _re.I)
    text = _html.unescape(_re.sub(r"<[^>]+>", " ", text))
    text = _re.sub(r"\s+", " ", text)
    # Labels are title case in the HTML ("Max win", verified
    # 29 Dec 2026 on the held slots' review pages); the uppercase
    # rendering is CSS only, so match case-insensitively. An optional
    # colon between label and value is allowed. The negative lookahead
    # keeps "Max win chance" from matching.
    rtp_m = _re.search(
        r"\bRTP\s*:?\s*(\d+(?:\.\d+)?\s*%|N/A)", text, _re.I)
    max_m = _re.search(
        r"\bMAX WIN\s*:?\s*(?!CHANCE\b)([\d,]+(?:\.\d+)?\s*x|N/A)",
        text, _re.I)

    def _norm(m):
        if not m:
            return None
        value = _re.sub(r"\s+", "", m.group(1))
        return "N/A" if value.upper() == "N/A" else value

    return _norm(max_m), _norm(rtp_m)


def _fetch_review_stats(link):
    """Max win / RTP from the review page's Game overview box.

    Label-based on the stripped text (first RTP / MAX WIN occurrence is
    the info box near the top). Returns (max_win, rtp, ok): ok is True
    only if the page loaded and both labels were found (a genuine "N/A"
    value from BigWinBoard still counts as ok). The HTTP status (or
    error) of the last fetch is kept in _last_review_status so the
    health file can say why a slot was held.
    """
    global _last_review_status
    statuses = []
    try:
        resp = requests.get(link, headers=_BROWSER_HEADERS, timeout=30)
        print(f"review fetch {link} -> {resp.status_code} "
              f"({len(resp.content)} bytes)", flush=True)
        statuses.append(f"html {resp.status_code}")
        if resp.status_code == 200:
            max_win, rtp = _parse_review_stats(resp.text)
            if max_win and rtp:
                _last_review_status = "; ".join(statuses)
                return max_win, rtp, True
    except Exception as e:
        print("review fetch error:", e, flush=True)
        statuses.append(f"html error: {e}")
    # Fallback: the WordPress JSON API. The card list already comes
    # from wp-json (pages endpoint), so that route is reachable from
    # the workflow runner even when Cloudflare challenges the review
    # HTML (403 "Just a moment..." seen 30 Dec 2026). The posts
    # endpoint was anonymous-blocked (401) on 15 Dec 2026, so this may
    # not help; the status is recorded either way.
    slug = urlparse(link).path.strip("/").split("/")[-1]
    if slug:
        api_url = ("https://www.bigwinboard.com/wp-json/wp/v2/posts"
                   f"?slug={slug}")
        try:
            resp = requests.get(api_url, headers=_BROWSER_HEADERS,
                                timeout=30)
            print(f"review wp-json fetch {slug} -> {resp.status_code} "
                  f"({len(resp.content)} bytes)", flush=True)
            statuses.append(f"wp-json {resp.status_code}")
            if resp.status_code == 200:
                max_win, rtp = _parse_review_stats(resp.text)
                if max_win and rtp:
                    _last_review_status = "; ".join(statuses)
                    return max_win, rtp, True
        except Exception as e:
            print("review wp-json fetch error:", e, flush=True)
            statuses.append(f"wp-json error: {e}")
    _last_review_status = "; ".join(statuses)
    return None, None, False


def _release_text(date_text):
    """Card dates: 'Dec 28, 2026' (current) or '7 Dec' (old, no year)."""
    date_text = (date_text or "").strip()
    m = _re.match(r"([A-Za-z]{3})\w*\s+(\d{1,2}),\s*(\d{4})", date_text)
    if m:
        try:
            candidate = datetime.strptime(
                f"{m.group(2)} {m.group(1).title()} {m.group(3)}",
                "%d %b %Y").date()
            return candidate.strftime("%d %b %Y").lstrip("0")
        except ValueError:
            return date_text
    m = _re.match(r"(\d{1,2})\s+([A-Za-z]{3})", date_text)
    if not m:
        return date_text or "N/A"
    day, mon = int(m.group(1)), m.group(2).title()
    today = datetime.now(timezone.utc).date()
    try:
        candidate = datetime.strptime(f"{day} {mon} {today.year}",
                                      "%d %b %Y").date()
    except ValueError:
        return date_text
    if (candidate - today).days > 31:
        candidate = candidate.replace(year=today.year - 1)
    return candidate.strftime("%d %b %Y").lstrip("0")


_last_cards_status = None


def _fetch_new_slot_cards():
    global _last_cards_status
    statuses = []
    for url in NEW_SLOTS_URLS:
        for attempt in range(2):
            try:
                resp = requests.get(url, headers=_BROWSER_HEADERS,
                                    timeout=30)
                label = "wp-json" if "wp-json" in url else "html"
                statuses.append(f"{label} {resp.status_code}")
                print(f"discovery fetch {url} -> {resp.status_code} "
                      f"({len(resp.content)} bytes)", flush=True)
                if resp.status_code != 200:
                    continue
                text = resp.text
                if "ldx-card" not in text:
                    statuses.append(f"{label} no-cards")
                    print("discovery: no slot cards in response "
                          "(possibly Cloudflare challenge)", flush=True)
                    continue
                if "_fields=content" in url:
                    try:
                        text = resp.json()[0]["content"]["rendered"]
                    except Exception as e:
                        print("discovery: pages JSON parse failed:", e,
                              flush=True)
                        continue
                cards = _parse_cards(text)
                print(f"discovery: parsed {len(cards)} cards", flush=True)
                if cards:
                    _last_cards_status = "; ".join(statuses)
                    return cards
            except Exception as e:
                statuses.append(f"error: {e}")
                print("discovery fetch error:", e, flush=True)
            time.sleep(15)
    _last_cards_status = "; ".join(statuses)
    return []


# --- Discovery health gate (added 28 Dec 2026) -----------------------------
# BigWinBoard changed its card markup around 27 Dec 2026 and the parser
# silently posted N/A tiles for two days. Now: a slot is only queued when
# provider, date, image and the review-page Max Win/RTP labels are all
# found (genuine "N/A" values are fine). Otherwise it is held (not queued,
# not marked seen) and retried next run. After ALERT_AFTER consecutive
# failed runs the workflow run fails once, so GitHub notifies Denis, and
# discovery_health.json in the repo shows the state for Muse's daily check.
HEALTH_FILE = "discovery_health.json"
ALERT_AFTER = 4
_health_dirty = False
_alert_pending = False


def _load_health():
    try:
        with open(HEALTH_FILE) as f:
            return json.load(f)
    except Exception:
        return {"consecutive_failures": 0, "alerted": False,
                "last_error": None, "last_failure_utc": None,
                "held_slots": []}


def _save_health(health):
    global _health_dirty
    with open(HEALTH_FILE, "w") as f:
        json.dump(health, f, indent=2)
        f.write("\n")
    _health_dirty = True


def _record_discovery_failure(error, held):
    global _alert_pending
    health = _load_health()
    if health.get("alerted"):
        # Already alerted once; do not fail the workflow again. Still
        # refresh the health file when the held set or the reason
        # changes, so the daily check sees the current state instead
        # of the stale list from the first alert.
        if health.get("held_slots") != held or \
                health.get("last_error") != error:
            health["last_error"] = error
            health["last_failure_utc"] = \
                datetime.now(timezone.utc).isoformat()
            health["held_slots"] = held
            _save_health(health)
        print(f"discovery health: still failing ({error}); "
              "already alerted, holding slots", flush=True)
        return
    health["consecutive_failures"] = health.get("consecutive_failures", 0) + 1
    health["last_error"] = error
    health["last_failure_utc"] = datetime.now(timezone.utc).isoformat()
    health["held_slots"] = held
    if health["consecutive_failures"] >= ALERT_AFTER:
        health["alerted"] = True
        _alert_pending = True
    _save_health(health)
    print(f"discovery health: failure "
          f"{health['consecutive_failures']}/{ALERT_AFTER}: {error}",
          flush=True)


def _record_discovery_success():
    health = _load_health()
    if health.get("consecutive_failures") or health.get("alerted"):
        _save_health({"consecutive_failures": 0, "alerted": False,
                      "last_error": None, "last_failure_utc": None,
                      "held_slots": []})
        print("discovery health: recovered, counter reset", flush=True)


def _card_problems(c):
    problems = []
    if not c["provider"] or c["provider"] == "N/A":
        problems.append("provider missing")
    if _release_text(c["date_text"]) == "N/A":
        problems.append("date missing")
    if not c["image"]:
        problems.append("image missing")
    return problems


def discover_new_slots(queue):
    """Queue unseen slots from the new-slots list. Returns count queued."""
    cards = _fetch_new_slot_cards()
    if not cards:
        _record_discovery_failure(
            "no slot cards parsed (fetch blocked or markup changed; "
            f"fetch status: {_last_cards_status})", [])
        return 0
    broken = [c for c in cards if _card_problems(c)]
    if len(broken) > len(cards) / 2:
        _record_discovery_failure(
            f"{len(broken)}/{len(cards)} cards missing provider/date/image "
            "(markup changed?)", [c["title"] for c in broken])
        return 0
    seen = set()
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE) as f:
                seen.update(json.load(f).get("seen_links", []))
        except Exception as e:
            print("seen file unreadable:", e, flush=True)
    for slot in queue.get("posted", []) + queue.get("remaining", []):
        seen.add(slot["link"])
    try:
        src_items = ET.parse(SOURCE_FILE).getroot().find("channel").findall("item")
        seen.update(it.findtext("link") for it in src_items)
    except Exception:
        pass
    fresh = [c for c in cards if c["link"] not in seen]
    if not fresh:
        print("discovery: no new slots", flush=True)
        _record_discovery_success()
        return 0
    fresh = list(reversed(fresh[:12]))  # oldest first
    held = []
    held_reasons = []
    ready = []
    # Denis, 31 Dec 2026: a slot whose review page has no Max Win/RTP yet
    # (not reviewed by BigWinBoard) is held for 2 days, then queued with
    # N/A values so it is not lost. Markup problems (provider/date/image
    # missing) never expire this way.
    health = _load_health()
    held_since = health.get("held_since") or {}
    now = datetime.now(timezone.utc)
    held_since_dirty = False
    for c in fresh:
        problems = _card_problems(c)
        stats_missing = False
        if not c["max_win"] or not c["rtp"]:
            max_win, rtp, stats_ok = _fetch_review_stats(c["link"])
            c["max_win"] = c["max_win"] or max_win
            c["rtp"] = c["rtp"] or rtp
            if not stats_ok:
                stats_missing = True
                problems.append(
                    "review Max Win/RTP not found "
                    f"(fetch status: {_last_review_status})")
        if problems and stats_missing and not _card_problems(c):
            first = held_since.get(c["link"])
            if not first:
                held_since[c["link"]] = now.isoformat()
                held_since_dirty = True
            elif now - datetime.fromisoformat(first) >= timedelta(days=2):
                print(f"discovery: {c['title']} held since {first}, "
                      "queueing with N/A after 2 days", flush=True)
                problems = []
                del held_since[c["link"]]
                held_since_dirty = True
        if problems:
            held.append(c["title"])
            held_reasons.append("; ".join(problems))
            print(f"discovery: holding {c['title']} "
                  f"({'; '.join(problems)})", flush=True)
        else:
            ready.append(c)
            if c["link"] in held_since:
                del held_since[c["link"]]
                held_since_dirty = True
    if held_since_dirty:
        health["held_since"] = held_since
        _save_health(health)
    if held:
        _record_discovery_failure(
            f"held {len(held)} slot(s) with incomplete data "
            f"({held_reasons[0]})", held)
    else:
        _record_discovery_success()
    fresh = ready
    if not fresh:
        return 0
    for c in fresh:
        queue["remaining"].append({
            "title": f"{c['title']} ({c['provider']})",
            "link": c["link"],
            "image": c["image"],
            # Provider steht schon im Titel; kurze Zeile, damit die
            # Discord-Kachel schmal bleibt (wie Jingle King Jackpot).
            # Pulse gibt es auf BigWinBoard nicht mehr (seit ~27.12.2026);
            # Denis will auch keinen Score in der Zeile (31.12.2026).
            "description": (
                f"{_release_text(c['date_text'])} | "
                f"Max Win: {c['max_win'] or 'N/A'} | "
                f"RTP: {c['rtp'] or 'N/A'}"),
        })
        seen.add(c["link"])
        print(f"discovery: queued {c['title']}", flush=True)
    with open(SEEN_FILE, "w") as f:
        json.dump({"seen_links": sorted(seen)}, f, indent=2)
        f.write("\n")
    return len(fresh)

if __name__ == "__main__":
    if _another_run_active():
        raise SystemExit(0)
    queue = _load_queue()
    try:
        queued = discover_new_slots(queue)
        if queued or _health_dirty:
            _save_queue(queue)
            _commit_and_push(
                f"Queue {queued} new Bigwinboard slot(s)" if queued
                else "Discovery health update")
    except Exception as e:
        print("discovery error:", e, flush=True)
    try:
        handled = process_queue(queue)
    except Exception as e:
        print("stagger queue error:", e, flush=True)
        handled = False
    if not handled:
        build_feed()
    if _alert_pending:
        raise SystemExit(
            "Discovery has failed repeatedly (see discovery_health.json); "
            "slots are held instead of posting incomplete N/A tiles.")
