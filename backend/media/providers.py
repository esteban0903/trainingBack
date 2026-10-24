"""
External exercise catalogs (HTTP only, no DB)
=============================================
1. ExerciseDB V1 (free, no key): ~1500 exercises with animated GIFs.
     GET {base}/api/v1/exercises?limit=25&after=<cursor>   (25 per page max)
     GET {base}/api/v1/exercises/{id}
   The service sits behind Cloudflare and answers 503 "Worker exceeded resource
   limits" (or blocks the IP) when hit too fast, so pages are fetched slowly and
   its /search endpoint is avoided: matching runs against our local copy.
2. free-exercise-db (public domain, on GitHub): ~870 exercises, 2 photos each
   (start / end). Used when ExerciseDB has nothing close. The two photos are
   stored as one small animated SVG so the frontend can show it like a GIF.
"""

import base64
import json
import logging
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("media.providers")

EXERCISEDB_BASE = os.getenv("EXERCISEDB_BASE_URL", "https://oss.exercisedb.dev").rstrip("/")
FREEDB_BASE = os.getenv(
    "FREEDB_BASE_URL", "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main"
).rstrip("/")
TIMEOUT = 15
MAX_MEDIA_BYTES = 6 * 1024 * 1024
USER_AGENT = "TrainingAnalytics/1.0 (personal training app)"
PAGE_SIZE = 25  # ExerciseDB caps limit at 25


class ProviderError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def _get(url: str, binary: bool = False, retries: int = 1) -> Any:
    last: Optional[Exception] = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                if binary:
                    data = resp.read(MAX_MEDIA_BYTES + 1)
                    if len(data) > MAX_MEDIA_BYTES:
                        raise ProviderError("file too large")
                    return data, (resp.headers.get("Content-Type") or "").split(";")[0].strip()
                body = resp.read().decode("utf-8")
            try:
                return json.loads(body)
            except ValueError:
                # Cloudflare error pages come back as HTML with status 200 sometimes
                raise ProviderError(f"not JSON from {urllib.parse.urlparse(url).netloc}: {body[:80]!r}")
        except urllib.error.HTTPError as e:
            last = ProviderError(f"HTTP {e.code} from {urllib.parse.urlparse(url).netloc}", status=e.code)
            if e.code in (429, 502, 503, 504) and attempt < retries:
                time.sleep(3)
                continue
            raise last
        except (urllib.error.URLError, TimeoutError) as e:
            last = ProviderError(f"network error: {e}")
            if attempt < retries:
                time.sleep(2)
                continue
            raise last
    raise last or ProviderError("unknown error")


# ------------------------------------------------------------------ ExerciseDB
def _exercisedb_row(d: Dict[str, Any]) -> Dict[str, Any]:
    equip = d.get("equipments") or []
    targets = d.get("targetMuscles") or []
    return {
        "source": "exercisedb",
        "external_id": str(d.get("exerciseId") or ""),
        "name": (d.get("name") or "").strip(),
        "equipment": "/".join(equip),
        "target": "/".join(targets),
        "media_url": d.get("gifUrl"),
        "details": {
            "target_muscles": targets,
            "secondary_muscles": d.get("secondaryMuscles") or [],
            "equipments": equip,
            "body_parts": d.get("bodyParts") or [],
            "instructions": d.get("instructions") or [],
        },
    }


def exercisedb_page(after: Optional[str]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """One page of the catalog. Returns (rows, next_cursor or None when finished)."""
    q = {"limit": PAGE_SIZE}
    if after:
        q["after"] = after
    payload = _get(f"{EXERCISEDB_BASE}/api/v1/exercises?" + urllib.parse.urlencode(q))
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ProviderError("unexpected ExerciseDB response")
    meta = payload.get("meta") or {}
    rows = [_exercisedb_row(d) for d in data]
    rows = [r for r in rows if r["external_id"] and r["media_url"]]
    nxt = meta.get("nextCursor") if meta.get("hasNextPage") else None
    return rows, nxt


def exercisedb_get(external_id: str) -> Optional[Dict[str, Any]]:
    payload = _get(f"{EXERCISEDB_BASE}/api/v1/exercises/{urllib.parse.quote(external_id)}")
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    row = _exercisedb_row(data)
    return row if row["external_id"] and row["media_url"] else None


# ------------------------------------------------------------------ free-exercise-db
def _freedb_row(d: Dict[str, Any]) -> Dict[str, Any]:
    images = [f"{FREEDB_BASE}/exercises/{p}" for p in (d.get("images") or [])]
    equipment = d.get("equipment") or ""
    if equipment == "body only":
        equipment = "bodyweight"
    primary = d.get("primaryMuscles") or []
    return {
        "source": "freedb",
        "external_id": str(d.get("id") or ""),
        "name": (d.get("name") or "").strip(),
        "equipment": equipment,
        "target": "/".join(primary),
        "media_url": images[0] if images else None,
        "details": {
            "target_muscles": primary,
            "secondary_muscles": d.get("secondaryMuscles") or [],
            "equipments": [equipment] if equipment else [],
            "body_parts": [],
            "instructions": d.get("instructions") or [],
            "images": images,
        },
    }


def freedb_all() -> List[Dict[str, Any]]:
    payload = _get(f"{FREEDB_BASE}/dist/exercises.json", retries=1)
    if not isinstance(payload, list):
        raise ProviderError("unexpected free-exercise-db response")
    rows = [_freedb_row(d) for d in payload]
    return [r for r in rows if r["external_id"] and r["media_url"]]


# ------------------------------------------------------------------ media download
def download(url: str) -> Tuple[bytes, str]:
    data, ctype = _get(url, binary=True)
    if not ctype.startswith("image/"):
        ctype = _sniff(data)
    return data, ctype


def _sniff(data: bytes) -> str:
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ProviderError("downloaded file is not an image", status=415)


def jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
    """(width, height) from a JPEG header, without Pillow."""
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
        i += 2 + seg_len
    return None


def photos_to_animated_svg(frames: List[Tuple[bytes, str]], seconds_per_frame: float = 0.9) -> bytes:
    """
    Two photos (start / end position) -> one SVG that alternates them forever.
    Works inside a plain <img>, so the frontend treats it like a GIF.
    """
    if not frames:
        raise ProviderError("no frames")
    size = jpeg_size(frames[0][0]) or (850, 567)
    w, h = size
    total = seconds_per_frame * len(frames)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">',
        "<style>",
    ]
    n = len(frames)
    for k in range(1, n):
        start = 100 * k / n
        end = 100 * (k + 1) / n
        parts.append(
            f"@keyframes f{k}{{0%,{start - 0.01:.2f}%{{opacity:0}}{start:.2f}%,{end - 0.01:.2f}%{{opacity:1}}"
            f"{end:.2f}%,100%{{opacity:0}}}}.f{k}{{animation:f{k} {total:.2f}s step-end infinite}}"
        )
    parts.append("</style>")
    for k, (data, ctype) in enumerate(frames):
        uri = f"data:{ctype or 'image/jpeg'};base64,{base64.b64encode(data).decode('ascii')}"
        cls = f' class="f{k}"' if k else ""
        parts.append(f'<image{cls} href="{uri}" x="0" y="0" width="{w}" height="{h}" preserveAspectRatio="xMidYMid slice"/>')
    parts.append("</svg>")
    return "".join(parts).encode("utf-8")
