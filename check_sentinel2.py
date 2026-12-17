#!/usr/bin/env python3
"""Check Copernicus Data Space for new Sentinel-2 passages over Vojvodina.

For every new passage it writes a mosaic preview image (built from the public
per-tile quicklooks) and a Slack message into outbox.json. send_slack.py posts
the messages after the workflow has pushed the images, so Slack can load them.
"""
import io
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import mgrs
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from pyproj import Transformer

HERE = os.path.dirname(os.path.abspath(__file__))
SEEN_FILE = os.path.join(HERE, "seen_products.json")  # old state, used once for migration
NOTIFIED_FILE = os.path.join(HERE, "notified_passages.json")
OUTBOX_FILE = os.path.join(HERE, "outbox.json")
IMAGES_DIR = os.path.join(HERE, "images")

POLYGON = "POLYGON((18.8 44.6,21.3 44.6,21.3 46.2,18.8 46.2,18.8 44.6))"
PLATFORM_MAP = {"S2A": "Sentinel-2A", "S2B": "Sentinel-2B", "S2C": "Sentinel-2C"}

# Wait until no new tiles of a passage have appeared for this long, so the
# preview is complete and each passage is reported only once.
SETTLE_MINUTES = 45
KEEP_DAYS = 10

# Preview image extent (lon/lat) and width in pixels.
BBOX = (18.8, 44.6, 21.6, 46.25)
OUT_WIDTH = 900
TILE_SIZE_M = 109800
CITIES = [
    ("Novi Sad", 19.83, 45.25), ("Subotica", 19.67, 46.10), ("Zrenjanin", 20.39, 45.38),
    ("Sombor", 19.11, 45.77), ("Pančevo", 20.64, 44.87), ("Kikinda", 20.47, 45.83),
    ("Sremska Mitrovica", 19.61, 44.98), ("Vršac", 21.30, 45.12),
]


# ---------- catalogue ----------

def build_url(since):
    filter_expr = (
        "Collection/Name eq 'SENTINEL-2' and "
        f"OData.CSC.Intersects(area=geography'SRID=4326;{POLYGON}') and "
        f"ContentDate/Start gt {since}T00:00:00.000Z"
    )
    params = {
        "$filter": filter_expr,
        "$orderby": "ContentDate/Start desc",
        "$top": "200",
        "$expand": "Attributes",
    }
    url = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products?" + urllib.parse.urlencode(params)
    return url + "&$expand=Assets"


def fetch_products(since):
    with urllib.request.urlopen(build_url(since), timeout=90) as resp:
        return json.load(resp).get("value", [])


def attr(product, name):
    for a in product.get("Attributes", []):
        if a.get("Name") == name:
            return a.get("Value")
    return None


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def passage_key(name):
    platform_m = re.match(r"(S2[ABC])_", name)
    orbit_m = re.search(r"_R(\d+)_", name)
    date_m = re.search(r"_(\d{8})T\d{6}_", name)
    return "{}_R{}_{}".format(
        platform_m.group(1) if platform_m else "S2",
        orbit_m.group(1) if orbit_m else "000",
        date_m.group(1) if date_m else "00000000",
    )


# ---------- state ----------

def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, sort_keys=True)


# ---------- preview mosaic ----------

def tile_upper_left(tile_id):
    """UTM zone, upper-left x and y of a Sentinel-2 tile, from its MGRS id (e.g. 34TCR)."""
    lat, lon = mgrs.MGRS().toLatLon(tile_id + "0000000000")
    zone = int(tile_id[:2])
    x, y = Transformer.from_crs(4326, 32600 + zone, always_xy=True).transform(lon, lat)
    # The tile starts at the west edge / north edge of the 100 km square.
    return zone, round(x / 100000) * 100000, round(y / 100000) * 100000 + 100000


def download(url):
    with urllib.request.urlopen(url, timeout=60) as resp:
        return resp.read()


def build_preview(products, out_path):
    """Mosaic the quicklooks of a passage over Vojvodina. Returns cloud cover weighted by
    each tile's share of the picture, or None if nothing could be drawn."""
    lon0, lat0, lon1, lat1 = BBOX
    mid_lat = (lat0 + lat1) / 2
    width = OUT_WIDTH
    height = int(round(width * (lat1 - lat0) / ((lon1 - lon0) * np.cos(np.radians(mid_lat)))))
    lons, lats = np.meshgrid(
        np.linspace(lon0, lon1, width), np.linspace(lat1, lat0, height)
    )
    out = np.full((height, width, 3), 40, dtype=np.uint8)
    filled = np.zeros((height, width), dtype=bool)
    utm_cache = {}

    # L2A first (true colour, atmospherically corrected), then L1C to fill gaps.
    def order(p):
        level = 0 if "MSIL2A" in p["Name"] else 1
        return (level, p["Name"])

    cloud_sum = 0.0
    cloud_px = 0
    for p in sorted(products, key=order):
        tile_id = attr(p, "tileId")
        quicklook = next((a for a in p.get("Assets", []) if a.get("Type") == "QUICKLOOK"), None)
        if not tile_id or not quicklook:
            continue
        try:
            img = Image.open(io.BytesIO(download(quicklook["DownloadLink"]))).convert("RGB")
        except Exception as e:  # one broken tile shouldn't stop the message
            print(f"  quicklook failed for {p['Name']}: {e}")
            continue
        q = np.asarray(img)
        qh, qw = q.shape[:2]
        zone, ulx, uly = tile_upper_left(tile_id)
        if zone not in utm_cache:
            t = Transformer.from_crs(4326, 32600 + zone, always_xy=True)
            utm_cache[zone] = t.transform(lons, lats)
        x, y = utm_cache[zone]
        col = ((x - ulx) / TILE_SIZE_M * qw).astype(np.int64)
        row = ((uly - y) / TILE_SIZE_M * qh).astype(np.int64)
        inside = (col >= 0) & (col < qw) & (row >= 0) & (row < qh) & ~filled
        if not inside.any():
            continue
        vals = q[row[inside], col[inside]]
        has_data = vals.astype(np.int32).sum(axis=1) > 15  # quicklooks are black where there's no data
        idx = np.flatnonzero(inside)[has_data]
        out.reshape(-1, 3)[idx] = vals[has_data]
        filled.reshape(-1)[idx] = True
        cc = attr(p, "cloudCover")
        if cc is not None:
            cloud_sum += float(cc) * idx.size
            cloud_px += idx.size

    if not filled.any():
        return None

    pic = Image.fromarray(out)
    draw = ImageDraw.Draw(pic)
    try:  # DejaVu is on the GitHub runner and has č, š etc.
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 14)
    except OSError:
        font = ImageFont.load_default()
    for name, lon, lat in CITIES:
        px = (lon - lon0) / (lon1 - lon0) * (width - 1)
        py = (lat1 - lat) / (lat1 - lat0) * (height - 1)
        draw.ellipse([px - 3, py - 3, px + 3, py + 3], fill=(255, 220, 0), outline=(0, 0, 0))
        draw.text((px + 6, py - 9), name, fill=(255, 255, 255), font=font,
                  stroke_width=2, stroke_fill=(0, 0, 0))
    pic.save(out_path, quality=85)
    return cloud_sum / cloud_px if cloud_px else None


# ---------- main ----------

def describe(key):
    plat, orbit, ymd = key.split("_")
    return PLATFORM_MAP.get(plat, "Sentinel-2"), orbit[1:], f"{ymd[6:8]}.{ymd[4:6]}.{ymd[:4]}"


def main():
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=3)).strftime("%Y-%m-%d")
    products = fetch_products(since)

    passages = {}
    for p in products:
        passages.setdefault(passage_key(p["Name"]), []).append(p)

    notified = load_json(NOTIFIED_FILE, None)
    if notified is None:
        # First run after the update: don't re-announce passages the old version already sent.
        seen = set(load_json(SEEN_FILE, []))
        notified = {
            k: now.isoformat() for k, ps in passages.items() if any(p["Id"] in seen for p in ps)
        }

    os.makedirs(IMAGES_DIR, exist_ok=True)
    outbox = []
    for key, ps in sorted(passages.items()):
        if key in notified:
            continue
        latest = max(parse_time(p["PublicationDate"]) for p in ps)
        if now - latest < timedelta(minutes=SETTLE_MINUTES):
            print(f"{key}: tiles still arriving, waiting.")
            continue

        image_name = f"{key}.jpg"
        cloud = build_preview(ps, os.path.join(IMAGES_DIR, image_name))
        if cloud is None:
            # No preview: fall back to the average over the tiles.
            values = [float(attr(p, "cloudCover")) for p in ps if attr(p, "cloudCover") is not None]
            cloud = sum(values) / len(values) if values else None
            image_name = None

        plat, orbit, date = describe(key)
        outbox.append({
            "passage": key,
            "platform": plat,
            "orbit": orbit,
            "date": date,
            "cloud": None if cloud is None else round(cloud),
            "image": f"images/{image_name}" if image_name else None,
        })
        notified[key] = now.isoformat()
        print(f"{key}: new passage, cloud cover {cloud}.")

    # Forget old passages so the state file stays small.
    cutoff = now - timedelta(days=KEEP_DAYS)
    notified = {k: v for k, v in notified.items() if parse_time(v) > cutoff}
    save_json(NOTIFIED_FILE, notified)
    save_json(OUTBOX_FILE, outbox)
    print(f"{len(outbox)} new passage(s) to announce.")


if __name__ == "__main__":
    main()
