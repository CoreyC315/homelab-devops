import io
import os
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import uvicorn
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data")).resolve()
# Mirrors cbz-maker's LIBRARIES — same two roots on the same shared PVC.
LIBRARIES = {"manga": DATA_DIR / "manga", "lewd": DATA_DIR / "lewd"}
MIN_DIM = int(os.environ.get("MIN_IMG_DIM", "300"))
MAX_IMAGES = int(os.environ.get("MAX_IMAGES", "300"))
MAX_BYTES = int(os.environ.get("MAX_IMAGE_BYTES", str(25 * 1024 * 1024)))
TIMEOUT = int(os.environ.get("REQUEST_TIMEOUT", "20"))
UA = os.environ.get("USER_AGENT", "Mozilla/5.0 (compatible; pagegrab/1.0)")

EXT_BY_FORMAT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif", "BMP": ".bmp"}

app = FastAPI()


class GrabRequest(BaseModel):
    url: str
    library: str = "manga"
    series: str | None = None
    chapter: str | None = None


def sanitize(name: str, fallback: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]+', " ", name or "").strip()
    name = re.sub(r"\s+", " ", name)[:120]
    return name or fallback


def unique_dir(parent: Path, name: str) -> Path:
    candidate = parent / name
    n = 2
    while candidate.exists() and any(candidate.iterdir()):
        candidate = parent / f"{name} ({n})"
        n += 1
    return candidate


def image_candidates(soup: BeautifulSoup, base_url: str) -> list[str]:
    urls, seen = [], set()
    for img in soup.find_all("img"):
        src = None
        for attr in ("src", "data-src", "data-original", "data-lazy-src"):
            if img.get(attr):
                src = img[attr]
                break
        if not src and img.get("srcset"):
            src = img["srcset"].split(",")[-1].strip().split(" ")[0]
        if not src:
            continue
        resolved = urljoin(base_url, src)
        if resolved not in seen:
            seen.add(resolved)
            urls.append(resolved)
    return urls


def download_image(url: str) -> bytes | None:
    try:
        resp = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT, stream=True)
        resp.raise_for_status()
        data = bytearray()
        for chunk in resp.iter_content(8192):
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                return None
        return bytes(data)
    except requests.RequestException:
        return None


@app.get("/api/libraries")
def libraries():
    return {"libraries": list(LIBRARIES.keys())}


@app.post("/api/grab")
def grab(req: GrabRequest):
    root = LIBRARIES.get(req.library)
    if root is None:
        raise HTTPException(400, f"library must be one of {list(LIBRARIES)}")

    parsed = urlparse(req.url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(400, "url must be http(s)")

    try:
        resp = requests.get(req.url, headers={"User-Agent": UA}, timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(502, f"failed to fetch page: {exc}")

    soup = BeautifulSoup(resp.text, "lxml")
    page_title = soup.title.string.strip() if soup.title and soup.title.string else ""

    series = sanitize(req.series or page_title, "Untitled")
    series_dir = root / series
    series_dir.mkdir(parents=True, exist_ok=True)

    if req.chapter:
        chapter = sanitize(req.chapter, "Chapter")
    else:
        existing = len([p for p in series_dir.iterdir() if p.is_dir()])
        chapter = f"Chapter {existing + 1}"

    chapter_dir = unique_dir(series_dir, chapter)
    chapter_dir.mkdir(parents=True, exist_ok=True)

    candidates = image_candidates(soup, req.url)[: MAX_IMAGES * 3]

    saved, skipped = [], 0
    for candidate_url in candidates:
        if len(saved) >= MAX_IMAGES:
            break
        data = download_image(candidate_url)
        if data is None:
            skipped += 1
            continue
        try:
            with Image.open(io.BytesIO(data)) as im:
                im.verify()
            with Image.open(io.BytesIO(data)) as im:
                w, h = im.size
                fmt = im.format
        except (UnidentifiedImageError, OSError):
            skipped += 1
            continue
        if fmt not in EXT_BY_FORMAT or min(w, h) < MIN_DIM:
            skipped += 1
            continue
        filename = f"{len(saved) + 1:03d}{EXT_BY_FORMAT[fmt]}"
        (chapter_dir / filename).write_bytes(data)
        saved.append(filename)

    if not saved:
        chapter_dir.rmdir()
        raise HTTPException(422, f"no qualifying images found ({len(candidates)} candidates seen, {skipped} skipped)")

    return {
        "library": req.library,
        "series": series,
        "chapter": chapter_dir.name,
        "saved": len(saved),
        "skipped": skipped,
        "path": str(chapter_dir.relative_to(DATA_DIR)),
        "note": "cbz-maker picks this up on its next run (every 15 min) and pushes it into Komga.",
    }


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")

if __name__ == "__main__":
    for d in LIBRARIES.values():
        d.mkdir(parents=True, exist_ok=True)
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
